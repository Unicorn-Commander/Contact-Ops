"""ERR-CNT-4: the cross-tenant CardDAV write refusal must not name the other tenant.

A PUT whose UID resolves to a person owned by a DIFFERENT tenant raises
CrossTenantWriteRefused, which the router turns into a 403 body. The message
used to interpolate the foreign person id and owner tenant id (a cross-tenant
existence leak). Those ids are now log-only; the message is fixed.
"""

from __future__ import annotations

import logging
import uuid

import pytest

import contact_ops.main  # noqa: F401  (configures structlog onto stdlib for caplog)
from contact_ops.carddav import addressbook as ab
from contact_ops.models import Person

_VCARD = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:leak-uid\r\nFN:Jane Doe\r\nEND:VCARD\r\n"


class _FakeSession:
    """Returns a person owned by a foreign tenant, then refuses further use."""

    def __init__(self, person: Person) -> None:
        self._person = person

    async def get(self, _model: object, _pk: object) -> Person:
        return self._person

    async def scalar(self, *_a: object, **_k: object) -> None:
        return None


@pytest.mark.asyncio
async def test_cross_tenant_refusal_message_has_no_foreign_ids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)

    foreign_person_id = uuid.uuid4()
    foreign_tenant_id = uuid.uuid4()
    principal_tenant_id = uuid.uuid4()

    session = _FakeSession(
        Person(id=foreign_person_id, canonical_owner_tenant_id=foreign_tenant_id)
    )

    with pytest.raises(ab.CrossTenantWriteRefused) as exc:
        await ab.apply_vcard_text_to_db(
            session,  # type: ignore[arg-type]
            vcard_text=_VCARD,
            principal_tenant_id=principal_tenant_id,
            principal_user_id="user-1",
            target_vcard_uid="leak-uid",
            existing_person_id=foreign_person_id,
        )

    message = str(exc.value)
    assert str(foreign_person_id) not in message
    assert str(foreign_tenant_id) not in message
    # The ids are still diagnosable, but only in the log.
    assert str(foreign_person_id) in caplog.text
    assert str(foreign_tenant_id) in caplog.text
