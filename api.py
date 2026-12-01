"""FastAPI HTTP wrapper around the Confluence -> SeaweedFS export tool.

Run with:
    uvicorn api:app --host 0.0.0.0 --port 8000
"""

import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from clients import confluence, s3
from confluence_client import (
    find_space,
    get_attachments,
    get_child_pages,
    get_descendant_pages,
    get_all_pages,
    get_all_pages_with_parents,
    get_page,
    get_page_comments,
    get_page_versions,
    get_space_statistics,
    get_spaces,
    space_homepage_id,
)
from confluence_s3_config import CONFLUENCE_BASE_URL
from export_confluence import (
    export_page,
    export_page_attachments,
    export_page_comments,
)
from state import load_state, recompute_stats, save_state
from storage import _local_object_path

logger = logging.getLogger(__name__)

APP_NAME = "confluence-export"


def _read_version():
    """Read the version from the VERSION file (major.minor.patch)."""
    try:
        with open("VERSION", "r", encoding="utf-8") as handle:
            return handle.read().strip() or "0.0.0"
    except FileNotFoundError:
        return "0.0.0"


APP_VERSION = _read_version()


app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description=(
        "HTTP API for checking Confluence and S3 connectivity and exporting "
        "Confluence pages to S3-compatible storage or a local directory, with "
        "read-only archive access for the Streamlit viewer."
    ),
)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class CheckResponse(BaseModel):
    ok: bool
    detail: str


class ConfluenceCheckResponse(CheckResponse):
    confluence_version: str | None = None


class RootResponse(BaseModel):
    name: str
    version: str
    docs: str


class PageTreeNode(BaseModel):
    page_id: str
    title: str
    children: list["PageTreeNode"] = Field(default_factory=list)


class PageCheckResponse(CheckResponse):
    page_title: str | None = None
    version_count: int | None = None
    comment_count: int | None = None
    attachment_count: int | None = None
    child_page_count: int | None = None
    parent_page_id: str | None = None


class PageVersionsResponse(BaseModel):
    page_id: str
    versions: list[dict[str, Any]]


class PageParentResponse(BaseModel):
    page_id: str
    parent_page_id: str | None


class PageChildrenResponse(BaseModel):
    page_id: str
    children: list[str]


class PageCommentsResponse(BaseModel):
    page_id: str
    comments: list[dict[str, Any]]


class PageAttachmentsResponse(BaseModel):
    page_id: str
    attachments: list[dict[str, Any]]


class SpaceListItem(BaseModel):
    space_key: str
    space_name: str
    page_id: str | None = None


class SpaceListResponse(BaseModel):
    spaces: list[SpaceListItem]


class SpaceDetailsResponse(BaseModel):
    space_key: str
    space_name: str
    root_page_id: str
    total_pages: int
    total_versions: int
    total_attachments: int
    total_comments: int


class BucketCheckResponse(CheckResponse):
    object_count: int | None = None
    full_path: str | None = None


class BucketObjectsResponse(BaseModel):
    keys: list[str]
    is_truncated: bool
    next_continuation_token: str | None = None


class BucketHierarchyResponse(BaseModel):
    hierarchy: list[dict[str, Any]]


class PresignedUrlResponse(BaseModel):
    url: str


class PageResult(BaseModel):
    page_id: str
    archived: bool
    detail: str
    versions_exported: int = 0
    attachments_exported: int = 0
    comments_exported: int = 0


class ArchiveResponse(BaseModel):
    page_id: str
    recursive: bool
    bucket: str
    pages_requested: int
    pages_archived: int
    pages_failed: int
    total_versions_exported: int = 0
    total_attachments_exported: int = 0
    total_comments_exported: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float = 0.0
    results: list[PageResult]


class LocalArchiveResponse(BaseModel):
    page_id: str
    recursive: bool
    local_directory_path: str
    pages_requested: int
    pages_archived: int
    pages_failed: int
    total_versions_exported: int = 0
    total_attachments_exported: int = 0
    total_comments_exported: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float = 0.0
    results: list[PageResult]


class SpaceArchiveResponse(ArchiveResponse):
    space_key: str
    space_name: str
    root_page_id: str


class SpaceLocalArchiveResponse(LocalArchiveResponse):
    space_key: str
    space_name: str
    root_page_id: str


class SpaceExportResult(BaseModel):
    space_key: str
    space_name: str
    root_page_id: str | None = None
    archived: bool
    detail: str
    pages_requested: int = 0
    pages_archived: int = 0
    pages_failed: int = 0
    total_versions_exported: int = 0
    total_attachments_exported: int = 0
    total_comments_exported: int = 0
    duration_seconds: float = 0.0


class AllSpacesArchiveResponse(BaseModel):
    spaces_requested: int
    spaces_archived: int
    spaces_failed: int
    total_pages_requested: int = 0
    total_pages_archived: int = 0
    total_pages_failed: int = 0
    total_versions_exported: int = 0
    total_attachments_exported: int = 0
    total_comments_exported: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float = 0.0
    results: list[SpaceExportResult]


class AllSpacesS3ArchiveResponse(AllSpacesArchiveResponse):
    bucket: str


class AllSpacesLocalArchiveResponse(AllSpacesArchiveResponse):
    local_directory_path: str


def _export_storage_options(
    bucket: str | None,
    local_directory: str | None,
) -> dict[str, str]:
    if local_directory is not None:
        return {"local_directory": local_directory}
    return {"bucket": bucket}


# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------


@app.get(
    "/",
    response_model=RootResponse,
    status_code=200,
    tags=["health"],
    summary="Get service information",
    description=(
        "Returns the service name, deployed version, and relative URL of the "
        "interactive OpenAPI documentation. This endpoint does not contact "
        "Confluence or S3."
    ),
)
def root():
    """Root endpoint with basic service info."""
    return RootResponse(name=APP_NAME, version=APP_VERSION, docs="/docs")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(
        Path(__file__).parent / "static" / "favicon.ico",
        media_type="image/vnd.microsoft.icon",
    )


@app.get(
    "/healthz",
    response_class=PlainTextResponse,
    tags=["health"],
    summary="Check overall service health",
    description=(
        "Checks the API process and connectivity to both Confluence and S3. "
        "Returns plain-text `OK` with HTTP 200 only when every dependency is "
        "reachable; otherwise returns a plain-text failure summary with HTTP 503."
    ),
)
def healthz():
    """Report healthy only when the root endpoint and both integrations work."""
    root_response = root()
    confluence_check = check_confluence()
    s3_check = check_s3()

    failed_checks = []
    if not isinstance(root_response, RootResponse):
        failed_checks.append("root")
    if not confluence_check.ok:
        failed_checks.append("Confluence")
    if not s3_check.ok:
        failed_checks.append("S3")

    if failed_checks:
        return PlainTextResponse(
            f"UNHEALTHY: {', '.join(failed_checks)} check failed",
            status_code=503,
        )
    return PlainTextResponse("OK")


# ---------------------------------------------------------------------------
# Confluence check (token only, no page id required)
# ---------------------------------------------------------------------------


@app.get(
    "/health/confluence",
    response_model=ConfluenceCheckResponse,
    tags=["health", "confluence"],
    summary="Check Confluence connectivity",
    description=(
        "Makes a small Content REST API request using the configured Confluence "
        "token and attempts to read the installed version from the system-info "
        "REST API. Returns `{ok, detail, confluence_version}` rather than raising "
        "for upstream connectivity or authentication errors. The system-info "
        "endpoint may require additional Confluence permissions; if version "
        "lookup is denied or unavailable, `confluence_version` is `null` while "
        "a successful Content API check remains healthy. This reports the "
        "version only and does not determine vulnerability applicability."
    ),
)
def check_confluence():
    """Verify Confluence connectivity and report its version when accessible."""
    try:
        response = confluence.get(
            f"{CONFLUENCE_BASE_URL}/rest/api/content",
            params={"limit": 1},
            timeout=30,
        )
        response.raise_for_status()
    except Exception as error:  # noqa: BLE001 - report, do not 500
        logger.warning("Confluence check failed: %s", error)
        return ConfluenceCheckResponse(ok=False, detail=str(error))

    version = None
    version_detail = ""
    try:
        version_response = confluence.get(
            f"{CONFLUENCE_BASE_URL}/rest/api/settings/systemInfo",
            timeout=30,
        )
        version_response.raise_for_status()
        system_info = version_response.json()
        version = system_info.get("version") if isinstance(system_info, dict) else None
        if not isinstance(version, str) or not version.strip():
            version = None
            version_detail = " Confluence version was not present in system info."
    except Exception as error:  # noqa: BLE001 - version is supplementary to health
        logger.info("Confluence version lookup unavailable: %s", error)
        version_detail = " Confluence version could not be retrieved."

    return ConfluenceCheckResponse(
        ok=True,
        detail=f"Confluence API reachable with configured token.{version_detail}",
        confluence_version=version,
    )


# ---------------------------------------------------------------------------
# S3 check
# ---------------------------------------------------------------------------


@app.get(
    "/health/s3",
    response_model=CheckResponse,
    tags=["health", "s3"],
    summary="Check S3 connectivity",
    description=(
        "Calls the S3-compatible service with the configured credentials. "
        "Returns `{ok, detail}`; it does not read or modify archive objects."
    ),
)
def check_s3():
    """Verify S3 / SeaweedFS connectivity using the configured credentials."""
    try:
        s3.list_buckets()
    except Exception as error:  # noqa: BLE001 - report, do not 500
        logger.warning("S3 check failed: %s", error)
        return CheckResponse(ok=False, detail=str(error))

    return CheckResponse(ok=True, detail="S3 reachable with configured credentials.")


