from collections import deque
import logging
from requests.exceptions import HTTPError

from clients import confluence
from confluence_s3_config import CONFLUENCE_BASE_URL, EXCLUDED_COMMENT_IDS

logger = logging.getLogger(__name__)


def get_page(page_id, params=None):
    url = f"{CONFLUENCE_BASE_URL}/rest/api/content/{page_id}"

    response = confluence.get(
        url,
        params=params,
        timeout=30,
    )

    response.raise_for_status()
    return response.json()


def get_page_versions(page_id):
    current_page = get_page(page_id, {"expand": "version"})
    latest_version = current_page["version"]["number"]
    versions = []

    for number in range(1, latest_version + 1):
        if number == latest_version:
            version_page = current_page
        else:
            try:
                version_page = get_page(
                    page_id,
                    {
                        "status": "historical",
                        "version": number,
                        "expand": "version",
                    },
                )
            except HTTPError as error:
                if getattr(getattr(error, "response", None), "status_code", None) == 404:
                    logger.warning(
                        "Skipping missing historical version %s for page %s", number, page_id
                    )
                    continue
                raise

        version = version_page["version"]
        if version["number"] != number:
            raise RuntimeError(
                f"Requested version {number} for page {page_id}, "
                f"received version {version['number']}"
            )
        versions.append(version)

    return versions


def space_homepage_id(space):
    """Return the space homepage page ID, or ``None`` when it is absent."""
    homepage = space.get("homepage")
    if isinstance(homepage, dict) and homepage.get("id") is not None:
        return str(homepage["id"])

    # Some Confluence versions return the homepage only as an expandable link
    # such as "/rest/api/content/123" even when homepage expansion was asked
    # for. Recover the ID from that link instead of reporting a missing page.
    expandable = space.get("_expandable")
    if isinstance(expandable, dict):
        link = expandable.get("homepage")
        if isinstance(link, str):
            candidate = link.rstrip("/").rsplit("/", 1)[-1]
            if candidate.isdigit():
                return candidate
    return None


def get_spaces():
    """Return accessible Confluence spaces that have a homepage page ID."""
    spaces = []
    start = 0
    limit = 500

    while True:
        response = confluence.get(
            f"{CONFLUENCE_BASE_URL}/rest/api/space",
            params={
                "start": start,
                "limit": limit,
                "expand": "homepage",
            },
            timeout=30,
        )
        response.raise_for_status()

        data = response.json()
        results = data.get("results", [])
        spaces.extend(results)

        if not data.get("_links", {}).get("next"):
            break
        if not results:
            raise RuntimeError("Unexpected empty space page")

        start += len(results)

    # A space without a homepage cannot be used as an export root, so it is
    # not a valid target for any space endpoint.
    return [space for space in spaces if space_homepage_id(space)]


def find_space(space_name):
    """Find a space by its display name or key, case-insensitively."""
    target = (space_name or "").strip().casefold()
    if not target:
        return None

    spaces = [
        space for space in get_spaces() if space_homepage_id(space)
    ]
    for space in spaces:
        if str(space.get("name") or "").strip().casefold() == target:
            return space
    for space in spaces:
        if str(space.get("key") or "").strip().casefold() == target:
            return space
    return None


def _cql_quote(value):
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _count_cql(cql):
    response = confluence.get(
        f"{CONFLUENCE_BASE_URL}/rest/api/content/search",
        params={"cql": cql, "limit": 0},
        timeout=30,
    )
    response.raise_for_status()
    return int(response.json().get("totalSize") or 0)


def _get_space_page_totals(space_key):
    total_pages = 0
    total_versions = 0
    start = 0
    limit = 200
    cql = f"type = page AND space = {_cql_quote(space_key)}"

    while True:
        response = confluence.get(
            f"{CONFLUENCE_BASE_URL}/rest/api/content/search",
            params={
                "cql": cql,
                "start": start,
                "limit": limit,
                "expand": "version",
            },
            timeout=30,
        )
        response.raise_for_status()

        data = response.json()
        results = data.get("results", [])
        total_pages += len(results)
        for page in results:
            try:
                total_versions += int((page.get("version") or {}).get("number") or 0)
            except (TypeError, ValueError):
                continue

        if not data.get("_links", {}).get("next"):
            break
        if not results:
            raise RuntimeError(f"Unexpected empty page result for space {space_key}")

        start += len(results)

    return total_pages, total_versions


def get_space_statistics(space_key):
    """Return live Confluence totals for a space.

    Page and version totals come from one paginated CQL query. Attachments and
    comments use CQL ``totalSize`` counts. Only content visible to the
    configured token is included.
    """
    total_pages, total_versions = _get_space_page_totals(space_key)
    quoted_key = _cql_quote(space_key)
    return {
        "total_pages": total_pages,
        "total_versions": total_versions,
        "total_attachments": _count_cql(
            f"type = attachment AND space = {quoted_key}"
        ),
        "total_comments": _count_cql(
            f"type = comment AND space = {quoted_key}"
        ),
    }


def get_child_pages(page_id):
    children = []
    start = 0
    limit = 50

    while True:
        url = (
            f"{CONFLUENCE_BASE_URL}/rest/api/content/"
            f"{page_id}/child/page"
        )

        response = confluence.get(
            url,
            params={"start": start, "limit": limit},
            timeout=30,
        )
        response.raise_for_status()

        data = response.json()
        results = data.get("results", [])
        children.extend(results)

        if not data.get("_links", {}).get("next"):
            break

        start += len(results)

        if not results:
            raise RuntimeError(
                f"Unexpected empty pagination result for page {page_id}"
            )

    return children


