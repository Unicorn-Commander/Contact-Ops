"""Tests for the Garage bucket naming + retention policy module."""

from __future__ import annotations

import types

import httpx
import pytest

from contact_ops.services.garage_lifecycle import (
    BUCKET_KINDS,
    GarageError,
    all_bucket_names,
    bucket_name,
    provision_tenant_buckets,
    retention_for_bucket,
)


def test_bucket_kinds_covers_design_doc_set() -> None:
    expected = {
        "photos",
        "voice-samples",
        "business-cards",
        "vcard-archive",
        "evidence-snapshots",
    }
    assert set(BUCKET_KINDS) == expected


def test_bucket_name_lowercases_and_normalizes_slug() -> None:
    assert bucket_name(kind="photos", tenant_slug="MagicUnicorn") == "contact-ops-photos-magicunicorn"
    # Underscores converted to hyphens
    assert (
        bucket_name(kind="voice-samples", tenant_slug="aaron_personal")
        == "contact-ops-voice-samples-aaron-personal"
    )
    # Empty slug falls back to default
    assert bucket_name(kind="photos", tenant_slug="").endswith("-default")


def test_bucket_name_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError):
        bucket_name(kind="unknown-kind", tenant_slug="x")


def test_all_bucket_names_lists_full_set_for_tenant() -> None:
    names = all_bucket_names(tenant_slug="aaron")
    assert len(names) == len(BUCKET_KINDS)
    assert all(n.startswith("contact-ops-") for n in names)
    assert all(n.endswith("-aaron") for n in names)


def test_retention_for_vcard_archive_is_one_week() -> None:
    policy = retention_for_bucket(kind="vcard-archive", hipaa_mode=False)
    assert policy.expire_after_days == 7
    policy_hipaa = retention_for_bucket(kind="vcard-archive", hipaa_mode=True)
    assert policy_hipaa.expire_after_days == 7


def test_retention_for_evidence_is_90_days_non_hipaa_indefinite_hipaa() -> None:
    non_hipaa = retention_for_bucket(kind="evidence-snapshots", hipaa_mode=False)
    assert non_hipaa.expire_after_days == 90
    hipaa = retention_for_bucket(kind="evidence-snapshots", hipaa_mode=True)
    assert hipaa.expire_after_days is None


def test_retention_for_photos_is_indefinite_in_both_modes() -> None:
    for hipaa in (False, True):
        policy = retention_for_bucket(kind="photos", hipaa_mode=hipaa)
        assert policy.expire_after_days is None


def test_retention_for_business_cards_follows_evidence_rule() -> None:
    non_hipaa = retention_for_bucket(kind="business-cards", hipaa_mode=False)
    assert non_hipaa.expire_after_days == 90
    hipaa = retention_for_bucket(kind="business-cards", hipaa_mode=True)
    assert hipaa.expire_after_days is None


def _garage_settings() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        GARAGE_ADMIN_ENDPOINT="http://garage.example.com:3903",
        GARAGE_ADMIN_TOKEN="fixture-token",  # noqa: S106 (invented fixture value)
    )


def _fake_garage(monkeypatch, *, resolves: bool) -> list[str]:  # type: ignore[no-untyped-def]
    """Garage that accepts every create; lookups resolve only when told to."""
    created: list[str] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/bucket":
            created.append(request.content.decode())
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path == "/v1/bucket":
            alias = request.url.params["globalAlias"]
            if resolves:
                return httpx.Response(200, json={"id": f"id-{alias}"})
            return httpx.Response(404)
        return httpx.Response(200, json={})

    def client(**kwargs):  # type: ignore[no-untyped-def]
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return created


async def test_unresolved_bucket_after_create_is_a_failure(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Garage accepted the create but the bucket still cannot be found: not done."""
    created = _fake_garage(monkeypatch, resolves=False)
    with pytest.raises(GarageError, match="unresolved after create"):
        await provision_tenant_buckets(
            tenant_slug="northwind-fixture", hipaa_mode=False, settings=_garage_settings()
        )
    assert len(created) == 1, "the first unresolved bucket stops the run"


async def test_confirmed_buckets_are_all_returned(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _fake_garage(monkeypatch, resolves=True)
    names = await provision_tenant_buckets(
        tenant_slug="northwind-fixture", hipaa_mode=False, settings=_garage_settings()
    )
    assert names == all_bucket_names(tenant_slug="northwind-fixture")