def _resolve_local_directory(
    local_directory_path: str,
    *,
    require_exists: bool = True,
    require_writable: bool = False,
) -> Path:
    if not local_directory_path or not local_directory_path.strip():
        raise HTTPException(
            status_code=422,
            detail="local_directory_path must not be empty.",
        )
    local_directory_path = local_directory_path.strip()

    # Any path is accepted: absolute or relative, POSIX or Windows (drive
    # letters such as C:\Users\...). The archive is not constrained to a
    # ./data root and the API never creates the directory itself; the caller
    # must provide an existing, writable directory.
    try:
        directory = Path(local_directory_path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail=f"Could not access the requested local archive directory: {error}",
        ) from error

    if require_exists and not directory.is_dir():
        raise HTTPException(
            status_code=404,
            detail="The requested local archive directory does not exist.",
        )
    if require_writable and directory.is_dir() and not os.access(directory, os.W_OK):
        raise HTTPException(
            status_code=403,
            detail="The requested local archive directory is not writable.",
        )
    return directory


def _local_archive_file(key: str, local_directory_path: str) -> Path:
    root = _resolve_local_directory(local_directory_path)
    try:
        path = _local_object_path(key, str(root))
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(status_code=404, detail="Archive object not found.") from error
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Archive object not found.")
    return path


# ---------------------------------------------------------------------------
# Bucket check
# ---------------------------------------------------------------------------


@app.get(
    "/get/bucket/{bucket_name}",
    response_model=BucketCheckResponse,
    response_model_exclude_none=True,
    tags=["get", "bucket"],
    summary="Check a bucket and count its objects",
    description=(
        "Checks whether the named bucket is accessible, then counts all objects "
        "across the bucket's paginated listing. The response includes `object_count` "
        "on success; connectivity or listing errors are returned as `{ok: false}`."
    ),
)
def check_bucket_path(bucket_name: str):
    return _check_bucket(bucket_name)


def _check_bucket(bucket_name: str):
    try:
        s3.head_bucket(Bucket=bucket_name)
    except Exception as error:  # noqa: BLE001 - report, do not 500
        logger.warning("Bucket check failed for %s: %s", bucket_name, error)
        return BucketCheckResponse(
            ok=False,
            detail=f"Bucket '{bucket_name}' could not be accessed or does not exist.",
        )

    try:
        object_count = sum(
            len(page.get("Contents", []))
            for page in s3.get_paginator("list_objects_v2").paginate(
                Bucket=bucket_name
            )
        )
    except Exception as error:  # noqa: BLE001 - report, do not 500
        logger.warning("Could not count objects in bucket %s: %s", bucket_name, error)
        return BucketCheckResponse(
            ok=False,
            detail=f"Bucket '{bucket_name}' exists but its objects could not be listed.",
        )

    return BucketCheckResponse(
        ok=True,
        detail=f"Bucket '{bucket_name}' exists.",
        object_count=object_count,
    )


@app.get(
    "/get/bucket/{bucket_name}/hierarchy",
    response_model=BucketHierarchyResponse,
    tags=["get", "bucket"],
    summary="Get the archived page hierarchy",
    description=(
        "Reads `export_state.json` from the named bucket and returns its saved "
        "hierarchy forest. This describes pages known to the archive, not a live "
        "query of the entire Confluence space. Invalid or unreadable state returns HTTP 502."
    ),
)
def get_bucket_hierarchy(bucket_name: str):
    """Return the saved page hierarchy from this bucket's export state."""
    try:
        state = load_state("", bucket=bucket_name)
    except Exception as error:  # noqa: BLE001 - report the upstream failure
        logger.warning(
            "Could not read the archive hierarchy from bucket %s: %s",
            bucket_name,
            error,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Could not read the export state from bucket '{bucket_name}'.",
        ) from error

    if not isinstance(state, dict):
        logger.error("Export state in bucket %s is not an object", bucket_name)
        raise HTTPException(
            status_code=502,
            detail=f"The export state in bucket '{bucket_name}' is invalid.",
        )

    hierarchy = state.get("hierarchy", [])
    if not isinstance(hierarchy, list):
        logger.error("Export state hierarchy in bucket %s is not a list", bucket_name)
        raise HTTPException(
            status_code=502,
            detail=f"The export state in bucket '{bucket_name}' has an invalid hierarchy.",
        )
    return BucketHierarchyResponse(hierarchy=hierarchy)


# ---------------------------------------------------------------------------
# Read-only archive access for the Streamlit viewer
# ---------------------------------------------------------------------------


@app.get(
    "/get/bucket/{bucket_name}/objects",
    response_model=BucketObjectsResponse,
    tags=["get", "bucket"],
    summary="List archived object keys",
    description=(
        "Lists one page of keys under the archive's `pages/` prefix. Use the "
        "returned continuation token to retrieve subsequent pages. `max_keys` "
        "is limited to 1-1000; S3 listing failures return HTTP 502."
    ),
)
def list_archive_objects(
    bucket_name: str,
    continuation_token: Annotated[str | None, Query(
        description="Continuation token returned by the previous listing response.",
    )] = None,
    max_keys: Annotated[int, Query(
        ge=1,
        le=1000,
        description="Maximum number of object keys to return (1-1000).",
    )] = 1000,
):
    """List one page of archived object keys under the pages/ prefix."""
    try:
        request = {
            "Bucket": bucket_name,
            "Prefix": "pages/",
            "MaxKeys": max_keys,
        }
        if continuation_token:
            request["ContinuationToken"] = continuation_token
        response = s3.list_objects_v2(**request)
    except Exception as error:  # noqa: BLE001 - report the upstream failure
        logger.warning("Archive listing failed for bucket %s: %s", bucket_name, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not list archive objects in bucket '{bucket_name}'.",
        ) from error

    return BucketObjectsResponse(
        keys=[item["Key"] for item in response.get("Contents", []) if "Key" in item],
        is_truncated=response.get("IsTruncated", False),
        next_continuation_token=response.get("NextContinuationToken"),
    )


def _validate_archive_key(key: str):
    parts = key.split("/")
    if (
        len(parts) < 3
        or parts[0] != "pages"
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise HTTPException(status_code=404, detail="Archive object not found.")
    return parts


@app.get(
    "/get/bucket/{bucket_name}/objects/{key:path}",
    response_class=Response,
    tags=["get", "bucket"],
    summary="Read an archived object",
    description=(
        "Returns the contents of a `.json` or `.md` object whose key is under "
        "`pages/`. Binary attachment objects are not streamed through this "
        "endpoint; use the attachment URL endpoint instead. Invalid paths or "
        "unsupported file types return HTTP 404."
    ),
)
def get_archive_object(bucket_name: str, key: str):
    """Read an archived JSON or Markdown object."""
    _validate_archive_key(key)
    if key.endswith(".json"):
        media_type = "application/json"
    elif key.endswith(".md"):
        media_type = "text/markdown; charset=utf-8"
    else:
        raise HTTPException(status_code=404, detail="Archive object not found.")

    try:
        response = s3.get_object(Bucket=bucket_name, Key=key)
        try:
            content = response["Body"].read()
        finally:
            response["Body"].close()
    except Exception as error:  # noqa: BLE001 - report the upstream failure
        logger.warning("Archive object read failed for %s: %s", key, error)
        raise HTTPException(
            status_code=502,
            detail="Could not read the requested archive object.",
        ) from error

    return Response(content=content, media_type=media_type)


@app.get(
    "/get/bucket/{bucket_name}/attachment-url",
    response_model=PresignedUrlResponse,
    tags=["get", "bucket"],
    summary="Create a temporary attachment download URL",
    description=(
        "Creates a presigned S3 URL for an archived attachment binary. The key "
        "must identify an attachment version under `pages/.../attachments/.../versions/`; "
        "the URL expires after one hour. The API does not proxy the binary contents."
    ),
)
def get_archive_attachment_url(
    bucket_name: str,
    key: Annotated[str, Query(
        description=(
            "Full S3 object key for an archived attachment binary version under "
            "pages/<page_id>/attachments/<attachment_id>/versions/."
        ),
    )],
):
    """Generate a short-lived URL for an archived attachment."""
    parts = _validate_archive_key(key)
    if (
        len(parts) != 6
        or parts[2] != "attachments"
        or parts[4] != "versions"
        or key.endswith(".metadata.json")
    ):
        raise HTTPException(status_code=404, detail="Archive attachment not found.")

    try:
        url = s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket_name, "Key": key},
            ExpiresIn=3600,
        )
    except Exception as error:  # noqa: BLE001 - report the upstream failure
        logger.warning("Attachment URL generation failed for %s: %s", key, error)
        raise HTTPException(
            status_code=502,
            detail="Could not generate an archive attachment URL.",
        ) from error

    return PresignedUrlResponse(url=url)


@app.get(
    "/get/local/{local_directory_path:path}/hierarchy",
    response_model=BucketHierarchyResponse,
    tags=["get", "local"],
    summary="Get the local archive page hierarchy",
    description=(
        "Reads `export_state.json` from the selected local archive directory "
        "and returns its saved hierarchy forest. If no export state exists "
        "yet, an empty hierarchy is returned. The required "
        "`local_directory_path` is the path to the local archive directory."
    ),
)
def get_local_hierarchy(
    local_directory_path: str,
):
    """Return the saved page hierarchy from the selected local directory."""
    root = _resolve_local_directory(local_directory_path)
    try:
        state = load_state("", local_directory=str(root))
    except Exception as error:  # noqa: BLE001 - report the local read failure
        logger.warning("Could not read the local archive hierarchy: %s", error)
        raise HTTPException(
            status_code=502,
            detail="Could not read the local archive export state.",
        ) from error

    hierarchy = state.get("hierarchy", []) if isinstance(state, dict) else None
    if not isinstance(hierarchy, list):
        raise HTTPException(
            status_code=502,
            detail="The local archive export state has an invalid hierarchy.",
        )
    return BucketHierarchyResponse(hierarchy=hierarchy)


