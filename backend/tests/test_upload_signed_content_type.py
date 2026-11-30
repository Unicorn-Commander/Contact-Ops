"""F87(b) round 2 (finding 7): the upload tools tell the caller which headers
the presigned PUT must carry.

``presigned_put_url`` signs Content-Type into the URL. An uploader that sends no
Content-Type, or another one, is refused by the store (measured on Garage
v1.0.1: 400 without the header, 403 with another value), so the two tools that hand out that URL (``upload_photo``, ``upload_voice_sample``)
return ``upload_headers`` and say so in their descriptions. The signature is
checked here with an independent SigV4 computation, the way the store does it:
from the request the uploader actually sends.
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qsl, quote, urlsplit

import pytest

from contact_ops.mcp.registry import MCPContext, get_tool
from contact_ops.mcp.tools import photos, register_all_tools, voice
from contact_ops.services.storage import GarageS3Backend, StorageService

_SECRET = "not-a-real-secret"  # noqa: S105
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _store_accepts(url: str, method: str, sent_headers: dict[str, str]) -> bool:
    """What an S3 store does with a presigned request: rebuild the canonical
    request from the request as SENT and compare signatures."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    signature = query.pop("X-Amz-Signature")
    sent = {k.lower(): v.strip() for k, v in sent_headers.items()}
    sent["host"] = parts.netloc
    signed_names = query["X-Amz-SignedHeaders"].split(";")
    if any(name not in sent for name in signed_names):
        return False  # a signed header is missing from the request
    canonical_headers = "".join(f"{n}:{sent[n]}\n" for n in signed_names)
    canonical_query = "&".join(
        f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(query.items())
    )
    canonical_request = "\n".join(
        [
            method,
            parts.path,
            canonical_query,
            canonical_headers,
            ";".join(signed_names),
            "UNSIGNED-PAYLOAD",
        ]
    )
    _access_key, datestamp, region, service, _terminator = query["X-Amz-Credential"].split("/")
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            query["X-Amz-Date"],
            f"{datestamp}/{region}/{service}/aws4_request",
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    key = ("AWS4" + _SECRET).encode()
    for part in (datestamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    expected = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None


def _ctx(scopes: str) -> MCPContext:
    return MCPContext(
        tenant_id=_TENANT,
        user_id="staff-user",
        actor_chain={"sub": "staff-user"},
        human_authority="staff-user",
        db=cast(Any, _Db()),
        audit_db=cast(Any, None),
        request_id="test-request",
        claims={"realm_access": {"roles": ["STAFF"]}, "scope": scopes},
    )


def _wire(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    storage = StorageService(
        backend=GarageS3Backend(
            endpoint="https://garage.example.com",
            access_key="AKIAEXAMPLE",
            secret_key=_SECRET,
        )
    )

    async def _person(_ctx: MCPContext, _person_id: uuid.UUID, **_kw: Any) -> Any:
        return SimpleNamespace(canonical_owner_tenant_id=_TENANT)

    async def _slug(_ctx: MCPContext) -> str:
        return "acme"

    monkeypatch.setattr(module, "load_person", _person)
    monkeypatch.setattr(module, "_tenant_slug", _slug)
    monkeypatch.setattr(module, "get_storage_service", lambda: storage)


@pytest.mark.parametrize("content_type", ["image/jpeg", "image/png", "image/webp"])
@pytest.mark.asyncio
async def test_upload_photo_returns_the_headers_its_url_was_signed_with(
    monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    _wire(monkeypatch, photos)
    req = photos.UploadPhotoInput(
        person_id=uuid.uuid4(), content_type=content_type, byte_size=1024
    )

    out = await photos.upload_photo(_ctx("media:write"), req)

    assert out.upload_headers == {"Content-Type": content_type}
    # Sending exactly what the tool returned is accepted by the store...
    assert _store_accepts(out.upload_url, "PUT", out.upload_headers)
    # ...and these are refused: no Content-Type, or a different one.
    assert not _store_accepts(out.upload_url, "PUT", {})
    assert not _store_accepts(out.upload_url, "PUT", {"Content-Type": "text/html"})
    assert not _store_accepts(out.upload_url, "PUT", {"Content-Type": "application/octet-stream"})
    # The header is part of the tool's serialized answer, not only the object.
    assert out.model_dump(mode="json")["upload_headers"] == {"Content-Type": content_type}


@pytest.mark.parametrize(
    ("requested", "signed"),
    [
        ("audio/mpeg", "audio/mpeg"),
        ("audio/flac", "audio/flac"),
        # No content_type given: the tool signs audio/wav and must SAY so, or a
        # caller that sends its own guess (or nothing) is refused.
        (None, "audio/wav"),
    ],
)
@pytest.mark.asyncio
async def test_upload_voice_sample_returns_the_headers_its_url_was_signed_with(
    monkeypatch: pytest.MonkeyPatch, requested: str | None, signed: str
) -> None:
    _wire(monkeypatch, voice)
    req = voice.UploadVoiceSampleInput(
        person_id=uuid.uuid4(), content_type=requested, byte_size=2048, duration_seconds=3.0
    )

    out = await voice.upload_voice_sample(_ctx("media:write voice:write"), req)

    assert out.upload_headers == {"Content-Type": signed}
    assert _store_accepts(out.upload_url, "PUT", out.upload_headers)
    assert not _store_accepts(out.upload_url, "PUT", {})
    assert not _store_accepts(out.upload_url, "PUT", {"Content-Type": "audio/x-other"})


@pytest.mark.parametrize("tool_name", ["upload_photo", "upload_voice_sample"])
def test_upload_tool_contract_states_the_required_header(tool_name: str) -> None:
    """An agent reads the description and the output schema, nothing else."""
    register_all_tools()
    tool = get_tool(tool_name)
    assert tool is not None
    assert "upload_headers" in tool.description
    assert "Content-Type" in tool.description
    assert "SignatureDoesNotMatch" in tool.description
    schema = tool.output_model.model_json_schema()
    assert "upload_headers" in schema["required"]
    assert "Content-Type" in schema["properties"]["upload_headers"]["description"]
