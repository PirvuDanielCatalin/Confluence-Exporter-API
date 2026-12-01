import os
import logging
from datetime import datetime, timezone
from requests.exceptions import HTTPError

from confluence_client import (
    get_page,
    get_attachments,
    get_page_comments,
)
from confluence_to_markdown import storage_to_markdown
from storage import object_exists, upload_attachment, upload_json, upload_text
import state as state_module

logger = logging.getLogger(__name__)


def _detail(message):
    logger.debug("%s", message)


def _error(message):
    logger.error("%s", message)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _storage_options(bucket, local_directory):
    if local_directory is not None:
        return {"local_directory": local_directory}
    return {"bucket": bucket}


def _should_write_metadata(
    key,
    bucket,
    local_directory,
    include_metadata,
    stored_latest_version,
    latest_version,
):
    """Create missing metadata, but only refresh existing metadata on full exports."""
    if not object_exists(key, **_storage_options(bucket, local_directory)):
        return True
    return include_metadata and stored_latest_version != latest_version


def _mark_progress(state, category, object_id, title, latest_version, exported_versions,
                   status, error=None, page_id=None, bucket=None,
                   parent_page_id=None, local_directory=None):
    entry = {
        "title": title,
        "latest_confluence_version": latest_version,
        "exported_versions": sorted(exported_versions),
        "status": status,
        "failed_versions": [],
        "error": str(error) if error is not None else None,
        "updated_at": _now(),
    }
    if category in ("attachments", "comments"):
        entry["page_id"] = page_id
    elif category == "pages":
        entry["parent_page_id"] = (
            str(parent_page_id) if parent_page_id is not None else None
        )
    state[category][object_id] = entry
    state_module.save_state(state, **_storage_options(bucket, local_directory))


def export_page(
    page_id,
    state,
    bucket=None,
    local_directory=None,
    version_numbers=None,
    include_metadata=True,
):
    current_page = get_page(page_id, {"expand": "version,ancestors"})
    latest_version = current_page["version"]["number"]
    title = current_page["title"]
    prefix = f"pages/{page_id}"
    ancestors = current_page.get("ancestors") or []
    parent_page_id = str(ancestors[-1]["id"]) if ancestors else None

    page_state = state["pages"].get(page_id, {})
    exported_versions = set(page_state.get("exported_versions", []))
    state_versions = set(exported_versions)
    available_versions = set(exported_versions)
    requested = (
        sorted(set(version_numbers))
        if version_numbers is not None
        else list(range(1, latest_version + 1))
    )
    if any(number < 1 or number > latest_version for number in requested):
        raise ValueError(f"Invalid requested version for page {page_id}.")

    metadata_needed = _should_write_metadata(
        f"{prefix}/metadata.json",
        bucket,
        local_directory,
        include_metadata,
        page_state.get("latest_confluence_version"),
        latest_version,
    )
    storage_options = _storage_options(bucket, local_directory)
    missing_work = []
    for number in requested:
        json_key = f"{prefix}/versions/{number}.json"
        md_key = f"{prefix}/versions/{number}.md"
        json_exists = object_exists(json_key, **storage_options)
        md_exists = object_exists(md_key, **storage_options)
        if json_exists:
            exported_versions.add(number)
        if not json_exists or not md_exists:
            missing_work.append((number, not json_exists, not md_exists))

    _detail(
        f"Exporting: {title} (ID: {page_id}, versions: {len(requested)}, "
        f"pending: {len(missing_work)})"
    )
    complete = set(range(1, latest_version + 1)).issubset(exported_versions)
    if not missing_work and not metadata_needed:
        if (
            version_numbers is None
            and complete
            and page_state.get("status") == "completed"
        ):
            _detail(f"Skipping: {title} (already exported up to v{latest_version})")
            return {"page_id": page_id, "skipped": True, "versions_exported": 0}
        if exported_versions != state_versions or (
            version_numbers is None
            and complete
            and page_state.get("status") != "completed"
        ):
            _mark_progress(
                state,
                "pages",
                page_id,
                title,
                latest_version,
                exported_versions,
                "completed" if (version_numbers is None and complete) else "in_progress",
                bucket=bucket,
                parent_page_id=parent_page_id,
                local_directory=local_directory,
            )
        _detail(f"Skipping: {title} (all requested versions already exist)")
        return {"page_id": page_id, "skipped": True, "versions_exported": 0}

    try:
        uploaded_count = 0
        for number, json_missing, md_missing in missing_work:
            params = {"expand": "body.storage,version"}
            if number < latest_version:
                params["status"] = "historical"
                params["version"] = number

            try:
                version_data = get_page(page_id, params)
            except HTTPError as error:
                if (
                    number < latest_version
                    and getattr(getattr(error, "response", None), "status_code", None) == 404
                ):
                    continue
                raise

            if version_data["version"]["number"] != number:
                raise RuntimeError(
                    f"Page {page_id}: expected version {number}, "
                    f"received {version_data['version']['number']}"
                )

            if json_missing:
                upload_json(
                    f"{prefix}/versions/{number}.json",
                    version_data,
                    **storage_options,
                )
                exported_versions.add(number)
                _detail(f"  Uploaded and verified version {number}.json")
            if md_missing:
                storage_value = ((version_data.get("body") or {}).get("storage") or {}).get("value")
                markdown = storage_to_markdown(storage_value)
                upload_text(
                    f"{prefix}/versions/{number}.md",
                    markdown,
                    **storage_options,
                )
                _detail(f"  Uploaded and verified version {number}.md")

            if json_missing or md_missing:
                uploaded_count += 1
            if json_missing:
                _mark_progress(state, "pages", page_id, title, latest_version,
                               exported_versions, "in_progress", bucket=bucket,
                               parent_page_id=parent_page_id,
                               local_directory=local_directory)

        if metadata_needed:
            upload_json(
                f"{prefix}/metadata.json",
                current_page,
                **storage_options,
            )
        complete = available_versions.issubset(exported_versions)
        _mark_progress(
            state,
            "pages",
            page_id,
            title,
            latest_version,
            exported_versions,
            "completed" if (version_numbers is None and complete) else "in_progress",
            bucket=bucket,
            parent_page_id=parent_page_id,
            local_directory=local_directory,
        )
    except Exception as error:
        _mark_progress(state, "pages", page_id, title, latest_version,
                       exported_versions, "failed", error=error, bucket=bucket,
                       parent_page_id=parent_page_id,
                       local_directory=local_directory)
        raise

    _detail(f"Completed page {page_id}")
    return {
        "page_id": page_id,
        "skipped": uploaded_count == 0,
        "versions_exported": uploaded_count,
    }