@app.get(
    "/get/local/{local_directory_path:path}/objects",
    response_model=BucketObjectsResponse,
    tags=["get", "local"],
    summary="List local archive object keys",
    description=(
        "Lists JSON, Markdown, and attachment files under the local archive's `pages/` "
        "directory. Results are paginated with an offset continuation token. "
        "The required `local_directory_path` is the path to the local archive "
        "directory."
    ),
)
def list_local_archive_objects(
    local_directory_path: str,
    continuation_token: Annotated[str | None, Query(
        description="Offset token returned by the previous listing response.",
    )] = None,
    max_keys: Annotated[int, Query(ge=1, le=1000)] = 1000,
):
    """List a page of relative archive keys stored under pages/."""
    root = _resolve_local_directory(local_directory_path)
    pages_root = root / "pages"
    keys = []
    try:
        if pages_root.is_dir():
            for candidate in pages_root.rglob("*"):
                if not candidate.is_file():
                    continue
                key = candidate.relative_to(root).as_posix()
                try:
                    _local_object_path(key, str(root))
                except (OSError, RuntimeError, ValueError):
                    continue
                keys.append(key)
    except (OSError, RuntimeError) as error:
        logger.warning("Local archive listing failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail="Could not list objects in the local archive.",
        ) from error

    keys.sort()
    try:
        offset = int(continuation_token) if continuation_token is not None else 0
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail="The local archive continuation token is invalid.",
        ) from error
    if offset < 0:
        raise HTTPException(
            status_code=400,
            detail="The local archive continuation token is invalid.",
        )

    page_keys = keys[offset:offset + max_keys]
    truncated = offset + len(page_keys) < len(keys)
    return BucketObjectsResponse(
        keys=page_keys,
        is_truncated=truncated,
        next_continuation_token=str(offset + len(page_keys)) if truncated else None,
    )


@app.get(
    "/get/local/{local_directory_path:path}/objects/{key:path}",
    response_class=Response,
    tags=["get", "local"],
    summary="Read a local archived object",
    description=(
        "Returns a `.json` or `.md` object under the selected local archive's "
        "`pages/` directory. Paths are constrained to that archive root; other "
        "files return HTTP 404. `local_directory_path` is the path to the local "
        "archive directory."
    ),
)
def get_local_archive_object(
    local_directory_path: str,
    key: str,
):
    """Read an archived JSON or Markdown object without exposing arbitrary local files."""
    _validate_archive_key(key)
    if key.endswith(".json"):
        media_type = "application/json"
    elif key.endswith(".md"):
        media_type = "text/markdown; charset=utf-8"
    else:
        raise HTTPException(status_code=404, detail="Archive object not found.")
    path = _local_archive_file(key, local_directory_path)
    try:
        content = path.read_bytes()
    except OSError as error:
        logger.warning("Local archive object read failed for %s: %s", key, error)
        raise HTTPException(
            status_code=502,
            detail="Could not read the requested local archive object.",
        ) from error
    return Response(content=content, media_type=media_type)


@app.get(
    "/get/local/{local_directory_path:path}/attachment",
    response_class=FileResponse,
    tags=["get", "local"],
    summary="Read a local archived attachment",
    description=(
        "Streams an archived attachment binary from the selected local "
        "archive. The key must identify a version under "
        "`pages/<page_id>/attachments/<attachment_id>/versions/`. The required "
        "`local_directory_path` is the path to the local archive directory."
    ),
)
def get_local_archive_attachment(
    local_directory_path: str,
    key: Annotated[str, Query(description="Full key of the archived attachment version.")],
):
    """Return one attachment binary from the local archive."""
    parts = _validate_archive_key(key)
    if (
        len(parts) != 6
        or parts[2] != "attachments"
        or parts[4] != "versions"
        or key.endswith(".metadata.json")
    ):
        raise HTTPException(status_code=404, detail="Archive attachment not found.")
    path = _local_archive_file(key, local_directory_path)
    return FileResponse(path)


@app.get(
    "/get/local/{local_directory_path:path}",
    response_model=BucketCheckResponse,
    response_model_exclude_none=True,
    tags=["get", "local"],
    summary="Check a local archive directory and count files",
    description=(
        "Checks the requested local archive directory and counts its files "
        "recursively. `local_directory_path` is the path to the directory. The "
        "directory must already exist and be writable; this route does not "
        "create it. No constraints are placed on the path beyond existence and "
        "writability."
    ),
)
def check_local_directory(local_directory_path: str):
    """Check a local archive directory without creating it."""
    directory = _resolve_local_directory(
        local_directory_path,
        require_exists=False,
    )
    if not directory.is_dir():
        return BucketCheckResponse(
            ok=False,
            detail="The requested local archive directory does not exist.",
        )
    if not os.access(directory, os.W_OK):
        return BucketCheckResponse(
            ok=False,
            detail="The requested local archive directory is not writable.",
        )
    try:
        object_count = sum(1 for path in directory.rglob("*") if path.is_file())
    except OSError as error:
        logger.warning("Could not count files in local directory %s: %s", directory, error)
        return BucketCheckResponse(
            ok=False,
            detail="The local archive directory exists but its files could not be listed.",
        )
    return BucketCheckResponse(
        ok=True,
        detail="The local archive directory exists and is writable.",
        object_count=object_count,
        full_path=str(directory),
    )


# ---------------------------------------------------------------------------
# Page check
# ---------------------------------------------------------------------------


@app.get(
    "/get/page/{page_id}",
    response_model=PageCheckResponse,
    response_model_exclude_unset=True,
    tags=["get", "page"],
    summary="Get page metadata and resource counts",
    description=(
        "Checks that the Confluence page is accessible and returns its title, "
        "latest version number, counts of comments, attachments, and direct "
        "child pages, plus its direct parent ID. On an upstream lookup failure "
        "the response has `ok: false` and omits unavailable metadata."
    ),
)
def check_page_get(page_id: str):
    """Return metadata for the requested page."""
    return _check_page(page_id)


def _check_page(page_id: str):
    try:
        page = get_page(page_id, {"expand": "version,ancestors"})
        title = page.get("title", "<no title>")
        version_count = page["version"]["number"]
        comments = get_page_comments(
            page_id,
            include_excluded=True,
            include_content=False,
        )
        attachments = get_attachments(page_id)
        children = get_child_pages(page_id)
    except Exception as error:  # noqa: BLE001 - report, do not 500
        logger.warning("Page check failed for %s: %s", page_id, error)
        return PageCheckResponse(
            ok=False,
            detail=(
                f"Page '{page_id}' could not be accessed or does not exist "
                "in Confluence."
            ),
        )

    return PageCheckResponse(
        ok=True,
        detail=f"Page '{title}' ({page_id}) reachable.",
        page_title=title,
        version_count=version_count,
        comment_count=len(comments),
        attachment_count=len(attachments),
        child_page_count=len(children),
        parent_page_id=(
            str(page["ancestors"][-1]["id"])
            if page.get("ancestors")
            else None
        ),
    )


@app.get(
    "/get/page/{page_id}/tree",
    response_model=PageTreeNode,
    tags=["get", "page"],
    summary="Get a page and its descendant tree",
    description=(
        "Returns the requested page as the root of a nested tree containing all "
        "descendant pages. Descendants are discovered through Confluence CQL "
        "when available, with child-page traversal as a supported fallback. "
        "Confluence lookup failures return HTTP 404 or 502."
    ),
)
def check_page_tree(page_id: str):
    """Return the full descendant tree rooted at the requested page."""
    try:
        page = get_page(page_id)
        return _build_page_tree(
            page_id,
            page.get("title", "<no title>"),
            get_descendant_pages(page_id),
        )
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not build page tree for %s: %s", page_id, error)
        raise _page_http_exception(page_id, error) from error


def _build_page_tree(page_id: str, title: str, descendants: list[dict]) -> PageTreeNode:
    root_id = str(page_id)
    nodes = {
        root_id: PageTreeNode(page_id=root_id, title=title),
    }

    for page in descendants:
        child_id = str(page["id"])
        nodes.setdefault(
            child_id,
            PageTreeNode(page_id=child_id, title=page.get("title", "<no title>")),
        )

    for page in descendants:
        child_id = str(page["id"])
        parent_id = str(page.get("parent_id") or root_id)
        parent = nodes.get(parent_id, nodes[root_id])
        if not any(child.page_id == child_id for child in parent.children):
            parent.children.append(nodes[child_id])

    return nodes[root_id]


