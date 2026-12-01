import hashlib
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urljoin

from clients import confluence, s3
from confluence_s3_config import CONFLUENCE_BASE_URL


def _resolve_bucket(bucket):
    return bucket


def _local_object_path(key, local_directory):
    if not local_directory:
        raise ValueError("A local output directory is required.")

    root = Path(local_directory).expanduser().resolve()
    parts = key.split("/")
    if (
        not key
        or "\\" in key
        or any(part in {"", ".", ".."} for part in parts)
        or any(
            any(character in part for character in '<>:"|?*')
            or any(ord(character) < 32 for character in part)
            for part in parts
        )
        or Path(key).is_absolute()
    ):
        raise ValueError(f"Invalid archive object key: {key}")

    path = root.joinpath(*parts).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Archive object path escapes the output directory: {key}")
    return path


def object_exists(key, bucket=None, local_directory=None):
    """Check for an existing object without downloading it."""
    if local_directory is not None:
        if bucket:
            raise ValueError("Choose either an S3 bucket or a local output directory.")
        return _local_object_path(key, local_directory).is_file()

    bucket = _resolve_bucket(bucket)
    if not bucket:
        raise ValueError("A destination S3 bucket is required; pass bucket.")
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except Exception as error:
        response = getattr(error, "response", {})
        if not isinstance(response, dict):
            response = {}
        error_code = response.get("Error", {}).get("Code")
        status_code = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status_code == 404 or error_code in ("404", "NoSuchKey", "NotFound"):
            return False
        raise
    return True


def _verify_object(key, expected_digest, bucket=None, local_directory=None):
    """Read an uploaded or written object in chunks and verify its SHA-256 digest."""
    if local_directory is not None and bucket:
        raise ValueError("Choose either an S3 bucket or a local output directory.")
    if local_directory is not None:
        path = _local_object_path(key, local_directory)
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.digest() != expected_digest:
            raise RuntimeError(f"SHA-256 mismatch after local write: {key}")
        return

    bucket = _resolve_bucket(bucket)
    if not bucket:
        raise ValueError("A destination S3 bucket is required; pass bucket.")
    response = s3.get_object(Bucket=bucket, Key=key)
    digest = hashlib.sha256()
    body = response["Body"]
    try:
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            if chunk:
                digest.update(chunk)
    finally:
        body.close()

    if digest.digest() != expected_digest:
        raise RuntimeError(f"SHA-256 mismatch after upload: {key}")


def _upload_bytes(key, payload, content_type, bucket=None, local_directory=None):
    expected_digest = hashlib.sha256(payload).digest()
    if local_directory is not None:
        if bucket:
            raise ValueError("Choose either an S3 bucket or a local output directory.")
        path = _local_object_path(key, local_directory)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent,
                prefix=f".{path.name}.",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()
        _verify_object(
            key,
            expected_digest,
            local_directory=local_directory,
        )
        return

    bucket = _resolve_bucket(bucket)
    if not bucket:
        raise ValueError("A destination S3 bucket is required; pass bucket.")
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=payload,
        ContentType=content_type,
    )
    _verify_object(key, expected_digest, bucket=bucket)


def upload_json(key, data, bucket=None, local_directory=None):
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    _upload_bytes(
        key,
        payload,
        content_type="application/json",
        bucket=bucket,
        local_directory=local_directory,
    )


def upload_text(key, text, bucket=None, local_directory=None,
                content_type="text/markdown; charset=utf-8"):
    """Write a UTF-8 text object and verify its integrity after storage."""
    payload = text.encode("utf-8")
    _upload_bytes(
        key,
        payload,
        content_type=content_type,
        bucket=bucket,
        local_directory=local_directory,
    )


def upload_attachment(
    download_link,
    s3_key,
    content_type="application/octet-stream",
    bucket=None,
    local_directory=None,
):
    local_path = (
        _local_object_path(s3_key, local_directory)
        if local_directory is not None
        else None
    )
    if local_path is not None and bucket:
        raise ValueError("Choose either an S3 bucket or a local output directory.")
    if local_path is not None:
        local_path.parent.mkdir(parents=True, exist_ok=True)

    bucket = _resolve_bucket(bucket)
    if local_path is None and not bucket:
        raise ValueError("A destination S3 bucket is required; pass bucket.")
    download_url = urljoin(CONFLUENCE_BASE_URL + "/", download_link)

    with confluence.get(download_url, stream=True, timeout=120) as response:
        response.raise_for_status()

        with tempfile.SpooledTemporaryFile(
            max_size=10 * 1024 * 1024,
            mode="w+b",
        ) as temp_file:
            digest = hashlib.sha256()
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    temp_file.write(chunk)
                    digest.update(chunk)

            temp_file.seek(0)
            if local_path is not None:
                temporary_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=local_path.parent,
                        prefix=f".{local_path.name}.",
                        delete=False,
                    ) as local_file:
                        temporary_path = Path(local_file.name)
                        while chunk := temp_file.read(1024 * 1024):
                            local_file.write(chunk)
                        local_file.flush()
                        os.fsync(local_file.fileno())
                    os.replace(temporary_path, local_path)
                finally:
                    if temporary_path is not None and temporary_path.exists():
                        temporary_path.unlink()
                _verify_object(
                    s3_key,
                    digest.digest(),
                    local_directory=local_directory,
                )
            else:
                s3.upload_fileobj(
                    temp_file,
                    bucket,
                    s3_key,
                    ExtraArgs={"ContentType": content_type},
                )
                _verify_object(s3_key, digest.digest(), bucket=bucket)