def _get_descendants_cql(root_page_id):
    descendants = []
    start = 0
    limit = 200
    cql = f"ancestor = {root_page_id} AND type = page"

    while True:
        response = confluence.get(
            f"{CONFLUENCE_BASE_URL}/rest/api/content/search",
            params={
                "cql": cql,
                "start": start,
                "limit": limit,
                "expand": "ancestors",
            },
            timeout=30,
        )
        response.raise_for_status()

        data = response.json()
        results = data.get("results", [])
        for page in results:
            ancestors = page.get("ancestors") or []
            descendants.append(
                {
                    "id": page["id"],
                    "title": page.get("title", "<no title>"),
                    "parent_id": ancestors[-1]["id"] if ancestors else root_page_id,
                }
            )

        if not data.get("_links", {}).get("next"):
            break
        if not results:
            raise RuntimeError(
                f"Unexpected empty CQL result page for root page {root_page_id}"
            )
        start += len(results)

    return descendants


def _get_descendants_tree(root_page_id):
    queue = deque([root_page_id])
    visited = set()
    descendants = []

    while queue:
        page_id = queue.popleft()

        if page_id in visited:
            continue

        visited.add(page_id)
        for child in get_child_pages(page_id):
            child_id = str(child["id"])
            if child_id not in visited:
                descendants.append(
                    {
                        "id": child_id,
                        "title": child.get("title", "<no title>"),
                        "parent_id": page_id,
                    }
                )
                queue.append(child_id)

    return descendants


def get_descendant_pages(root_page_id):
    """Return all descendants, preferring one paginated CQL query."""
    root_page_id = str(root_page_id)
    if root_page_id.isdigit():
        try:
            return _get_descendants_cql(root_page_id)
        except Exception as error:
            status_code = getattr(getattr(error, "response", None), "status_code", None)
            if status_code not in (400, 404, 405):
                raise
            logger.warning(
                "CQL descendant search is unavailable for page %s; "
                "falling back to child-page traversal: %s",
                root_page_id,
                error,
            )

    return _get_descendants_tree(root_page_id)


def get_all_pages(root_page_id):
    root_page_id = str(root_page_id)
    descendants = _get_descendants_tree(root_page_id)
    page_ids = [root_page_id]
    seen = {root_page_id}
    for page in descendants:
        page_id = str(page["id"])
        if page_id not in seen:
            seen.add(page_id)
            page_ids.append(page_id)
    return page_ids


def get_all_pages_with_parents(root_page_id):
    """Return a subtree's IDs with their direct Confluence parent IDs."""
    root_page_id = str(root_page_id)
    root = get_page(root_page_id, {"expand": "ancestors"})
    ancestors = root.get("ancestors") or []
    root_parent_id = str(ancestors[-1]["id"]) if ancestors else None
    descendants = _get_descendants_tree(root_page_id)
    return [
        {"id": root_page_id, "parent_id": root_parent_id},
        *descendants,
    ]


def get_attachments(page_id):
    attachments = []
    start = 0
    limit = 50

    while True:
        url = (
            f"{CONFLUENCE_BASE_URL}/rest/api/content/"
            f"{page_id}/child/attachment"
        )

        response = confluence.get(
            url,
            params={"start": start, "limit": limit},
            timeout=30,
        )
        response.raise_for_status()

        data = response.json()
        results = data.get("results", [])
        attachments.extend(results)

        if not data.get("_links", {}).get("next"):
            break

        if not results:
            raise RuntimeError(
                f"Unexpected empty attachment page for {page_id}"
            )

        start += len(results)

    return attachments


def _flatten_comments(items):
    """Yield every comment, including replies nested under ``children``."""
    for item in items:
        yield item
        children = (item.get("children") or {}).get("comment") or {}
        yield from _flatten_comments(children.get("results", []))


def get_page_comments(page_id, include_excluded=False, include_content=True):
    """Return the page comments, excluding the configured comment IDs.

    Both footer and inline comments are returned. Inline comments carry the
    anchor in ``extensions.inlineProperties``: ``markerRef`` points at the
    ``ac:ref`` attribute of the marker left in the page body, and
    ``originalSelection`` is the quoted text.
    """
    comments = []
    seen = set()
    start = 0
    limit = 50

    while True:
        url = (
            f"{CONFLUENCE_BASE_URL}/rest/api/content/"
            f"{page_id}/child/comment"
        )

        params = {"start": start, "limit": limit, "depth": "all"}
        if include_content:
            params["expand"] = (
                "body.storage,version,history,extensions,"
                "extensions.inlineProperties,extensions.resolution"
            )
        response = confluence.get(url, params=params, timeout=30)
        response.raise_for_status()

        data = response.json()
        results = data.get("results", [])

        for comment in _flatten_comments(results):
            comment_id = comment.get("id")
            if not comment_id or comment_id in seen:
                continue
            seen.add(comment_id)
            if not include_excluded and comment_id in EXCLUDED_COMMENT_IDS:
                continue
            comments.append(comment)

        if not data.get("_links", {}).get("next"):
            break

        if not results:
            raise RuntimeError(
                f"Unexpected empty comment page for {page_id}"
            )

        start += len(results)

    return comments