def _page_http_exception(page_id: str, error: Exception) -> HTTPException:
    upstream_response = getattr(error, "response", None)
    if isinstance(upstream_response, dict):
        status_code = upstream_response.get("ResponseMetadata", {}).get(
            "HTTPStatusCode"
        )
    else:
        status_code = getattr(upstream_response, "status_code", None)
    return HTTPException(
        status_code=404 if status_code == 404 else 502,
        detail=(
            f"Page '{page_id}' could not be accessed or does not exist "
            "in Confluence."
        ),
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_timestamp_range(
    start_timestamp: datetime | None,
    end_timestamp: datetime | None,
):
    if (
        start_timestamp
        and end_timestamp
        and _as_utc(start_timestamp) > _as_utc(end_timestamp)
    ):
        raise HTTPException(
            status_code=422,
            detail="start_timestamp must be less than or equal to end_timestamp.",
        )


def _filter_by_timestamp(
    items: list[dict],
    start_timestamp: datetime | None,
    end_timestamp: datetime | None,
    *timestamp_paths: tuple[str, ...],
) -> list[dict]:
    if start_timestamp is None and end_timestamp is None:
        return items
    _validate_timestamp_range(start_timestamp, end_timestamp)
    start = _as_utc(start_timestamp) if start_timestamp else None
    end = _as_utc(end_timestamp) if end_timestamp else None

    filtered = []
    for item in items:
        raw_timestamp = None
        for path in timestamp_paths:
            value: Any = item
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
            if value:
                raw_timestamp = value
                break
        if not raw_timestamp:
            continue
        try:
            timestamp = datetime.fromisoformat(
                str(raw_timestamp).replace("Z", "+00:00")
            )
        except ValueError:
            continue
        timestamp = _as_utc(timestamp)
        if start and timestamp < start:
            continue
        if end and timestamp > end:
            continue
        filtered.append(item)
    return filtered


@app.get(
    "/get/page/{page_id}/versions",
    response_model=PageVersionsResponse,
    tags=["get", "page"],
    summary="List page version history",
    description=(
        "Returns Confluence version metadata for the page, optionally filtered "
        "by an inclusive ISO-8601 timestamp interval. Timestamps without a time "
        "zone are interpreted as UTC. Either boundary may be omitted; if both "
        "are supplied, the start must not be later than the end."
    ),
)
def check_page_versions(
    page_id: str,
    start_timestamp: Annotated[datetime | None, Query(
        description="Inclusive ISO-8601 lower bound; a timezone-free value is UTC.",
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description="Inclusive ISO-8601 upper bound; a timezone-free value is UTC.",
    )] = None,
):
    _validate_timestamp_range(start_timestamp, end_timestamp)
    try:
        versions = get_page_versions(page_id)
        versions = _filter_by_timestamp(
            versions, start_timestamp, end_timestamp, ("when",)
        )
        return PageVersionsResponse(
            page_id=page_id,
            versions=versions,
        )
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not list versions for page %s: %s", page_id, error)
        raise _page_http_exception(page_id, error) from error


@app.get(
    "/get/page/{page_id}/parent",
    response_model=PageParentResponse,
    tags=["get", "page"],
    summary="Get the direct parent page",
    description=(
        "Returns the ID of the page's immediate Confluence parent, or `null` "
        "when the requested page is a root page."
    ),
)
def check_page_parent(page_id: str):
    try:
        page = get_page(page_id, {"expand": "ancestors"})
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not get parent for page %s: %s", page_id, error)
        raise _page_http_exception(page_id, error) from error

    ancestors = page.get("ancestors") or []
    return PageParentResponse(
        page_id=page_id,
        parent_page_id=str(ancestors[-1]["id"]) if ancestors else None,
    )


@app.get(
    "/get/page/{page_id}/children",
    response_model=PageChildrenResponse,
    tags=["get", "page"],
    summary="List direct child pages",
    description=(
        "Returns the IDs of the requested page's immediate child pages. "
        "Descendants below that level are not included."
    ),
)
def check_page_children(page_id: str):
    try:
        children = get_child_pages(page_id)
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not list children for page %s: %s", page_id, error)
        raise _page_http_exception(page_id, error) from error

    return PageChildrenResponse(
        page_id=page_id,
        children=[str(child["id"]) for child in children],
    )


@app.get(
    "/get/page/{page_id}/comments",
    response_model=PageCommentsResponse,
    tags=["get", "page"],
    summary="List page comments",
    description=(
        "Returns footer and inline comments associated with the page, including "
        "excluded comment IDs for inspection. Optional inclusive ISO-8601 "
        "timestamp boundaries filter comments by their available version or "
        "creation timestamp. Invalid or reversed intervals return HTTP 422."
    ),
)
def check_page_comments(
    page_id: str,
    start_timestamp: Annotated[datetime | None, Query(
        description="Inclusive ISO-8601 lower bound; a timezone-free value is UTC.",
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description="Inclusive ISO-8601 upper bound; a timezone-free value is UTC.",
    )] = None,
):
    _validate_timestamp_range(start_timestamp, end_timestamp)
    try:
        comments = get_page_comments(page_id, include_excluded=True)
        comments = _filter_by_timestamp(
            comments,
            start_timestamp,
            end_timestamp,
            ("version", "when"),
            ("history", "createdDate"),
            ("version", "createdDate"),
        )
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not list comments for page %s: %s", page_id, error)
        raise _page_http_exception(page_id, error) from error

    return PageCommentsResponse(page_id=page_id, comments=comments)


@app.get(
    "/get/page/{page_id}/attachments",
    response_model=PageAttachmentsResponse,
    tags=["get", "page"],
    summary="List page attachments",
    description=(
        "Returns the attachments associated with the Confluence page, including "
        "the metadata provided by the Confluence Content API. This endpoint "
        "does not download attachment binaries."
    ),
)
def check_page_attachments(page_id: str):
    try:
        attachments = get_attachments(page_id)
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not list attachments for page %s: %s", page_id, error)
        raise _page_http_exception(page_id, error) from error

    return PageAttachmentsResponse(page_id=page_id, attachments=attachments)


# ---------------------------------------------------------------------------
# Space queries
# ---------------------------------------------------------------------------


def _resolve_space_root(space_name: str) -> tuple[str, str, str]:
    """Resolve a space name or key to ``(space_key, space_name, root_page_id)``."""
    identifier = (space_name or "").strip()
    if not identifier:
        raise HTTPException(
            status_code=422,
            detail="space_name must not be empty.",
        )

    try:
        space = find_space(identifier)
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not look up Confluence space %s: %s", identifier, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not look up Confluence space '{identifier}': {error}",
        ) from error

    if not space:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Space '{identifier}' does not exist or the token cannot "
                "access it."
            ),
        )

    root_page_id = space_homepage_id(space)
    if not root_page_id:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Space '{identifier}' exists but has no accessible homepage."
            ),
        )

    space_key = str(space.get("key") or "")
    if not space_key:
        raise HTTPException(
            status_code=502,
            detail=f"Space '{identifier}' has no key in the Confluence response.",
        )

    return space_key, str(space.get("name") or identifier), root_page_id


@app.get(
    "/get/space/all",
    response_model=SpaceListResponse,
    tags=["get", "space"],
    summary="List all accessible Confluence spaces",
    description=(
        "Returns every Confluence space visible to the configured token, "
        "ordered as Confluence returns them. Each entry contains the space key, "
        "the display name, and the homepage page ID. A space without an "
        "accessible homepage has `page_id: null`. Only spaces the token can "
        "view are returned."
    ),
)
def list_confluence_spaces():
    try:
        spaces = get_spaces()
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not list Confluence spaces: %s", error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not list Confluence spaces: {error}",
        ) from error

    valid_spaces = [
        space for space in spaces if space_homepage_id(space)
    ]
    return SpaceListResponse(
        spaces=[
            SpaceListItem(
                space_key=str(space.get("key") or ""),
                space_name=str(space.get("name") or ""),
                page_id=space_homepage_id(space),
            )
            for space in valid_spaces
        ]
    )


@app.get(
    "/get/space/{space_name:path}",
    response_model=SpaceDetailsResponse,
    tags=["get", "space"],
    summary="Get a space homepage and content totals",
    description=(
        "Looks up a Confluence space by display name or key, case-insensitively, "
        "and returns its homepage page ID together with live totals: pages, "
        "versions, attachments, and comments. Totals include only content the "
        "token can view. `total_versions` is the sum of each page's latest "
        "version number. If the space does not exist or the token cannot access "
        "it, the response is HTTP 404 with an explanatory message."
    ),
)
def get_space_details(space_name: str):
    space_key, resolved_name, root_page_id = _resolve_space_root(space_name)

    try:
        statistics = get_space_statistics(space_key)
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning(
            "Could not compute statistics for Confluence space %s: %s",
            space_key,
            error,
        )
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not compute statistics for space '{space_name}': {error}"
            ),
        ) from error

    return SpaceDetailsResponse(
        space_key=space_key,
        space_name=resolved_name,
        root_page_id=root_page_id,
        **statistics,
    )


# ---------------------------------------------------------------------------
# Page delete (S3 only, never destructive calls to Confluence)
# ---------------------------------------------------------------------------


@app.post(
    "/delete/bucket/{bucket_name}/page/{page_id}",
    response_model=CheckResponse,
    tags=["delete", "bucket"],
    summary="Delete an archived page and its resources",
    description=(
        "Permanently deletes every S3 object under `pages/{page_id}/`, including "
        "page versions, attachment binaries and metadata, and comments, then "
        "removes the matching page and resource records from export state. "
        "Set `recursive=true` to also delete all descendant pages and their "
        "archived objects. With `recursive=false` (the default) only the "
        "specified page is deleted; the deleted page is removed from the saved "
        "hierarchy and its direct children become root-level entries. With "
        "`recursive=true` the entire subtree rooted at the page is removed from "
        "the hierarchy. This never deletes content from Confluence. Requires "
        "the explicit query parameter `allow=true`; deletion cannot be undone."
    ),
)
def delete_page(
    bucket_name: str,
    page_id: str,
    recursive: Annotated[bool, Query(
        description="When true, delete the requested page and all descendant pages.",
    )] = False,
    allow: Annotated[bool, Query(
        description="Must be true to confirm permanent deletion of archived data.",
    )] = False,
):
    """Delete all objects for a Confluence page from the specified bucket.

    No destructive calls are made to Confluence. Before deleting, verify that
    the page has archived objects in the specified bucket.
    """
    if not allow:
        raise HTTPException(
            status_code=403,
            detail="Deletion is disabled. Pass allow=true to confirm this operation.",
        )
    _validate_archive_id(page_id, "page_id")

    # Determine which pages to delete.
    if recursive:
        try:
            all_page_ids = get_all_pages(page_id)
        except Exception as error:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to enumerate descendant pages for '{page_id}': {error}",
            ) from error
    else:
        all_page_ids = [page_id]

    # 1. Verify that the bucket exists.
    try:
        s3.head_bucket(Bucket=bucket_name)
    except Exception as error:  # noqa: BLE001 - report, do not 500
        logger.warning("Delete page: bucket %s not accessible: %s", bucket_name, error)
        return CheckResponse(ok=False, detail=str(error))

    # 2. List the objects in the bucket under every page prefix.
    paginator = s3.get_paginator("list_objects_v2")
    all_object_keys = []
    deleted_pages = []
    for pid in all_page_ids:
        prefix = f"pages/{pid}/"
        object_keys = []
        for page_result in paginator.paginate(Bucket=bucket_name, Prefix=prefix):
            for obj in page_result.get("Contents", []):
                object_keys.append(obj["Key"])
        if object_keys:
            all_object_keys.extend(object_keys)
            deleted_pages.append(pid)

    if not all_object_keys:
        return CheckResponse(
            ok=False,
            detail=f"Page '{page_id}' not found in bucket '{bucket_name}'.",
        )

    # 3. Delete objects in batches of at most 1,000 (the S3 delete_objects limit).
    deleted_count = 0
    for i in range(0, len(all_object_keys), 1000):
        batch = all_object_keys[i : i + 1000]
        s3.delete_objects(
            Bucket=bucket_name,
            Delete={"Objects": [{"Key": key} for key in batch]},
        )
        deleted_count += len(batch)

    try:
        state = load_state(page_id, bucket=bucket_name)
        deleted_set = {str(pid) for pid in deleted_pages}
        for pid in deleted_pages:
            state.get("pages", {}).pop(str(pid), None)
        for category in ("attachments", "comments"):
            state[category] = {
                resource_id: entry
                for resource_id, entry in state.get(category, {}).items()
                if str(entry.get("page_id")) not in deleted_set
            }
        if recursive:
            state["hierarchy"] = _remove_subtree_from_hierarchy(
                state.get("hierarchy", []), page_id
            )
        else:
            state["hierarchy"] = _remove_page_from_hierarchy(
                state.get("hierarchy", []), page_id
            )
        recompute_stats(state)
        save_state(state, bucket=bucket_name)
    except Exception as error:  # noqa: BLE001 - report the state persistence failure
        logger.exception("Page objects deleted but export state update failed for %s", page_id)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Page objects were deleted, but export state could not be "
                f"updated for '{page_id}'."
            ),
        ) from error

    page_list = ", ".join(f"'{pid}'" for pid in deleted_pages)
    return CheckResponse(
        ok=True,
        detail=(
            f"Deleted {deleted_count} object(s) for page(s) {page_list} "
            f"from bucket '{bucket_name}'."
        ),
    )


