import json
from pathlib import Path
from datetime import datetime, timezone
from botocore.exceptions import ClientError

from clients import s3
from storage import upload_json

# Key under which export progress is stored in the selected destination.
STATE_KEY = "export_state.json"


def _resolve_bucket(bucket):
    """Return the explicitly selected destination bucket."""
    return bucket


def _now():
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def new_state(root_page_id):
    """Return a new empty state object."""
    return {
        "root_page_id": root_page_id,
        "created_at": _now(),
        "updated_at": _now(),
        "hierarchy": [],
        "pages": {},
        "attachments": {},
        "comments": {},
        "stats": {
            "total_pages": 0,
            "completed_pages": 0,
            "total_attachments": 0,
            "completed_attachments": 0,
            "total_comments": 0,
            "completed_comments": 0,
            "total_page_versions": 0,
            "total_attachment_versions": 0,
            "total_comment_versions": 0,
        },
    }


def load_state(root_page_id, bucket=None, local_directory=None):
    """Load export progress from S3 or a local directory.

    If no state file exists yet (first run), a new empty state is returned.
    Any other client error is propagated to the caller.

    Exactly one of ``bucket`` or ``local_directory`` must be supplied.
    """
    if local_directory is not None:
        if bucket:
            raise ValueError("Choose either an S3 bucket or a local output directory.")
        state_path = Path(local_directory) / STATE_KEY
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return new_state(root_page_id)
        if not isinstance(state, dict):
            raise ValueError("The local export state must contain a JSON object.")
        state.setdefault("pages", {})
        state.setdefault("attachments", {})
        state.setdefault("comments", {})
        state.setdefault("stats", {})
        state.setdefault("hierarchy", [])
        return state

    bucket = _resolve_bucket(bucket)
    if not bucket:
        raise ValueError("A destination S3 bucket is required; pass bucket.")
    try:
        response = s3.get_object(Bucket=bucket, Key=STATE_KEY)
        state = json.loads(response["Body"].read().decode("utf-8"))
        state.setdefault("pages", {})
        state.setdefault("attachments", {})
        state.setdefault("comments", {})
        state.setdefault("stats", {})
        return state
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code in ("NoSuchKey", "404"):
            return new_state(root_page_id)
        raise


def save_state(state, bucket=None, local_directory=None):
    """Persist export progress to S3 or a local directory.

    Exactly one of ``bucket`` or ``local_directory`` must be supplied.
    """
    if local_directory is not None:
        if bucket:
            raise ValueError("Choose either an S3 bucket or a local output directory.")
        state["updated_at"] = _now()
        upload_json(
            STATE_KEY,
            state,
            local_directory=local_directory,
        )
        return

    bucket = _resolve_bucket(bucket)
    if not bucket:
        raise ValueError("A destination S3 bucket is required; pass bucket.")
    state["updated_at"] = _now()
    upload_json(STATE_KEY, state, bucket=bucket)


def recompute_stats(state, total_pages=None):
    """Recompute the statistics fields from the current state."""
    if total_pages is not None:
        state["stats"]["total_pages"] = total_pages
    state["stats"]["completed_pages"] = sum(
        1 for page in state["pages"].values()
        if page.get("status") == "completed"
    )
    state["stats"]["total_page_versions"] = sum(
        len(page.get("exported_versions", []))
        for page in state["pages"].values()
    )
    state["stats"]["total_attachments"] = len(state["attachments"])
    state["stats"]["completed_attachments"] = sum(
        1 for attachment in state["attachments"].values()
        if attachment.get("status") == "completed"
    )
    state["stats"]["total_attachment_versions"] = sum(
        len(attachment.get("exported_versions", []))
        for attachment in state["attachments"].values()
    )
    state["stats"]["total_comments"] = len(state["comments"])
    state["stats"]["completed_comments"] = sum(
        1 for comment in state["comments"].values()
        if comment.get("status") == "completed"
    )
    state["stats"]["total_comment_versions"] = sum(
        len(comment.get("exported_versions", []))
        for comment in state["comments"].values()
    )
