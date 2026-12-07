"""
Where uploaded privacy-request documents are kept.

- database (default): bytes in uploaded_documents.content, covered by database backups.
- s3: any S3-compatible object store (AWS S3, MinIO, Ceph, Cloudflare R2, ...). The bucket must be
  private; objects are written with server-side encryption (PC_S3_SSE) and keys that contain no
  personal data (random ids). Downloads always go through the app, which keeps every access check
  and audit entry; no public or pre-signed URLs are issued.

boto3 is optional (pip install 'property-check[objectstorage]'). Credentials come from the platform
(instance role, workload identity) or PC_S3_ACCESS_KEY_ID / PC_S3_SECRET_ACCESS_KEY via secretstore.
Object-storage backups (versioning, replication, lifecycle) are configured on the bucket.
"""
import logging
import secrets

from . import secretstore
from .config import get_settings

log = logging.getLogger("property_check.docstore")
_client = None


def _s3():
    global _client
    if _client is None:
        try:
            import boto3
            from botocore.config import Config
        except ImportError as e:
            raise RuntimeError("PC_DOCUMENT_STORAGE=s3 needs boto3: pip install 'property-check[objectstorage]'") from e
        s = get_settings()
        kwargs = {"region_name": s.s3_region, "config": Config(retries={"max_attempts": 3, "mode": "standard"},
                                                              connect_timeout=5, read_timeout=30)}
        if s.s3_endpoint_url:
            kwargs["endpoint_url"] = s.s3_endpoint_url
        key_id, secret = secretstore.get("PC_S3_ACCESS_KEY_ID"), secretstore.get("PC_S3_SECRET_ACCESS_KEY")
        if key_id and secret:
            kwargs.update(aws_access_key_id=key_id, aws_secret_access_key=secret)
        _client = boto3.client("s3", **kwargs)
    return _client


def set_client(client) -> None:
    """For tests: use a fake S3 client."""
    global _client
    _client = client


def backend() -> str:
    return get_settings().document_storage


def put(data: bytes, content_type: str) -> dict:
    """Returns the column values for UploadedDocument: {"content": ...} or {"storage_key": ...}."""
    if backend() == "database":
        return {"content": data, "storage_key": None}
    s = get_settings()
    key = f"{s.s3_prefix}{secrets.token_hex(16)}"
    extra = {"ServerSideEncryption": s.s3_sse} if s.s3_sse else {}
    _s3().put_object(Bucket=s.s3_bucket, Key=key, Body=data, ContentType=content_type, **extra)
    return {"content": None, "storage_key": key}


def get(doc) -> bytes:
    if doc.storage_key is None:
        return doc.content
    obj = _s3().get_object(Bucket=get_settings().s3_bucket, Key=doc.storage_key)
    return obj["Body"].read()


def delete_keys(keys: list[str]) -> None:
    """Called after the database rows are deleted (retention, erasure). Failures are logged, not raised:
    an orphaned private object is safer than a document row pointing nowhere."""
    keys = [k for k in keys if k]
    if not keys:
        return
    bucket = get_settings().s3_bucket
    for i in range(0, len(keys), 1000):
        try:
            _s3().delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]],
                                                        "Quiet": True})
        except Exception as e:
            log.error("could not delete %d stored document(s) (%s); remove them from the bucket by key",
                      len(keys[i:i + 1000]), type(e).__name__)


def healthy() -> bool:
    try:
        _s3().head_bucket(Bucket=get_settings().s3_bucket)
        return True
    except Exception:
        return False