@app.post(
    "/delete/bucket/{bucket_name}/page/{page_id}/version/{version_index}",
    response_model=CheckResponse,
    tags=["delete", "bucket"],
    summary="Delete one archived page version",
    description=(
        "Permanently deletes the JSON object for the specified Confluence page "
        "version and removes that version from export state, marking the page "
        "incomplete. Requires `allow=true`; the version number must be at least 1. "
        "This does not change Confluence."
    ),
)
def delete_page_version(
    bucket_name: str,
    page_id: str,
    version_index: int,
    allow: Annotated[bool, Query(
        description="Must be true to confirm permanent deletion of archived data.",
    )] = False,
):
    """Delete one archived page version after explicit confirmation."""
    if not allow:
        raise HTTPException(
            status_code=403,
            detail="Deletion is disabled. Pass allow=true to confirm this operation.",
        )
    _validate_archive_id(page_id, "page_id")
    if version_index < 1:
        raise HTTPException(status_code=422, detail="version_index must be at least 1.")

    key = f"pages/{page_id}/versions/{version_index}.json"
    try:
        s3.head_object(Bucket=bucket_name, Key=key)
    except Exception as error:  # noqa: BLE001 - distinguish missing from inaccessible
        raise _object_http_exception(bucket_name, key, error) from error

    try:
        state = load_state(page_id, bucket=bucket_name)
        s3.delete_object(Bucket=bucket_name, Key=key)
        page_state = state.get("pages", {}).get(page_id)
        if page_state:
            page_state["exported_versions"] = [
                number
                for number in page_state.get("exported_versions", [])
                if int(number) != version_index
            ]
            page_state["status"] = "in_progress"
            recompute_stats(state)
            save_state(state, bucket=bucket_name)
    except Exception as error:  # noqa: BLE001 - surface upstream deletion failure
        logger.warning("Could not delete page version %s: %s", key, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not delete page version {version_index} for '{page_id}'.",
        ) from error

    return CheckResponse(
        ok=True,
        detail=f"Deleted version {version_index} of page '{page_id}' from bucket '{bucket_name}'.",
    )


@app.post(
    "/delete/bucket/{bucket_name}/page/{page_id}/comment/{comment_index}",
    response_model=CheckResponse,
    tags=["delete", "bucket"],
    summary="Delete one archived comment",
    description=(
        "Permanently deletes the selected comment's metadata and all archived "
        "comment versions under the specified page, then removes the comment "
        "from export state. `comment_index` is the Confluence comment ID. "
        "Requires `allow=true`; this does not change Confluence."
    ),
)
def delete_page_comment(
    bucket_name: str,
    page_id: str,
    comment_index: str,
    allow: Annotated[bool, Query(
        description="Must be true to confirm permanent deletion of archived data.",
    )] = False,
):
    """Delete one archived comment, addressed by its Confluence comment ID."""
    if not allow:
        raise HTTPException(
            status_code=403,
            detail="Deletion is disabled. Pass allow=true to confirm this operation.",
        )
    _validate_archive_id(page_id, "page_id")
    _validate_archive_id(comment_index, "comment_index")

    prefix = f"pages/{page_id}/comments/{comment_index}/"
    try:
        paginator = s3.get_paginator("list_objects_v2")
        object_keys = [
            item["Key"]
            for result in paginator.paginate(Bucket=bucket_name, Prefix=prefix)
            for item in result.get("Contents", [])
            if "Key" in item
        ]
    except Exception as error:  # noqa: BLE001 - surface S3 listing failures
        logger.warning("Could not list comment archive objects under %s: %s", prefix, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not access comment '{comment_index}' in bucket '{bucket_name}'.",
        ) from error
    if not object_keys:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Comment '{comment_index}' not found for page '{page_id}' "
                f"in bucket '{bucket_name}'."
            ),
        )

    try:
        for offset in range(0, len(object_keys), 1000):
            batch = object_keys[offset : offset + 1000]
            s3.delete_objects(
                Bucket=bucket_name,
                Delete={"Objects": [{"Key": key} for key in batch]},
            )
        state = load_state(page_id, bucket=bucket_name)
        state.get("comments", {}).pop(comment_index, None)
        recompute_stats(state)
        save_state(state, bucket=bucket_name)
    except Exception as error:  # noqa: BLE001 - surface deletion/state failures
        logger.warning("Could not delete archived comment %s: %s", comment_index, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not delete comment '{comment_index}' from bucket '{bucket_name}'.",
        ) from error

    return CheckResponse(
        ok=True,
        detail=(
            f"Deleted comment '{comment_index}' from page '{page_id}' "
            f"in bucket '{bucket_name}'."
        ),
    )


# ---------------------------------------------------------------------------
# Page delete (local only, never destructive calls to Confluence)
# ---------------------------------------------------------------------------


@app.post(
    "/delete/local/{local_directory_path:path}/page/{page_id}",
    response_model=CheckResponse,
    tags=["delete", "local"],
    summary="Delete an archived page and its resources",
    description=(
        "Permanently deletes every file under `pages/{page_id}/` in the selected "
        "local archive directory, including page versions, attachment binaries "
        "and metadata, and comments, then removes the matching page and resource "
        "records from export state. Set `recursive=true` to also delete all "
        "descendant pages and their archived files. With `recursive=false` (the "
        "default) only the specified page is deleted; the deleted page is removed "
        "from the saved hierarchy and its direct children become root-level "
        "entries. With `recursive=true` the entire subtree rooted at the page is "
        "removed from the hierarchy. This never deletes content from Confluence. "
        "Requires the explicit query parameter `allow=true`; deletion cannot be "
        "undone. The directory must already exist and be writable; this route "
        "does not create it."
    ),
)
def delete_local_page(
    local_directory_path: str,
    page_id: str,
    recursive: Annotated[bool, Query(
        description="When true, delete the requested page and all descendant pages.",
    )] = False,
    allow: Annotated[bool, Query(
        description="Must be true to confirm permanent deletion of archived data.",
    )] = False,
):
    """Delete all objects for a Confluence page from the specified local directory.

    No destructive calls are made to Confluence. Before deleting, verify that
    the page has archived objects in the specified directory.
    """
    if not allow:
        raise HTTPException(
            status_code=403,
            detail="Deletion is disabled. Pass allow=true to confirm this operation.",
        )
    _validate_archive_id(page_id, "page_id")
    root = _resolve_local_directory(local_directory_path, require_writable=True)

    # Determine which pages to delete.
    if recursive:
        try:
            all_page_ids = get_all_pages(page_id)
        except Exception as error:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to enumerate descendant pages for '{page_id}': {error}",
            ) from error
    else:
        all_page_ids = [page_id]

    # Collect page directories that exist and count their files.
    all_file_paths = []
    deleted_pages = []
    for pid in all_page_ids:
        page_dir = root / "pages" / str(pid)
        if page_dir.is_dir():
            file_paths = [path for path in page_dir.rglob("*") if path.is_file()]
            all_file_paths.extend(file_paths)
            deleted_pages.append(str(pid))

    if not deleted_pages:
        return CheckResponse(
            ok=False,
            detail=f"Page '{page_id}' not found in local directory '{root}'.",
        )

    deleted_count = len(all_file_paths)
    for pid in deleted_pages:
        shutil.rmtree(root / "pages" / pid)

    try:
        state = load_state(page_id, local_directory=str(root))
        deleted_set = set(deleted_pages)
        for pid in deleted_pages:
            state.get("pages", {}).pop(pid, None)
        for category in ("attachments", "comments"):
            state[category] = {
                resource_id: entry
                for resource_id, entry in state.get(category, {}).items()
                if str(entry.get("page_id")) not in deleted_set
            }
        if recursive:
            state["hierarchy"] = _remove_subtree_from_hierarchy(
                state.get("hierarchy", []), page_id
            )
        else:
            state["hierarchy"] = _remove_page_from_hierarchy(
                state.get("hierarchy", []), page_id
            )
        recompute_stats(state)
        save_state(state, local_directory=str(root))
    except Exception as error:  # noqa: BLE001 - report the state persistence failure
        logger.exception("Page objects deleted but export state update failed for %s", page_id)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Page objects were deleted, but export state could not be "
                f"updated for '{page_id}'."
            ),
        ) from error

    page_list = ", ".join(f"'{pid}'" for pid in deleted_pages)
    return CheckResponse(
        ok=True,
        detail=(
            f"Deleted {deleted_count} object(s) for page(s) {page_list} "
            f"from local directory '{root}'."
        ),
    )