def export_attachment(
    page_id,
    attachment_id,
    state,
    bucket=None,
    local_directory=None,
    version_numbers=None,
    include_metadata=True,
):
    if version_numbers is not None and not version_numbers:
        return {
            "attachment_id": attachment_id,
            "skipped": True,
            "versions_exported": 0,
        }
    current = get_page(attachment_id, {"expand": "version"})
    latest_version = current["version"]["number"]
    filename = current["title"]
    content_type = current.get("metadata", {}).get("mediaType", "application/octet-stream")
    prefix = f"pages/{page_id}/attachments/{attachment_id}"

    att_state = state["attachments"].get(attachment_id, {})
    exported_versions = set(att_state.get("exported_versions", []))
    available_versions = set(exported_versions)
    requested = (
        sorted(set(version_numbers))
        if version_numbers is not None
        else list(range(1, latest_version + 1))
    )
    metadata_needed = _should_write_metadata(
        f"{prefix}/metadata.json",
        bucket,
        local_directory,
        include_metadata,
        att_state.get("latest_confluence_version"),
        latest_version,
    )
    missing = []
    for number in requested:
        data_key = f"{prefix}/versions/{number}{os.path.splitext(filename)[1]}"
        metadata_key = f"{prefix}/versions/{number}.metadata.json"
        storage_options = _storage_options(bucket, local_directory)
        if object_exists(data_key, **storage_options) and object_exists(
            metadata_key, **storage_options
        ):
            exported_versions.add(number)
            available_versions.add(number)
        else:
            missing.append(number)

    if (
        not missing
        and att_state.get("status") == "completed"
        and not metadata_needed
    ):
        _detail(f"Skipping attachment: {filename} (already exported up to v{latest_version})")
        return {"attachment_id": attachment_id, "skipped": True, "versions_exported": 0}

    _detail(
        f"Exporting attachment: {filename} (versions: {latest_version}, "
        f"missing: {len(missing)})"
    )
    try:
        uploaded_count = 0
        for number in missing:
            if number < latest_version:
                try:
                    version_data = get_page(attachment_id, {
                        "status": "historical", "version": number, "expand": "version"
                    })
                except HTTPError as error:
                    if getattr(getattr(error, "response", None), "status_code", None) == 404:
                        logger.warning(
                            "Skipping missing Confluence attachment version %s for attachment %s",
                            number,
                            attachment_id,
                        )
                        continue
                    raise
            else:
                version_data = current

            if version_data["version"]["number"] != number:
                raise RuntimeError(f"Attachment {attachment_id}: expected version {number}")

            download_link = version_data["_links"]["download"]
            extension = os.path.splitext(filename)[1]
            s3_key = f"{prefix}/versions/{number}{extension}"

            upload_attachment(
                download_link,
                s3_key,
                content_type,
                **_storage_options(bucket, local_directory),
            )
            upload_json(
                f"{prefix}/versions/{number}.metadata.json",
                version_data,
                **_storage_options(bucket, local_directory),
            )

            exported_versions.add(number)
            available_versions.add(number)
            uploaded_count += 1
            _mark_progress(state, "attachments", attachment_id, filename,
                           latest_version, exported_versions, "in_progress", page_id=page_id,
                           bucket=bucket, local_directory=local_directory)
            _detail(f"  Uploaded and verified attachment version {number}")

        if metadata_needed:
            upload_json(
                f"{prefix}/metadata.json",
                current,
                **_storage_options(bucket, local_directory),
            )
        complete = available_versions.issubset(exported_versions)
        _mark_progress(
            state,
            "attachments",
            attachment_id,
            filename,
            latest_version,
            exported_versions,
            "completed" if complete else "in_progress",
            page_id=page_id,
            bucket=bucket,
            local_directory=local_directory,
        )
    except Exception as error:
        _mark_progress(state, "attachments", attachment_id, filename,
                       latest_version, exported_versions, "failed", error=error,
                       page_id=page_id, bucket=bucket,
                       local_directory=local_directory)
        raise

    _detail(f"Completed attachment {attachment_id}")
    return {
        "attachment_id": attachment_id,
        "skipped": uploaded_count == 0,
        "versions_exported": uploaded_count,
    }


