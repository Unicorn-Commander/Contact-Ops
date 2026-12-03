"""Storage service unit tests (local-filesystem backend).

The Garage backend is exercised by integration tests against a real Garage,
not by this module. Here we lock down the local fallback that tests and dev
loops depend on.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

import contact_ops.services.storage as storage_module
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
async def test_local_backend_rejects_absolute_and_traversal_keys(tmp_root: Path) -> None:
    """F87a: an absolute key (e.g. "/etc/passwd") and a relative key that
    contains ".." components must be refused before any write."""
    backend = LocalFilesystemBackend(root=tmp_root)
    with pytest.raises(ValueError):
        await backend.put_bytes(
            bucket="b", key="/etc/passwd", body=b"x", content_type="x"
        )
    with pytest.raises(ValueError):
        await backend.put_bytes(
            bucket="b", key="a/../../escape", body=b"x", content_type="x"
        )
    # Nothing was written outside the root.
    assert not (tmp_root.parent / "escape").exists()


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


# --- Round 2 finding 1: the Garage listing an erasure relies on is COMPLETE or
# it raises. It never turns a failed or unreadable answer into "no objects". ---


def _listing(keys: list[str], *, next_token: str | None = None) -> str:
    contents = "".join(f"<Contents><Key>{k}</Key><Size>1</Size></Contents>" for k in keys)
    tail = (
        f"<IsTruncated>true</IsTruncated><NextContinuationToken>{next_token}"
        "</NextContinuationToken>"
        if next_token
        else "<IsTruncated>false</IsTruncated>"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Name>photos</Name><KeyCount>{len(keys)}</KeyCount>{contents}{tail}"
        "</ListBucketResult>"
    )


def _queue_store_answers(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[int, str]]
) -> list[httpx.URL]:
    """Make the backend's httpx.AsyncClient answer from a queue; return the URLs asked."""
    asked: list[httpx.URL] = []
    queue = list(answers)

    class _Client:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get(self, url: str) -> httpx.Response:
            asked.append(httpx.URL(url))
            status_code, body = queue.pop(0)
            return httpx.Response(status_code, text=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(storage_module.httpx, "AsyncClient", _Client)
    return asked


_PERSON = "11111111-1111-1111-1111-111111111111"


@pytest.mark.asyncio
async def test_garage_list_keys_asks_for_the_prefix_and_reads_one_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = [f"{_PERSON}/aaaa.jpg", f"{_PERSON}/bbbb.png"]
    asked = _queue_store_answers(monkeypatch, [(200, _listing(keys))])

    found = await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/")

    assert found == keys
    assert len(asked) == 1
    assert asked[0].path == "/photos/"
    assert asked[0].params["list-type"] == "2"
    assert asked[0].params["prefix"] == f"{_PERSON}/"
    assert "continuation-token" not in asked[0].params
    assert asked[0].params["X-Amz-Signature"]


@pytest.mark.asyncio
async def test_garage_list_keys_follows_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A truncated first page must not end the listing: the objects on the
    later pages would survive the erasure while the receipt read clean."""
    page1 = [f"{_PERSON}/{n:04d}.jpg" for n in range(3)]
    page2 = [f"{_PERSON}/{n:04d}.jpg" for n in range(3, 5)]
    page3 = [f"{_PERSON}/last.jpg"]
    asked = _queue_store_answers(
        monkeypatch,
        [
            (200, _listing(page1, next_token="tok/1+a=")),
            (200, _listing(page2, next_token="tok2")),
            (200, _listing(page3)),
        ],
    )

    found = await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/")

    assert found == page1 + page2 + page3
    assert [u.params.get("continuation-token") for u in asked] == [None, "tok/1+a=", "tok2"]
    # Every page is its own signed request for the same prefix.
    assert all(u.params["prefix"] == f"{_PERSON}/" for u in asked)
    assert len({u.params["X-Amz-Signature"] for u in asked}) == 3


@pytest.mark.asyncio
async def test_garage_list_keys_unescapes_xml_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    _queue_store_answers(monkeypatch, [(200, _listing([f"{_PERSON}/a&amp;b.jpg"]))])
    found = await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/")
    assert found == [f"{_PERSON}/a&b.jpg"]


@pytest.mark.asyncio
async def test_garage_list_keys_missing_bucket_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "<Error><Code>NoSuchBucket</Code><Message>Bucket not found</Message></Error>"
    _queue_store_answers(monkeypatch, [(404, body)])
    assert await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/") == []


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (403, "<Error><Code>SignatureDoesNotMatch</Code></Error>"),
        (403, "<Error><Code>AccessDenied</Code></Error>"),
        (404, "<html>not found</html>"),  # a proxy 404, not the store's NoSuchBucket
        (500, "<Error><Code>InternalError</Code></Error>"),
        (503, ""),
    ],
)
@pytest.mark.asyncio
async def test_garage_list_keys_raises_on_a_refused_listing(
    monkeypatch: pytest.MonkeyPatch, status_code: int, body: str
) -> None:
    _queue_store_answers(monkeypatch, [(status_code, body)])
    with pytest.raises(httpx.HTTPStatusError):
        await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/")


@pytest.mark.parametrize(
    "answers",
    [
        # 200 that is not a listing at all (a login page, an empty body).
        [(200, "<html>sign in</html>")],
        [(200, "")],
        # Truncated, but no token to continue with.
        [(200, _listing([f"{_PERSON}/a.jpg"]).replace("false", "true"))],
        # A later page fails: the keys of page one alone are not the answer.
        [(200, _listing([f"{_PERSON}/a.jpg"], next_token="t")), (200, "<html>oops</html>")],
    ],
)
@pytest.mark.asyncio
async def test_garage_list_keys_raises_on_an_unreadable_or_partial_listing(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[int, str]]
) -> None:
    _queue_store_answers(monkeypatch, answers)
    with pytest.raises(ValueError):
        await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/")


@pytest.mark.asyncio
async def test_garage_list_keys_stops_at_the_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_module, "_LIST_MAX_PAGES", 3)
    page = _listing([f"{_PERSON}/a.jpg"], next_token="again")
    asked = _queue_store_answers(monkeypatch, [(200, page)] * 5)
    with pytest.raises(ValueError):
        await _garage_backend().list_keys(bucket="photos", prefix=f"{_PERSON}/")
    assert len(asked) == 3