@app.post(
    "/delete/local/{local_directory_path:path}/page/{page_id}/version/{version_index}",
    response_model=CheckResponse,
    tags=["delete", "local"],
    summary="Delete one archived page version",
    description=(
        "Permanently deletes the JSON object for the specified Confluence page "
        "version and removes that version from export state, marking the page "
        "incomplete. Requires `allow=true`; the version number must be at least 1. "
        "This does not change Confluence. The directory must already exist and "
        "be writable; this route does not create it."
    ),
)
def delete_local_page_version(
    local_directory_path: str,
    page_id: str,
    version_index: int,
    allow: Annotated[bool, Query(
        description="Must be true to confirm permanent deletion of archived data.",
    )] = False,
):
    """Delete one archived page version after explicit confirmation."""
    if not allow:
        raise HTTPException(
            status_code=403,
            detail="Deletion is disabled. Pass allow=true to confirm this operation.",
        )
    _validate_archive_id(page_id, "page_id")
    if version_index < 1:
        raise HTTPException(status_code=422, detail="version_index must be at least 1.")

    root = _resolve_local_directory(local_directory_path, require_writable=True)
    key = f"pages/{page_id}/versions/{version_index}.json"
    path = root / key
    if not path.is_file():
        raise HTTPException(
            status_code=404,
            detail=(
                f"Object '{key}' could not be accessed or does not exist "
                f"in local directory '{root}'."
            ),
        )

    try:
        state = load_state(page_id, local_directory=str(root))
        path.unlink()
        page_state = state.get("pages", {}).get(page_id)
        if page_state:
            page_state["exported_versions"] = [
                number
                for number in page_state.get("exported_versions", [])
                if int(number) != version_index
            ]
            page_state["status"] = "in_progress"
            recompute_stats(state)
            save_state(state, local_directory=str(root))
    except Exception as error:  # noqa: BLE001 - surface upstream deletion failure
        logger.warning("Could not delete page version %s: %s", key, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not delete page version {version_index} for '{page_id}'.",
        ) from error

    return CheckResponse(
        ok=True,
        detail=(
            f"Deleted version {version_index} of page '{page_id}' "
            f"from local directory '{root}'."
        ),
    )


@app.post(
    "/delete/local/{local_directory_path:path}/page/{page_id}/comment/{comment_index}",
    response_model=CheckResponse,
    tags=["delete", "local"],
    summary="Delete one archived comment",
    description=(
        "Permanently deletes the selected comment's metadata and all archived "
        "comment versions under the specified page, then removes the comment "
        "from export state. `comment_index` is the Confluence comment ID. "
        "Requires `allow=true`; this does not change Confluence. The directory "
        "must already exist and be writable; this route does not create it."
    ),
)
def delete_local_page_comment(
    local_directory_path: str,
    page_id: str,
    comment_index: str,
    allow: Annotated[bool, Query(
        description="Must be true to confirm permanent deletion of archived data.",
    )] = False,
):
    """Delete one archived comment, addressed by its Confluence comment ID."""
    if not allow:
        raise HTTPException(
            status_code=403,
            detail="Deletion is disabled. Pass allow=true to confirm this operation.",
        )
    _validate_archive_id(page_id, "page_id")
    _validate_archive_id(comment_index, "comment_index")

    root = _resolve_local_directory(local_directory_path, require_writable=True)
    comment_dir = root / "pages" / page_id / "comments" / comment_index
    file_paths = [path for path in comment_dir.rglob("*") if path.is_file()]
    if not file_paths:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Comment '{comment_index}' not found for page '{page_id}' "
                f"in local directory '{root}'."
            ),
        )

    shutil.rmtree(comment_dir)

    try:
        state = load_state(page_id, local_directory=str(root))
        state.get("comments", {}).pop(comment_index, None)
        recompute_stats(state)
        save_state(state, local_directory=str(root))
    except Exception as error:  # noqa: BLE001 - surface deletion/state failures
        logger.warning("Could not delete archived comment %s: %s", comment_index, error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not delete comment '{comment_index}' from local directory '{root}'.",
        ) from error

    return CheckResponse(
        ok=True,
        detail=(
            f"Deleted comment '{comment_index}' from page '{page_id}' "
            f"in local directory '{root}'."
        ),
    )


def _object_http_exception(bucket_name: str, key: str, error: Exception) -> HTTPException:
    logger.warning("Could not access object %s in bucket %s: %s", key, bucket_name, error)
    error_response = getattr(error, "response", None)
    if isinstance(error_response, dict):
        status_code = error_response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        error_code = error_response.get("Error", {}).get("Code")
    else:
        status_code = getattr(error_response, "status_code", None)
        error_code = None
    return HTTPException(
        status_code=(
            404
            if status_code == 404 or error_code in ("404", "NoSuchKey", "NotFound")
            else 502
        ),
        detail=f"Object '{key}' could not be accessed or does not exist in bucket '{bucket_name}'.",
    )


def _validate_archive_id(value: str, field_name: str):
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise HTTPException(status_code=422, detail=f"Invalid {field_name}.")


def _hierarchy_nodes(forest: list[dict]) -> tuple[dict[str, dict], dict[str, str], list[str]]:
    nodes = {}
    parents = {}
    roots = []
    seen_edges = set()
    stack = [(entry, None) for entry in reversed(forest)]
    while stack:
        entry, parent_id = stack.pop()
        page_id = str(entry["root"])
        if page_id not in nodes:
            nodes[page_id] = {"root": page_id, "children": []}
            parents[page_id] = parent_id
            if parent_id is None:
                roots.append(page_id)
        edge = (parent_id, page_id)
        if edge in seen_edges:
            continue
        seen_edges.add(edge)
        stack.extend(
            (child, page_id)
            for child in reversed(entry.get("children", []))
        )
    return nodes, parents, roots


def _merge_hierarchy(
    forest: list[dict],
    requested_page_id: str,
    relations: list[dict],
    archived_page_ids: set[str],
    *,
    skip_existing_request: bool = True,
) -> list[dict]:
    nodes, parents, old_roots = _hierarchy_nodes(forest)
    requested_page_id = str(requested_page_id)
    if skip_existing_request and requested_page_id in nodes:
        return forest

    original_ids = set(nodes)
    relation_by_id = {
        str(relation["id"]): relation
        for relation in relations
        if str(relation["id"]) in archived_page_ids
    }
    for page_id in relation_by_id:
        nodes.setdefault(page_id, {"root": page_id, "children": []})
        parents.setdefault(page_id, None)

    for page_id, relation in relation_by_id.items():
        parent_id = relation.get("parent_id")
        parent_id = str(parent_id) if parent_id is not None else None
        if parent_id == page_id:
            continue
        if parent_id in nodes:
            ancestor_id = parent_id
            cycle = False
            seen = set()
            while ancestor_id is not None and ancestor_id not in seen:
                if ancestor_id == page_id:
                    cycle = True
                    break
                seen.add(ancestor_id)
                ancestor_id = parents.get(ancestor_id)
            if not cycle:
                parents[page_id] = parent_id
        elif page_id not in original_ids:
            parents[page_id] = None

    ordered_ids = list(nodes)
    root_ids = [page_id for page_id in old_roots if parents.get(page_id) is None]
    root_ids.extend(
        page_id
        for page_id in ordered_ids
        if parents.get(page_id) is None and page_id not in root_ids
    )

    for node in nodes.values():
        node["children"] = []
    for page_id in ordered_ids:
        parent_id = parents.get(page_id)
        if parent_id in nodes:
            nodes[parent_id]["children"].append(nodes[page_id])

    return [nodes[page_id] for page_id in root_ids]


def _remove_page_from_hierarchy(forest: list[dict], page_id: str) -> list[dict]:
    """Remove a single page from the hierarchy forest.

    Only the requested page is removed (not its descendants recursively).
    - If the page has no children, it is simply dropped from the forest.
    - If the page is a parent, its children become independent root-level
      trees in the resulting hierarchy list.
    Other nodes are left untouched.
    """
    page_id = str(page_id)
    result: list[dict] = []
    promoted: list[dict] = []

    def _process(children: list[dict], sink: list[dict]):
        for node in children:
            if str(node.get("root")) == page_id:
                # Remove this page; its direct children become independent roots.
                promoted.extend(node.get("children", []))
            else:
                kept_children: list[dict] = []
                _process(node.get("children", []), kept_children)
                sink.append({"root": node.get("root"), "children": kept_children})

    _process(list(forest), result)
    result.extend(promoted)
    return result


def _remove_subtree_from_hierarchy(forest: list[dict], page_id: str) -> list[dict]:
    """Remove an entire subtree from the hierarchy forest.

    Removes the page identified by `page_id` together with all of its
    descendants (children, grandchildren, and so on). No promotion is done
    because the whole subtree is being deleted. Other branches of the forest
    are left untouched.
    """
    page_id = str(page_id)
    result: list[dict] = []

    def _process(children: list[dict], sink: list[dict]):
        for node in children:
            if str(node.get("root")) == page_id:
                # Skip this node and every descendant beneath it.
                continue
            kept_children: list[dict] = []
            _process(node.get("children", []), kept_children)
            sink.append({"root": node.get("root"), "children": kept_children})

    _process(list(forest), result)
    return result


