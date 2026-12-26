"""S3 image and object-version storage helpers, independent of menu extraction."""
from io import BytesIO
from urllib.parse import urlsplit

from shared.aws import session
from shared.settings import DEFAULTS, BUCKET


def upload_image(data: bytes, session_id: str, upload_id: str) -> str:
    client = session(DEFAULTS["region"], DEFAULTS.get("profile")).client("s3")
    key = f"private/receipts/{session_id}/{upload_id}.png"
    client.upload_fileobj(BytesIO(data), BUCKET, key, ExtraArgs={"ContentType": "image/png", "ServerSideEncryption": "AES256"})
    return f"s3://{BUCKET}/{key}"


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Validate and split `s3://bucket/key` into `(bucket, key)`."""
    if not isinstance(uri, str):
        raise ValueError("S3 URI must be a string.")
    parsed = urlsplit(uri.strip())
    if parsed.scheme != "s3" or not parsed.netloc:
        raise ValueError(f"Expected s3://bucket/key URI, got {uri!r}.")
    key = parsed.path.lstrip("/")
    if not key:
        raise ValueError("Refusing empty S3 object key or bucket-root target.")
    return parsed.netloc, key


def _collect_versioned_targets(s3_client, bucket: str, key_or_prefix: str, *, is_prefix: bool) -> list[dict]:
    """Collect all object versions and delete markers matching an exact key or folder prefix."""
    clean = key_or_prefix.strip("/") if is_prefix else key_or_prefix.lstrip("/")
    if not clean:
        raise ValueError("Refusing empty S3 target key/prefix.")

    prefix_boundary = f"{clean}/"
    targets = []
    seen = set()

    def _matches(candidate_key: str) -> bool:
        if not is_prefix:
            return candidate_key == clean
        return candidate_key == clean or candidate_key.startswith(prefix_boundary)

    def _record(item: dict):
        k = item.get("Key")
        if not k or not _matches(k):
            return
        vid = item.get("VersionId")
        marker = (k, vid)
        if marker in seen:
            return
        seen.add(marker)
        entry = {"Key": k}
        if vid is not None:
            entry["VersionId"] = vid
        targets.append(entry)

    paginator = s3_client.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket, Prefix=clean):
        for version in page.get("Versions", []):
            _record(version)
        for delete_marker in page.get("DeleteMarkers", []):
            _record(delete_marker)

    if not targets:
        # Fallback when mocked or unversioned responses omit version metadata.
        v2_paginator = s3_client.get_paginator("list_objects_v2")
        for page in v2_paginator.paginate(Bucket=bucket, Prefix=clean):
            for obj in page.get("Contents", []):
                _record(obj)

    return targets


def delete_s3_uri_all_versions(uri: str, *, s3_client=None, is_prefix: bool = False) -> int:
    """Permanently delete an S3 object (or prefix) across all versions and delete markers."""
    bucket, key = parse_s3_uri(uri)
    client = s3_client or session(DEFAULTS["region"], DEFAULTS.get("profile")).client("s3")
    targets = _collect_versioned_targets(client, bucket, key, is_prefix=is_prefix)
    if not targets:
        return 0

    deleted_count = 0
    for start in range(0, len(targets), 1000):
        chunk = targets[start:start + 1000]
        response = client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": chunk, "Quiet": True},
        )
        errors = response.get("Errors") or []
        if errors:
            first_code = errors[0].get("Code", "DeleteError")
            raise RuntimeError(f"S3 versioned delete failed ({first_code}); {len(errors)} object error(s).")
        deleted_count += len(chunk)
    return deleted_count