def export_page_attachments(
    page_id,
    state,
    bucket=None,
    local_directory=None,
    version_numbers_by_attachment=None,
    include_metadata=True,
    attachments=None,
):
    if attachments is None:
        attachments = get_attachments(page_id)
    successful = []
    failed = []
    for attachment in attachments:
        attachment_id = attachment["id"]
        try:
            export_attachment(
                page_id,
                attachment_id,
                state,
                bucket=bucket,
                local_directory=local_directory,
                version_numbers=(
                    version_numbers_by_attachment.get(str(attachment_id))
                    if version_numbers_by_attachment is not None
                    else None
                ),
                include_metadata=include_metadata,
            )
            successful.append(attachment_id)
        except Exception as error:
            _error(f"FAILED attachment {attachment_id}: {error}")
            # export_attachment has already persisted any successful versions.
            failed.append({"attachment_id": attachment_id, "error": str(error)})
    return {
        "page_id": page_id,
        "total_attachments": len(attachments),
        "successful": successful,
        "failed": failed,
    }


COMMENT_EXPAND = (
    "body.storage,version,history,extensions,"
    "extensions.inlineProperties,extensions.resolution"
)


def export_comment(
    page_id,
    comment_id,
    state,
    bucket=None,
    local_directory=None,
    version_numbers=None,
    include_metadata=True,
):
    """Archive one comment, including every edited version of its body.

    Comments are stored next to the page they belong to. Inline comments keep
    their ``extensions.inlineProperties`` block in the metadata, which is what
    lets a reader later attach the comment to the quoted fragment.
    """
    if version_numbers is not None and not version_numbers:
        return {"comment_id": comment_id, "skipped": True, "versions_exported": 0}
    current = get_page(comment_id, {"expand": COMMENT_EXPAND})
    latest_version = current["version"]["number"]
    extensions = current.get("extensions") or {}
    location = extensions.get("location") or "footer"
    title = current.get("title") or f"{location} comment {comment_id}"
    prefix = f"pages/{page_id}/comments/{comment_id}"

    comment_state = state["comments"].get(comment_id, {})
    exported_versions = set(comment_state.get("exported_versions", []))
    available_versions = set(exported_versions)
    requested = (
        sorted(set(version_numbers))
        if version_numbers is not None
        else list(range(1, latest_version + 1))
    )
    metadata_needed = _should_write_metadata(
        f"{prefix}/metadata.json",
        bucket,
        local_directory,
        include_metadata,
        comment_state.get("latest_confluence_version"),
        latest_version,
    )
    missing = []
    for number in requested:
        key = f"{prefix}/versions/{number}.json"
        if object_exists(key, **_storage_options(bucket, local_directory)):
            exported_versions.add(number)
            available_versions.add(number)
        else:
            missing.append(number)

    if (
        not missing
        and comment_state.get("status") == "completed"
        and not metadata_needed
    ):
        _detail(f"Skipping comment: {title} (already exported up to v{latest_version})")
        return {"comment_id": comment_id, "skipped": True, "versions_exported": 0}

    _detail(
        f"Exporting comment: {title} (ID: {comment_id}, "
        f"versions: {latest_version}, missing: {len(missing)})"
    )
    try:
        uploaded_count = 0
        for number in missing:
            if number < latest_version:
                try:
                    version_data = get_page(comment_id, {
                        "status": "historical",
                        "version": number,
                        "expand": COMMENT_EXPAND,
                    })
                except HTTPError as error:
                    if getattr(getattr(error, "response", None), "status_code", None) == 404:
                        logger.warning(
                            "Skipping missing Confluence comment version %s for comment %s",
                            number,
                            comment_id,
                        )
                        continue
                    raise
            else:
                version_data = current

            if version_data["version"]["number"] != number:
                raise RuntimeError(
                    f"Comment {comment_id}: expected version {number}, "
                    f"received {version_data['version']['number']}"
                )

            upload_json(
                f"{prefix}/versions/{number}.json",
                version_data,
                **_storage_options(bucket, local_directory),
            )
            exported_versions.add(number)
            available_versions.add(number)
            uploaded_count += 1
            _mark_progress(state, "comments", comment_id, title, latest_version,
                           exported_versions, "in_progress", page_id=page_id,
                           bucket=bucket, local_directory=local_directory)
            _detail(f"  Uploaded and verified comment version {number}")

        if metadata_needed:
            upload_json(
                f"{prefix}/metadata.json",
                current,
                **_storage_options(bucket, local_directory),
            )
        complete = available_versions.issubset(exported_versions)
        _mark_progress(
            state,
            "comments",
            comment_id,
            title,
            latest_version,
            exported_versions,
            "completed" if complete else "in_progress",
            page_id=page_id,
            bucket=bucket,
            local_directory=local_directory,
        )
    except Exception as error:
        _mark_progress(state, "comments", comment_id, title, latest_version,
                       exported_versions, "failed", error=error, page_id=page_id,
                       bucket=bucket, local_directory=local_directory)
        raise

    _detail(f"Completed comment {comment_id}")
    return {
        "comment_id": comment_id,
        "skipped": uploaded_count == 0,
        "versions_exported": uploaded_count,
    }


def export_page_comments(
    page_id,
    state,
    bucket=None,
    local_directory=None,
    comments=None,
    version_numbers_by_comment=None,
    include_metadata=True,
):
    if comments is None:
        comments = get_page_comments(page_id)
    successful = []
    failed = []
    for comment in comments:
        comment_id = comment["id"]
        try:
            export_comment(
                page_id,
                comment_id,
                state,
                bucket=bucket,
                local_directory=local_directory,
                version_numbers=(
                    version_numbers_by_comment.get(str(comment_id))
                    if version_numbers_by_comment is not None
                    else None
                ),
                include_metadata=include_metadata,
            )
            successful.append(comment_id)
        except Exception as error:
            _error(f"FAILED comment {comment_id}: {error}")
            # export_comment has already persisted any successful versions.
            failed.append({"comment_id": comment_id, "error": str(error)})
    return {
        "page_id": page_id,
        "total_comments": len(comments),
        "successful": successful,
        "failed": failed,
    }
