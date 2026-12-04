from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.mcp.errors import ToolError
from contact_ops.mcp.registry import MCPContext, get_tool
from contact_ops.mcp.tools import register_all_tools
from contact_ops.mcp.tools.consumer_webhooks import (
    DisableWebhookInput,
    RegisterWebhookInput,
    _handle_disable_webhook,
    _handle_register_webhook,
)


def _ctx(tenant_id: uuid.UUID) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="test-admin",
        actor_chain={"sub": "test-admin"},
        human_authority=str(tenant_id),
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test-request",
        claims={"realm_access": {"roles": ["ADMIN"]}, "scope": "contactops:webhooks.admin"},
    )


def test_webhook_tools_registered() -> None:
    register_all_tools()
    assert get_tool("register_webhook") is not None
    assert get_tool("disable_webhook") is not None


@pytest.mark.asyncio
async def test_disable_webhook_turns_off_active_row(db_session: AsyncSession) -> None:
    tenant_id = uuid.UUID(
        str(
            (
                await db_session.execute(
                    text("SELECT id FROM tenants WHERE slug = 'magic-unicorn-llc'")
                )
            ).scalar_one()
        )
    )
    ctx = _ctx(tenant_id)
    ctx.db = db_session

    await _handle_register_webhook(
        ctx,
        RegisterWebhookInput(
            consumer_app="listing-ops",
            url="https://listing.example.test/contact-ops/webhook",
            event_kinds=["person.applied"],
            hmac_secret="webhook-test-value-webhook-test-value-webhook-test-value",
        ),
    )
    await db_session.commit()

    out = await _handle_disable_webhook(ctx, DisableWebhookInput(consumer_app="listing-ops"))
    await db_session.commit()
    assert out.disabled is True

    active = (
        await db_session.execute(
            text(
                "SELECT active FROM consumer_webhook_subscription "
                "WHERE tenant_id = :tenant_id AND consumer_app_id = 'listing-ops'"
            ),
            {"tenant_id": tenant_id},
        )
    ).scalar_one()
    assert active is False


@pytest.mark.asyncio
async def test_disable_webhook_unknown_app_raises(db_session: AsyncSession) -> None:
    tenant_id = uuid.UUID(
        str(
            (
                await db_session.execute(
                    text("SELECT id FROM tenants WHERE slug = 'magic-unicorn-llc'")
                )
            ).scalar_one()
        )
    )
    ctx = _ctx(tenant_id)
    ctx.db = db_session

    with pytest.raises(ToolError) as exc:
        await _handle_disable_webhook(ctx, DisableWebhookInput(consumer_app="brigade"))
    assert exc.value.code == "WEBHOOK_NOT_REGISTERED"
    assert exc.value.hint is not None