def _initialize_page_hierarchy(state: dict) -> list[dict]:
    forest = state.get("hierarchy")
    archived_page_ids = [
        str(page_id)
        for page_id, entry in state.get("pages", {}).items()
        if entry.get("status") == "completed" or entry.get("exported_versions")
    ]
    if isinstance(forest, list) and (forest or not archived_page_ids):
        return forest

    relations = []
    try:
        for page_id in archived_page_ids:
            entry = state.get("pages", {}).get(page_id, {})
            if "parent_page_id" in entry:
                parent_id = entry["parent_page_id"]
            else:
                page = get_page(page_id, {"expand": "ancestors"})
                ancestors = page.get("ancestors") or []
                parent_id = ancestors[-1]["id"] if ancestors else None
                entry["parent_page_id"] = (
                    str(parent_id) if parent_id is not None else None
                )
            relations.append({"id": page_id, "parent_id": parent_id})
    except Exception as error:
        logger.exception("Could not initialize page hierarchy from archived pages")
        raise HTTPException(
            status_code=502,
            detail=f"Could not initialize the archive page hierarchy: {error}",
        ) from error

    state["hierarchy"] = _merge_hierarchy(
        forest if isinstance(forest, list) else [],
        "",
        relations,
        set(archived_page_ids),
        skip_existing_request=False,
    )
    return state["hierarchy"]


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


@app.post(
    "/export/page/{page_id}/s3",
    response_model=ArchiveResponse,
    tags=["export", "page"],
    summary="Export a page or page subtree to S3",
    description=(
        "Archives page content versions, attachment versions, comments, and "
        "resource metadata to the required S3-compatible bucket. By default "
        "exports only the requested page; set `recursive=true` to include all "
        "descendants. Optional inclusive ISO-8601 timestamp boundaries select "
        "versions for pages, attachments, and comments without replacing their "
        "full-history metadata. Results report per-page success or failure; "
        "completed objects are recorded in the bucket's `export_state.json` so "
        "the operation can be resumed safely. A page with no matching version "
        "in the requested interval is reported as failed."
    ),
)
def export_page_path(
    page_id: str,
    bucket: Annotated[str, Query(
        description="Required destination S3 bucket for the archive.",
    )],
    recursive: Annotated[bool, Query(
        description="When true, export the requested page and all descendants.",
    )] = False,
    start_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 lower bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 upper bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
):
    """Export one page or its subtree, optionally limited to a time interval."""
    return _archive(
        page_id,
        recursive,
        bucket,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )


@app.post(
    "/export/page/{page_id}/local",
    response_model=LocalArchiveResponse,
    tags=["export", "page"],
    summary="Export a page or page subtree to a local directory",
    description=(
        "Archives page content versions, attachment versions, comments, and "
        "resource metadata to the required `local_directory_path`. The selected "
        "directory must already exist and be writable; the API does not create "
        "it. No constraints are placed on the path beyond existence and "
        "writability, and paths may be absolute or relative, POSIX or Windows "
        r"(drive letters such as C:\Users\...). "
        "By default exports only the requested page; set `recursive=true` to "
        "include all descendants. Optional inclusive ISO-8601 timestamp "
        "boundaries select versions for pages, attachments, and comments. "
        "Progress is stored in `export_state.json` inside the local directory "
        "so the operation can be resumed safely. Paths are interpreted in the "
        "API process/container filesystem, not the caller's filesystem."
    ),
)
def export_page_local_path(
    page_id: str,
    local_directory_path: Annotated[str, Query(
        description="Required path to the local destination directory.",
    )],
    recursive: Annotated[bool, Query(
        description="When true, export the requested page and all descendants.",
    )] = False,
    start_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 lower bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 upper bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
):
    """Export one page or its subtree to local storage."""
    return _archive(
        page_id,
        recursive,
        local_directory=local_directory_path,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )


def _export_space_archive(
    space_name: str,
    bucket: str | None = None,
    local_directory: str | None = None,
    start_timestamp: datetime | None = None,
    end_timestamp: datetime | None = None,
):
    """Export one space's homepage subtree and add the space identity."""
    space_key, resolved_name, root_page_id = _resolve_space_root(space_name)
    archive = _archive(
        root_page_id,
        True,
        bucket=bucket,
        local_directory=local_directory,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )
    response_data = archive.model_dump()
    if local_directory is not None:
        return SpaceLocalArchiveResponse(
            **response_data,
            space_key=space_key,
            space_name=resolved_name,
            root_page_id=root_page_id,
        )
    return SpaceArchiveResponse(
        **response_data,
        space_key=space_key,
        space_name=resolved_name,
        root_page_id=root_page_id,
    )


def _export_all_spaces(
    bucket: str | None = None,
    local_directory: str | None = None,
    start_timestamp: datetime | None = None,
    end_timestamp: datetime | None = None,
):
    """Export every accessible space sequentially and aggregate the results."""
    started_at = datetime.now(timezone.utc)
    response_local_directory_path = local_directory
    if local_directory is not None:
        local_directory = str(
            _resolve_local_directory(local_directory, require_writable=True)
        )

    try:
        spaces = get_spaces()
    except Exception as error:  # noqa: BLE001 - map upstream errors explicitly
        logger.warning("Could not list Confluence spaces for export: %s", error)
        raise HTTPException(
            status_code=502,
            detail=f"Could not list Confluence spaces: {error}",
        ) from error

    # Spaces without a homepage cannot be exported; they are not valid targets.
    spaces = [space for space in spaces if space_homepage_id(space)]

    results = []
    for space in spaces:
        space_key = str(space.get("key") or "")
        space_name = str(space.get("name") or space_key)
        root_page_id = space_homepage_id(space)

        try:
            archive = _archive(
                root_page_id,
                True,
                bucket=bucket,
                local_directory=local_directory,
                start_timestamp=start_timestamp,
                end_timestamp=end_timestamp,
            )
        except HTTPException as error:
            results.append(
                SpaceExportResult(
                    space_key=space_key,
                    space_name=space_name,
                    root_page_id=root_page_id,
                    archived=False,
                    detail=str(error.detail),
                )
            )
        except Exception as error:  # noqa: BLE001 - keep exporting other spaces
            logger.exception("Exporting Confluence space %s failed", space_key)
            results.append(
                SpaceExportResult(
                    space_key=space_key,
                    space_name=space_name,
                    root_page_id=root_page_id,
                    archived=False,
                    detail=str(error),
                )
            )
        else:
            if archive.pages_failed:
                detail = (
                    f"{archive.pages_archived} of {archive.pages_requested} "
                    f"pages archived; {archive.pages_failed} failed."
                )
            else:
                detail = "archived"
            results.append(
                SpaceExportResult(
                    space_key=space_key,
                    space_name=space_name,
                    root_page_id=root_page_id,
                    archived=archive.pages_failed == 0,
                    detail=detail,
                    pages_requested=archive.pages_requested,
                    pages_archived=archive.pages_archived,
                    pages_failed=archive.pages_failed,
                    total_versions_exported=archive.total_versions_exported,
                    total_attachments_exported=archive.total_attachments_exported,
                    total_comments_exported=archive.total_comments_exported,
                    duration_seconds=archive.duration_seconds,
                )
            )

    finished_at = datetime.now(timezone.utc)
    response_data = {
        "spaces_requested": len(results),
        "spaces_archived": sum(1 for result in results if result.archived),
        "spaces_failed": sum(1 for result in results if not result.archived),
        "total_pages_requested": sum(
            result.pages_requested for result in results
        ),
        "total_pages_archived": sum(
            result.pages_archived for result in results
        ),
        "total_pages_failed": sum(result.pages_failed for result in results),
        "total_versions_exported": sum(
            result.total_versions_exported for result in results
        ),
        "total_attachments_exported": sum(
            result.total_attachments_exported for result in results
        ),
        "total_comments_exported": sum(
            result.total_comments_exported for result in results
        ),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": round(
            (finished_at - started_at).total_seconds(),
            3,
        ),
        "results": results,
    }
    if local_directory is not None:
        return AllSpacesLocalArchiveResponse(
            **response_data,
            local_directory_path=response_local_directory_path,
        )
    return AllSpacesS3ArchiveResponse(**response_data, bucket=bucket)


@app.post(
    "/export/space/all/s3",
    response_model=AllSpacesS3ArchiveResponse,
    tags=["export", "space"],
    summary="Export every accessible space to S3",
    description=(
        "Lists every Confluence space visible to the configured token and "
        "exports each space's homepage subtree recursively to the required S3 "
        "bucket. Spaces are processed sequentially because they share the "
        "bucket's `export_state.json`. A failure in one space is recorded and "
        "does not stop the remaining spaces. The response aggregates page and "
        "resource totals and includes a per-space result summary."
    ),
)
def export_all_spaces_s3(
    bucket: Annotated[str, Query(
        description="Required destination S3 bucket for every space archive.",
    )],
    start_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 lower bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 upper bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
):
    return _export_all_spaces(
        bucket=bucket,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )


@app.post(
    "/export/space/all/local",
    response_model=AllSpacesLocalArchiveResponse,
    tags=["export", "space"],
    summary="Export every accessible space to a local directory",
    description=(
        "Lists every Confluence space visible to the configured token and "
        "exports each space's homepage subtree recursively to the required "
        "`local_directory_path`. The directory must already exist and be "
        "writable. Spaces are processed sequentially because they share the "
        "directory's `export_state.json`. A failure in one space is recorded "
        "and does not stop the remaining spaces."
    ),
)
def export_all_spaces_local(
    local_directory_path: Annotated[str, Query(
        description="Required path to the local destination directory.",
    )],
    start_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 lower bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 upper bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
):
    return _export_all_spaces(
        local_directory=local_directory_path,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )


@app.post(
    "/export/space/{space_name:path}/s3",
    response_model=SpaceArchiveResponse,
    tags=["export", "space"],
    summary="Export a space to S3",
    description=(
        "Resolves the requested space by display name or key, then exports its "
        "homepage subtree recursively to the required S3 bucket. This is "
        "equivalent to calling `/export/page/{page_id}/s3` with the space "
        "homepage and `recursive=true`. Optional inclusive ISO-8601 timestamp "
        "boundaries select versions for pages, attachments, and comments. The "
        "response contains the normal per-page export results plus the space "
        "key, space name, and homepage page ID."
    ),
)
def export_space_s3(
    space_name: str,
    bucket: Annotated[str, Query(
        description="Required destination S3 bucket for the archive.",
    )],
    start_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 lower bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 upper bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
):
    return _export_space_archive(
        space_name,
        bucket=bucket,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )


