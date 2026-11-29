"""Storage service unit tests (local-filesystem backend).

The Garage backend is exercised by integration tests against a real Garage,
not by this module. Here we lock down the local fallback that tests and dev
loops depend on.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from contact_ops.services.storage import (
    GarageS3Backend,
    LocalFilesystemBackend,
    StorageService,
)


@pytest.fixture
def tmp_root(tmp_path: Path) -> Path:
    return tmp_path / "storage-root"


@pytest.mark.asyncio
async def test_local_backend_put_and_get(tmp_root: Path) -> None:
    backend = LocalFilesystemBackend(root=tmp_root)
    await backend.put_bytes(
        bucket="bucket-a",
        key="folder/file.bin",
        body=b"hello",
        content_type="application/octet-stream",
    )
    head = await backend.head(bucket="bucket-a", key="folder/file.bin")
    assert head is not None
    assert head["size"] == 5
    assert len(head["etag"]) == 64  # sha256 hex


@pytest.mark.asyncio
async def test_local_backend_head_missing(tmp_root: Path) -> None:
    backend = LocalFilesystemBackend(root=tmp_root)
    assert await backend.head(bucket="nope", key="missing") is None


@pytest.mark.asyncio
async def test_local_backend_rejects_path_escape(tmp_root: Path) -> None:
    backend = LocalFilesystemBackend(root=tmp_root)
    with pytest.raises(ValueError):
        await backend.put_bytes(
            bucket="b", key="../escape", body=b"x", content_type="x"
        )


@pytest.mark.asyncio
async def test_local_backend_presigned_urls_are_file_urls(tmp_root: Path) -> None:
    backend = LocalFilesystemBackend(root=tmp_root)
    put_url = await backend.presigned_put_url(
        bucket="b", key="k", content_type="image/jpeg", expires_seconds=60
    )
    assert put_url.startswith("file://")
    get_url = await backend.presigned_get_url(
        bucket="b", key="k", expires_seconds=60
    )
    assert get_url.startswith("file://")


@pytest.mark.asyncio
async def test_storage_service_bucket_naming(tmp_root: Path) -> None:
    svc = StorageService(backend=LocalFilesystemBackend(root=tmp_root))
    assert svc.photo_bucket("aaron-personal") == "contact-ops-photos-aaron-personal"
    assert svc.voice_bucket("magic-unicorn") == "contact-ops-voice-samples-magic-unicorn"


@pytest.mark.asyncio
async def test_storage_service_delete(tmp_root: Path) -> None:
    backend = LocalFilesystemBackend(root=tmp_root)
    svc = StorageService(backend=backend)
    await svc.put_bytes(
        bucket="b", key="k", body=b"hi", content_type="text/plain"
    )
    assert await svc.head(bucket="b", key="k") is not None
    await svc.delete(bucket="b", key="k")
    assert await svc.head(bucket="b", key="k") is None


def _garage_backend() -> GarageS3Backend:
    return GarageS3Backend(
        endpoint="https://garage.example.com",
        access_key="AKIAEXAMPLE",
        secret_key="not-a-real-secret",  # noqa: S106
    )


@pytest.mark.asyncio
async def test_garage_presigned_put_binds_content_type() -> None:
    """F87(b): the presigned PUT must sign Content-Type into the request.

    Without it a STAFF caller could store text/html under an image asset key on
    the Garage origin. The signed-headers list must name content-type, and a
    different content_type must yield a different signature.
    """
    backend = _garage_backend()
    url = await backend.presigned_put_url(
        bucket="photos", key="p/a.jpg", content_type="image/jpeg", expires_seconds=900
    )
    q = parse_qs(urlparse(url).query)
    signed = q["X-Amz-SignedHeaders"][0].split(";")
    assert "content-type" in signed
    assert "host" in signed

    other = await backend.presigned_put_url(
        bucket="photos", key="p/a.jpg", content_type="text/html", expires_seconds=900
    )
    q2 = parse_qs(urlparse(other).query)
    assert "content-type" in q2["X-Amz-SignedHeaders"][0].split(";")
    assert q2["X-Amz-Signature"][0] != q["X-Amz-Signature"][0]


@pytest.mark.asyncio
async def test_garage_presigned_get_does_not_bind_content_type() -> None:
    backend = _garage_backend()
    url = await backend.presigned_get_url(
        bucket="photos", key="p/a.jpg", expires_seconds=900
    )
    q = parse_qs(urlparse(url).query)
    assert "content-type" not in q["X-Amz-SignedHeaders"][0].split(";")


@pytest.mark.asyncio
async def test_local_backend_list_keys_under_prefix(tmp_root: Path) -> None:
    """F90: erasure lists every object under a person's prefix."""
    backend = LocalFilesystemBackend(root=tmp_root)
    person = "11111111-1111-1111-1111-111111111111"
    other = "22222222-2222-2222-2222-222222222222"
    for key in (
        f"{person}/aaaa.jpg",
        f"{person}/bbbb.png",
        f"{other}/cccc.jpg",
    ):
        await backend.put_bytes(bucket="photos", key=key, body=b"x", content_type="image/jpeg")
    found = await backend.list_keys(bucket="photos", prefix=f"{person}/")
    assert found == [f"{person}/aaaa.jpg", f"{person}/bbbb.png"]
    assert await backend.list_keys(bucket="photos", prefix="nope/") == []