@app.post(
    "/export/space/{space_name:path}/local",
    response_model=SpaceLocalArchiveResponse,
    tags=["export", "space"],
    summary="Export a space to a local directory",
    description=(
        "Resolves the requested space by display name or key, then exports its "
        "homepage subtree recursively to the required `local_directory_path`. "
        "The directory must already exist and be writable. This is equivalent "
        "to calling `/export/page/{page_id}/local` with the space homepage and "
        "`recursive=true`. Optional inclusive ISO-8601 timestamp boundaries "
        "select versions for pages, attachments, and comments."
    ),
)
def export_space_local(
    space_name: str,
    local_directory_path: Annotated[str, Query(
        description="Required path to the local destination directory.",
    )],
    start_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 lower bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
    end_timestamp: Annotated[datetime | None, Query(
        description=(
            "Inclusive ISO-8601 upper bound for exported versions; "
            "timezone-free values are UTC."
        ),
    )] = None,
):
    return _export_space_archive(
        space_name,
        local_directory=local_directory_path,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
    )


def _archive(
    page_id: str,
    recursive: bool,
    bucket: str | None = None,
    local_directory: str | None = None,
    start_timestamp: datetime | None = None,
    end_timestamp: datetime | None = None,
):
    started_at = datetime.now(timezone.utc)
    response_local_directory_path = local_directory
    if bool(bucket) == bool(local_directory):
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one destination: bucket or local_directory.",
        )
    if local_directory is not None:
        _validate_archive_id(str(page_id), "page_id")
        try:
            local_directory = str(
                _resolve_local_directory(
                    local_directory,
                    require_writable=True,
                )
            )
        except (OSError, RuntimeError, ValueError) as error:
            raise HTTPException(
                status_code=400,
                detail=f"Could not access local export directory: {error}",
            ) from error
    _validate_timestamp_range(start_timestamp, end_timestamp)

    try:
        state = load_state(
            page_id,
            **_export_storage_options(bucket, local_directory),
        )
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load export state: {error}",
        ) from error

    requested_page_id = str(page_id)
    try:
        forest = _initialize_page_hierarchy(state)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Could not load archive hierarchy")
        raise HTTPException(
            status_code=502,
            detail=f"Could not load the archive page hierarchy: {error}",
        ) from error
    existing_hierarchy_ids = set(_hierarchy_nodes(forest)[0])
    hierarchy_relations = []

    if recursive:
        try:
            hierarchy_relations = get_all_pages_with_parents(page_id)
            page_ids = [str(relation["id"]) for relation in hierarchy_relations]
        except Exception as error:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to enumerate subtree for page {page_id}: {error}",
            ) from error
    else:
        page_ids = [page_id]
        if requested_page_id not in existing_hierarchy_ids:
            if not existing_hierarchy_ids:
                hierarchy_relations = [
                    {"id": requested_page_id, "parent_id": None}
                ]
            else:
                try:
                    page = get_page(page_id, {"expand": "ancestors"})
                    ancestors = page.get("ancestors") or []
                    parent_id = str(ancestors[-1]["id"]) if ancestors else None
                    hierarchy_relations = [
                        {"id": requested_page_id, "parent_id": parent_id}
                    ]
                    for child in get_child_pages(page_id):
                        child_id = str(child["id"])
                        if child_id in existing_hierarchy_ids:
                            hierarchy_relations.append(
                                {"id": child_id, "parent_id": requested_page_id}
                            )
                except Exception as error:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Could not determine page hierarchy for '{page_id}': {error}",
                    ) from error

    results = []
    archived = 0
    failed = 0

    for current_page_id in page_ids:
        errors = []
        version_count = 0
        attachment_count = 0
        comment_count = 0
        attachment_result = {}
        comment_result = {}
        try:
            if local_directory is not None:
                _validate_archive_id(str(current_page_id), "page_id")
            selected_versions = None
            selected_comments = None
            attachment_versions = None
            comment_versions = None
            page_attachments = None
            if start_timestamp or end_timestamp:
                page_versions = _filter_by_timestamp(
                    get_page_versions(current_page_id),
                    start_timestamp,
                    end_timestamp,
                    ("when",),
                )
                if not page_versions:
                    raise ValueError(
                        f"Page '{current_page_id}' has no versions in the requested time interval."
                    )
                selected_versions = {
                    int(version["number"]) for version in page_versions
                }
                attachment_versions = {}
                page_attachments = get_attachments(current_page_id)
                for attachment in page_attachments:
                    attachment_id = str(attachment["id"])
                    matching_versions = _filter_by_timestamp(
                        get_page_versions(attachment_id),
                        start_timestamp,
                        end_timestamp,
                        ("when",),
                    )
                    attachment_versions[attachment_id] = [
                        int(version["number"]) for version in matching_versions
                    ]
                comment_versions = {}
                selected_comments = []
                for comment in get_page_comments(current_page_id):
                    comment_id = str(comment["id"])
                    matching_versions = _filter_by_timestamp(
                        get_page_versions(comment_id),
                        start_timestamp,
                        end_timestamp,
                        ("when",),
                    )
                    if matching_versions:
                        selected_comments.append(comment)
                        comment_versions[comment_id] = [
                            int(version["number"]) for version in matching_versions
                        ]
            try:
                export_page(
                    current_page_id,
                    state,
                    **_export_storage_options(bucket, local_directory),
                    version_numbers=selected_versions,
                    include_metadata=not (start_timestamp or end_timestamp),
                )
            except Exception as error:
                errors.append(f"page export: {error}")
            try:
                attachment_result = export_page_attachments(
                    current_page_id,
                    state,
                    **_export_storage_options(bucket, local_directory),
                    version_numbers_by_attachment=attachment_versions,
                    include_metadata=not (start_timestamp or end_timestamp),
                    attachments=page_attachments,
                )
                errors.extend(
                    f"attachment {item['attachment_id']}: {item['error']}"
                    for item in attachment_result["failed"]
                )
            except Exception as error:
                errors.append(f"attachments export: {error}")
            try:
                comment_result = export_page_comments(
                    current_page_id,
                    state,
                    **_export_storage_options(bucket, local_directory),
                    comments=selected_comments,
                    version_numbers_by_comment=comment_versions,
                    include_metadata=not (start_timestamp or end_timestamp),
                )
                errors.extend(
                    f"comment {item['comment_id']}: {item['error']}"
                    for item in comment_result["failed"]
                )
            except Exception as error:
                errors.append(f"comments export: {error}")
            page_entry = state.get("pages", {}).get(str(current_page_id), {})
            archived_versions = {
                str(version) for version in page_entry.get("exported_versions", [])
            }
            if selected_versions is not None:
                version_count = len(
                    {str(version) for version in selected_versions}
                    & archived_versions
                )
            else:
                version_count = len(archived_versions)
            attachment_count = len(set(attachment_result.get("successful", [])))
            comment_count = len(set(comment_result.get("successful", [])))
            if errors:
                raise RuntimeError("; ".join(errors))
        except Exception as error:  # noqa: BLE001 - per-page, do not abort batch
            logger.exception("Archiving page %s failed", current_page_id)
            failed += 1
            results.append(
                PageResult(
                    page_id=current_page_id,
                    archived=False,
                    detail=str(error),
                    versions_exported=version_count,
                    attachments_exported=attachment_count,
                    comments_exported=comment_count,
                )
            )
        else:
            archived += 1
            results.append(
                PageResult(
                    page_id=current_page_id,
                    archived=True,
                    detail="archived",
                    versions_exported=version_count,
                    attachments_exported=attachment_count,
                    comments_exported=comment_count,
                )
            )

    previous_root_id = str(state.get("root_page_id") or "")
    try:
        if recursive or requested_page_id not in existing_hierarchy_ids:
            page_state_ids = {
                str(exported_page_id)
                for exported_page_id, entry in state.get("pages", {}).items()
                if entry.get("status") == "completed" or entry.get("exported_versions")
            }
            successful_page_ids = {
                result.page_id for result in results if result.archived
            }
            archived_page_ids = (
                existing_hierarchy_ids
                | page_state_ids
                | successful_page_ids
            )
            state["hierarchy"] = _merge_hierarchy(
                forest,
                requested_page_id,
                hierarchy_relations,
                archived_page_ids,
                skip_existing_request=not recursive,
            )

        nodes, parents, roots = _hierarchy_nodes(state["hierarchy"])
        root_id = previous_root_id
        if (
            requested_page_id not in existing_hierarchy_ids
            and requested_page_id in nodes
        ):
            root_id = requested_page_id
            while parents.get(root_id) is not None:
                root_id = parents[root_id]
        elif root_id in nodes:
            while parents.get(root_id) is not None:
                root_id = parents[root_id]
        elif roots:
            root_id = roots[0]
        elif not root_id:
            root_id = requested_page_id
        if root_id:
            state["root_page_id"] = root_id

        recompute_stats(state, total_pages=len(page_ids))
        save_state(
            state,
            **_export_storage_options(bucket, local_directory),
        )
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to persist export state: {error}",
        ) from error

    total_versions_exported = sum(
        result.versions_exported for result in results
    )
    total_attachments_exported = sum(
        result.attachments_exported for result in results
    )
    total_comments_exported = sum(
        result.comments_exported for result in results
    )
    finished_at = datetime.now(timezone.utc)
    duration_seconds = round(
        (finished_at - started_at).total_seconds(),
        3,
    )
    response_data = {
        "page_id": page_id,
        "recursive": recursive,
        "pages_requested": len(page_ids),
        "pages_archived": archived,
        "pages_failed": failed,
        "total_versions_exported": total_versions_exported,
        "total_attachments_exported": total_attachments_exported,
        "total_comments_exported": total_comments_exported,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
        "results": results,
    }
    if local_directory is not None:
        return LocalArchiveResponse(
            **response_data,
            local_directory_path=response_local_directory_path,
        )
    return ArchiveResponse(**response_data, bucket=bucket)
