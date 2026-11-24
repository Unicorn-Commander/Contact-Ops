"""People MCP tools."""
# ruff: noqa: E501,I001

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
import re
from typing import Any, Literal, cast

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import Select, func, or_, select

from contact_ops.mcp.audit_helper import emit_action_event
from contact_ops.mcp.errors import (
    AMBIGUOUS_MATCH,
    CONFIRMATION_PHRASE_MISMATCH,
    DEPENDENCY_VIOLATION,
    INSUFFICIENT_SCOPE,
    NO_FILTER_PROVIDED,
    STALE_ETAG,
    ToolError,
    VALIDATION_FAILED,
)
from contact_ops.mcp.idempotency import check_or_register, store_result
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.rbac import require_role, require_scopes
from contact_ops.mcp.tools.common import (
    PersonSummary,
    ToolOutput,
    load_person,
    now_utc,
    person_summary,
    primary_email_for,
    read_category_filter,
    register,
    stable_hash,
)
from contact_ops.models import (
    ActionEvent,
    Email,
    Identifier,
    IMHandle,
    MergeCandidate,
    Organization,
    Person,
    PersonOrgRole,
    PersonTenantMembership,
    Phone,
    Url,
)
from contact_ops.models.enums import (
    ContactCategory,
    EmailType,
    MergeStatus,
    OrgKind,
    PersonKind,
    PhoneType,
    PreferredContact,
    RetentionClass,
    RoleType,
    TemperatureState,
)
from contact_ops.services.contact_category import (
    POSSIBLE_SAME_PERSON_EVENT,
    CategoryScopeDenied,
    categories_conflict,
    category_for_write,
    link_suspected_same_as,
    normalize_display_name,
    resolve_category_filter,
)


class Birthday(BaseModel):
    year: int | None = Field(default=None, ge=1850, le=2100)
    month: int | None = Field(default=None, ge=1, le=12)
    day: int | None = Field(default=None, ge=1, le=31)


class EmailInput(BaseModel):
    address: EmailStr
    type: Literal["work", "home", "personal", "other"] = "other"
    is_primary: bool = False


class PhoneInput(BaseModel):
    e164: str = Field(pattern=r"^\+[1-9]\d{1,14}$")
    type: Literal["mobile", "work", "home", "fax", "other"] = "mobile"
    is_primary: bool = False


_TAG_RE = re.compile(r"^[a-zA-Z0-9_\-\.\: ]+$")


def _normalize_tag(tag: str) -> str:
    normalized = re.sub(r"\s+", "-", tag.strip().lower())
    if not normalized or not _TAG_RE.match(tag):
        raise ValueError(f"invalid tag: {tag}")
    return normalized


class OrganizationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=300)
    role: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=200)
    domain: str | None = Field(default=None, max_length=253)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("organization.name must not be blank")
        return value

    @field_validator("role", "title", mode="before")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    @field_validator("domain")
    @classmethod
    def normalize_domain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower().removeprefix("https://").removeprefix("http://")
        normalized = normalized.split("/", 1)[0].removeprefix("www.")
        if "." not in normalized or " " in normalized:
            raise ValueError("organization.domain must be a DNS host name")
        return normalized


class IdentifierInput(BaseModel):
    namespace: str = Field(min_length=1, max_length=60)
    value: str = Field(min_length=1, max_length=400)


class IMHandleInput(BaseModel):
    protocol: str = Field(min_length=1, max_length=40)
    handle: str = Field(min_length=1, max_length=400)
    label: str | None = Field(default=None, max_length=120)
    is_primary: bool = False


class CreatePersonInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=200)
    kind: Literal["individual", "group", "org", "location"] = "individual"
    given_name: str | None = Field(default=None, max_length=100)
    family_name: str | None = Field(default=None, max_length=100)
    additional_names: list[str] = Field(default_factory=list, max_length=5)
    honorific_prefix: str | None = Field(default=None, max_length=40)
    honorific_suffix: str | None = Field(default=None, max_length=40)
    nicknames: list[str] = Field(default_factory=list, max_length=10)
    pronouns: str | None = Field(default=None, max_length=40)
    gender_identity: str | None = Field(default=None, max_length=120)
    birthday: Birthday | None = None
    preferred_languages: list[str] = Field(default_factory=list, max_length=5)
    time_zone: str | None = Field(default=None, max_length=60)
    preferred_contact_channel: (
        Literal["email", "phone", "sms", "signal", "imessage", "linkedin", "other"] | None
    ) = None
    headline: str | None = Field(default=None, max_length=200)
    bio: str | None = Field(default=None, max_length=4000)
    occupation_title: str | None = Field(default=None, max_length=120)
    organization: OrganizationInput | None = None
    emails: list[EmailInput] = Field(default_factory=list, max_length=20)
    phones: list[PhoneInput] = Field(default_factory=list, max_length=20)
    im_handles: list[IMHandleInput] = Field(default_factory=list, max_length=20)
    initial_tags: list[str] = Field(default_factory=list, max_length=20)
    # PERSONAL is the owner's network. PROSPECT is a sourced lead. Omitted on a
    # human write stays PERSONAL; omitted on a service/agent write becomes PROSPECT.
    category: Literal["PERSONAL", "PROSPECT"] | None = None
    tenant_membership_notes: str | None = Field(default=None, max_length=2000)
    idempotency_key: uuid.UUID | None = None
    confidence: float = Field(default=1.0, ge=0, le=1)

    @field_validator("emails", "phones", "im_handles")
    @classmethod
    def validate_single_primary(cls, value):
        if sum(item.is_primary for item in value) > 1:
            raise ValueError("Only one primary contact point is allowed per collection")
        return value

    @field_validator("initial_tags")
    @classmethod
    def normalize_initial_tags(cls, tags: list[str]) -> list[str]:
        return list(dict.fromkeys(_normalize_tag(tag) for tag in tags))

    @field_validator("preferred_languages")
    @classmethod
    def validate_languages(cls, value: list[str]) -> list[str]:
        for item in value:
            if len(item) > 8 or not item[:2].isalpha():
                raise ValueError("preferred_languages must be BCP-47-like tags")
        return value


class CreatePersonOutput(ToolOutput):
    person_id: uuid.UUID
    etag: str
    vcard_uid: str
    display_name: str
    kind: str
    created_at: datetime | None
    status: Literal["applied", "proposed"]
    event_id: uuid.UUID | None = None
    proposal_id: uuid.UUID | None = None


class UpsertPersonInput(CreatePersonInput):
    match_by: list[IdentifierInput] = Field(min_length=1, max_length=5)
    display_name: str | None = Field(default=None, min_length=1, max_length=200)  # type: ignore[assignment]
    conflict_strategy: Literal[
        "fill_blanks", "prefer_incoming", "prefer_existing", "propose_only"
    ] = "fill_blanks"
    confidence: float = Field(default=0.9, ge=0, le=1)


class UpsertPersonOutput(ToolOutput):
    person_id: uuid.UUID
    action: Literal["created", "updated", "noop"]
    changed_fields: list[str]
    etag: str
    status: Literal["applied", "proposed"]
    event_id: uuid.UUID | None = None
    proposal_id: uuid.UUID | None = None


class GetPersonInput(BaseModel):
    person_id: uuid.UUID
    include: list[str] = Field(default_factory=list, max_length=15)
    latest_interactions_limit: int = Field(default=5, ge=1, le=50)
    as_of: datetime | None = None


class GetPersonOutput(ToolOutput):
    person_id: uuid.UUID
    etag: str
    vcard_uid: str | None
    display_name: str
    kind: str
    category: str | None = None
    status: str
    merged_into_id: uuid.UUID | None = None
    # Name fields (exposed end-to-end; see CO-expose-fields).
    given_name: str | None = None
    family_name: str | None = None
    additional_names: list[str] = Field(default_factory=list)
    honorific_prefix: str | None = None
    honorific_suffix: str | None = None
    phonetic_given_name: str | None = None
    phonetic_family_name: str | None = None
    nicknames: list[str] = Field(default_factory=list)
    file_as: str | None = None
    pronouns: str | None = None
    emails: list[dict[str, Any]] | None = None
    phones: list[dict[str, Any]] | None = None
    im_handles: list[dict[str, Any]] | None = None
    identifiers: list[dict[str, Any]] | None = None
    urls: list[dict[str, Any]] | None = None
    # The owner's personal relationship to this contact (friend, coworker,
    # family, client, …). Held per-tenant in person_tenant_membership.custom_attrs
    # so it's the *caller's* view, not a shared fact about the person.
    relationship_category: str | None = None
    recent_events: list[dict[str, Any]]


class SetRelationshipCategoryInput(BaseModel):
    person_id: uuid.UUID
    # The owner's relationship to this contact. Free text (the UI offers common
    # values: friend, family, coworker, colleague, client, vendor, acquaintance,
    # mentor, classmate, neighbor, …). Empty / null clears it.
    category: str | None = Field(default=None, max_length=40)


class SetRelationshipCategoryOutput(ToolOutput):
    person_id: uuid.UUID
    relationship_category: str | None


class UpdatePersonInput(BaseModel):
    person_id: uuid.UUID
    etag: str
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    given_name: str | None = Field(default=None, max_length=100)
    family_name: str | None = Field(default=None, max_length=100)
    additional_names: list[str] = Field(default_factory=list, max_length=5)
    honorific_prefix: str | None = Field(default=None, max_length=40)
    honorific_suffix: str | None = Field(default=None, max_length=40)
    phonetic_given_name: str | None = Field(default=None, max_length=100)
    phonetic_family_name: str | None = Field(default=None, max_length=100)
    nicknames: list[str] = Field(default_factory=list, max_length=10)
    file_as: str | None = Field(default=None, max_length=200)
    pronouns: str | None = Field(default=None, max_length=40)
    headline: str | None = Field(default=None, max_length=200)
    bio: str | None = Field(default=None, max_length=4000)
    occupation_title: str | None = Field(default=None, max_length=120)
    source_label: str | None = Field(default=None, max_length=120)
    confidence: float = Field(default=1.0, ge=0, le=1)


class UpdatePersonOutput(ToolOutput):
    person_id: uuid.UUID
    etag: str
    changed_fields: list[str]
    status: Literal["applied", "proposed"]
    event_id: uuid.UUID | None = None


class ArchivePersonInput(BaseModel):
    person_id: uuid.UUID
    reason: Literal[
        "left_company", "lost_touch", "duplicate", "requested_removal", "deceased", "spam", "other"
    ]
    reason_note: str | None = Field(default=None, max_length=500)
    archive_in_all_tenants: bool = False
    confidence: float = Field(default=1.0, ge=0, le=1)


class ArchivePersonOutput(ToolOutput):
    person_id: uuid.UUID
    status: Literal["applied", "proposed"]
    archived_at: datetime
    event_id: uuid.UUID | None = None
    undo_event_class: str = "person.archive"
    undo_until: None = None


class DeletePersonInput(BaseModel):
    person_id: uuid.UUID
    reason: Literal["gdpr_erasure", "admin_cleanup", "test_data", "legal_hold_released"]
    reason_note: str = Field(min_length=1, max_length=1000)
    confirmation_phrase: Literal["DELETE THIS PERSON PERMANENTLY"]
    retain_anonymized_audit: bool = True


class DeletePersonOutput(ToolOutput):
    person_id: uuid.UUID
    # `deleted_at` is the moment the row was HARD-deleted. There is no tombstone
    # and no future purge job today, so the old `tombstoned_at`/`hard_purge_at`
    # fields were fictions — removed. `undo_until` is None because an immediate
    # hard delete cannot be undone; a real undo window only exists under the
    # (dormant) two-phase compliance engine, which will repopulate it.
    deleted_at: datetime
    event_id: uuid.UUID
    undo_until: datetime | None = None
    status: Literal["applied"]
    cascade_summary: dict[str, int]


class ListPeopleInput(BaseModel):
    tags_any: list[str] | None = Field(default=None, max_length=20)
    tags_all: list[str] | None = Field(default=None, max_length=20)
    current_org_id: uuid.UUID | None = None
    has_email: bool | None = None
    has_email_domain: str | None = Field(default=None, max_length=253)
    relationship_temperature_any: list[Literal["cold", "warm", "hot", "dormant"]] | None = None
    # Omitted: a human sees both categories; a service or agent sees PROSPECT only.
    category: Literal["PERSONAL", "PROSPECT", "ALL"] | None = None
    include_archived: bool = False
    sort: Literal["display_name", "last_interaction_at", "created_at", "communication_strength"] = (
        "display_name"
    )
    sort_order: Literal["asc", "desc"] = "asc"
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = None

    @field_validator("tags_any", "tags_all")
    @classmethod
    def normalize_tags(cls, tags: list[str] | None) -> list[str] | None:
        return [_normalize_tag(tag) for tag in tags] if tags else tags


class ListPeopleOutput(ToolOutput):
    items: list[PersonSummary]
    count: int
    next_cursor: str | None = None
    total_count: int | None = None


class SearchPeopleInput(ListPeopleInput):
    query: str | None = Field(default=None, min_length=1, max_length=500)
    query_mode: Literal["lexical", "semantic", "hybrid"] = "hybrid"
    semantic_threshold: float = Field(default=0.55, ge=0, le=1)
    boost_recent_interaction: bool = True


class SearchResult(PersonSummary):
    match_score: float
    match_snippets: list[str] = Field(default_factory=list)
    relationship_category: str | None = None


class SearchPeopleOutput(ToolOutput):
    items: list[SearchResult]
    count: int
    next_cursor: str | None = None
    total_count: int | None = None


class FindPersonByIdentifierInput(BaseModel):
    identifiers: list[IdentifierInput] = Field(min_length=1, max_length=10)
    match_mode: Literal["all_must_match", "any_can_match"] = "any_can_match"
    category: Literal["PERSONAL", "PROSPECT", "ALL"] | None = None


class IdentifierMatch(BaseModel):
    namespace: str
    value: str


class IdentifierMatchOutput(PersonSummary):
    matched_on: list[IdentifierMatch]


class FindPersonByIdentifierOutput(ToolOutput):
    matches: list[IdentifierMatchOutput]
    ambiguous: bool


class IdentityLinkSearchInput(BaseModel):
    """Minimal, lexical-only search used by Meeting-Ops participant linking."""

    query: str = Field(min_length=2, max_length=200)
    limit: int = Field(default=10, ge=1, le=25)


class IdentityLinkSearchResult(BaseModel):
    person_id: uuid.UUID
    display_name: str
    primary_email: str | None = None
    match_confidence: float = Field(ge=0, le=1)
    match_basis: Literal[
        "exact_email",
        "exact_name",
        "email_prefix",
        "name_prefix",
        "email_contains",
        "name_contains",
    ]


class IdentityLinkSearchOutput(ToolOutput):
    items: list[IdentityLinkSearchResult]
    count: int
    ambiguous: bool


class ResolvePersonIdInput(BaseModel):
    person_id: uuid.UUID


class ResolvePersonIdOutput(ToolOutput):
    requested_person_id: uuid.UUID
    canonical_person_id: uuid.UUID | None = None
    alias_ids: list[uuid.UUID] = Field(default_factory=list)
    status: Literal["canonical", "redirected", "not_found", "not_linkable"]


class BulkUpsertPeopleInput(BaseModel):
    people: list[UpsertPersonInput] = Field(alias="items", min_length=1, max_length=50)
    conflict_strategy: Literal[
        "fill_blanks", "prefer_incoming", "prefer_existing", "propose_only"
    ] = "fill_blanks"
    source_label: str = Field(max_length=120)
    idempotency_key: uuid.UUID | None = None


class BulkResult(BaseModel):
    index: int
    action: str
    person_id: uuid.UUID | None = None
    error_code: str | None = None
    error_message: str | None = None


class BulkUpsertPeopleOutput(ToolOutput):
    created: int
    updated: int
    noop: int
    errors: int
    results: list[BulkResult]
    batch_event_id: uuid.UUID | None = None


class BulkArchivePeopleInput(BaseModel):
    person_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)
    reason: Literal[
        "left_company", "lost_touch", "duplicate", "requested_removal", "deceased", "spam", "other"
    ]
    reason_note: str | None = Field(default=None, max_length=500)
    confidence: float = Field(default=1.0, ge=0, le=1)
    idempotency_key: uuid.UUID | None = None


class BulkArchivePeopleOutput(ToolOutput):
    archived: int
    already_archived: int
    errors: int
    results: list[BulkResult]
    batch_event_id: uuid.UUID | None = None


def _kind(value: str) -> PersonKind:
    if value == "org":
        return PersonKind.organization_alias
    if value == "location":
        return PersonKind.location_alias
    return PersonKind(value)


def _preferred(value: str | None) -> PreferredContact:
    if value is None:
        return PreferredContact.unknown
    if value == "phone":
        return PreferredContact.call
    if value in {"linkedin", "other"}:
        return PreferredContact.unknown
    return PreferredContact(value)


def _email_type(value: str) -> EmailType:
    return EmailType.personal if value == "home" else EmailType(value)


def _phone_type(value: str) -> PhoneType:
    return PhoneType(value)


def _scope_denied(exc: CategoryScopeDenied) -> ToolError:
    return ToolError(
        INSUFFICIENT_SCOPE,
        f"missing required scope(s): {exc.scope}",
        retryable=False,
    )


def _principal_of(ctx: MCPContext) -> tuple[dict, object, object]:
    """Claims, actor chain and human authority of the caller. Internal tool contexts and thin test contexts carry
    none of them; by the category rule a caller with no issuer is a person, so absent means empty, never an error."""
    return (getattr(ctx, "claims", None) or {}, getattr(ctx, "actor_chain", None), getattr(ctx, "human_authority", None))


def _category_for_write(ctx: MCPContext, explicit: str | None, tags: list[str]) -> ContactCategory:
    claims, actor_chain, human_authority = _principal_of(ctx)
    try:
        return category_for_write(
            claims,
            explicit,
            tags,
            actor_chain=actor_chain,
            human_authority=human_authority,
        )
    except CategoryScopeDenied as exc:
        raise _scope_denied(exc) from exc


def _resolved_read_category(ctx: MCPContext, requested: str | None) -> ContactCategory | None:
    claims, actor_chain, human_authority = _principal_of(ctx)
    try:
        return resolve_category_filter(
            claims,
            requested,
            actor_chain=actor_chain,
            human_authority=human_authority,
        )
    except CategoryScopeDenied as exc:
        raise _scope_denied(exc) from exc


def _same_category(person: Person, category: ContactCategory) -> bool:
    return not categories_conflict(person.category, category)


def _organization_role(organization: OrganizationInput) -> tuple[RoleType, str | None]:
    raw_role = organization.role.strip().lower().replace("-", "_").replace(" ", "_") if organization.role else ""
    try:
        role_type = RoleType(raw_role or RoleType.employee.value)
    except ValueError:
        # The existing link schema requires a RoleType. Preserve a non-enum
        # caller role as the title rather than rejecting an otherwise useful
        # organization association.
        role_type = RoleType.employee
    title = organization.title
    if title is None and raw_role and role_type == RoleType.employee:
        title = organization.role
    return role_type, title


async def _resolve_organization(ctx: MCPContext, data: OrganizationInput) -> Organization:
    normalized_name = normalize_display_name(data.name)
    organizations = (
        await ctx.db.scalars(
            select(Organization).where(
                Organization.canonical_owner_tenant_id == ctx.tenant_id
            )
        )
    ).all()
    organization = next(
        (
            candidate
            for candidate in organizations
            if normalized_name
            in {
                normalize_display_name(candidate.display_name),
                normalize_display_name(candidate.legal_name),
            }
        ),
        None,
    )
    if organization is None and data.domain:
        organization = await ctx.db.scalar(
            select(Organization).where(
                Organization.canonical_owner_tenant_id == ctx.tenant_id,
                func.lower(Organization.domain) == data.domain,
            )
        )
    if organization is not None:
        return organization

    organization = Organization(
        id=uuid.uuid4(),
        kind=OrgKind.company,
        legal_name=data.name,
        display_name=data.name,
        domain=data.domain,
        canonical_owner_tenant_id=ctx.tenant_id,
        merge_status=MergeStatus.canonical,
        retention_class=RetentionClass.operational_2y,
        created_by_actor_id=uuid.UUID(ctx.user_id) if _is_uuid(ctx.user_id) else None,
    )
    ctx.db.add(organization)
    return organization


async def _demote_other_primary_roles(
    ctx: MCPContext, person_id: uuid.UUID, keep_id: uuid.UUID | None = None
) -> None:
    rows = (
        await ctx.db.execute(
            select(PersonOrgRole).where(
                PersonOrgRole.person_id == person_id,
                PersonOrgRole.is_primary.is_(True),
                PersonOrgRole.ended_at.is_(None),
            )
        )
    ).scalars()
    for row in rows:
        if keep_id is None or row.id != keep_id:
            row.is_primary = False


async def _attach_organization(
    ctx: MCPContext,
    person: Person,
    organization: OrganizationInput | None,
    confidence: float,
) -> bool:
    if organization is None:
        return False

    resolved = await _resolve_organization(ctx, organization)
    role_type, title = _organization_role(organization)
    role = await ctx.db.scalar(
        select(PersonOrgRole)
        .where(
            PersonOrgRole.person_id == person.id,
            PersonOrgRole.organization_id == resolved.id,
            PersonOrgRole.ended_at.is_(None),
        )
        .order_by(PersonOrgRole.is_primary.desc(), PersonOrgRole.created_at.asc())
        .limit(1)
    )
    changed = False
    if role is None:
        await _demote_other_primary_roles(ctx, person.id)
        role = PersonOrgRole(
            id=uuid.uuid4(),
            person_id=person.id,
            organization_id=resolved.id,
            role_type=role_type,
            title=title,
            is_primary=True,
            confidence=Decimal(str(confidence)),
        )
        ctx.db.add(role)
        # current_org_role_id has a database FK that is not represented on the
        # ORM column. Insert the role before setting that projection on a new
        # or existing person.
        await ctx.db.flush()
        changed = True
    else:
        if title and not role.title:
            role.title = title
            changed = True
        if not role.is_primary:
            await _demote_other_primary_roles(ctx, person.id, keep_id=role.id)
            role.is_primary = True
            changed = True

    if person.current_org_id != resolved.id:
        person.current_org_id = resolved.id
        changed = True
    if person.current_org_role_id != role.id:
        person.current_org_role_id = role.id
        changed = True
    return changed


async def _insert_person(
    ctx: MCPContext, data: CreatePersonInput, *, category: ContactCategory | None = None
) -> Person:
    etag = str(uuid.uuid4())
    resolved = category if category is not None else _category_for_write(
        ctx, data.category, data.initial_tags
    )
    person = Person(
        id=uuid.uuid4(),
        display_name=data.display_name,
        category=resolved,
        kind=_kind(data.kind),
        given_name=data.given_name,
        family_name=data.family_name,
        additional_names=data.additional_names,
        honorific_prefix=data.honorific_prefix,
        honorific_suffix=data.honorific_suffix,
        nicknames=data.nicknames,
        pronouns=data.pronouns,
        gender_identity=data.gender_identity,
        birthday=data.birthday.model_dump(exclude_none=False) if data.birthday else None,
        preferred_languages=data.preferred_languages,
        time_zone=data.time_zone,
        preferred_contact_channel=_preferred(data.preferred_contact_channel),
        headline=data.headline,
        bio=data.bio,
        occupation_title=data.occupation_title,
        canonical_owner_tenant_id=ctx.tenant_id,
        vcard_uid=f"urn:uuid:{uuid.uuid4()}",
        created_by_actor_id=uuid.UUID(ctx.user_id) if _is_uuid(ctx.user_id) else None,
        etag=etag,
    )
    ctx.db.add(person)
    ctx.db.add(
        PersonTenantMembership(
            person_id=person.id,
            tenant_id=ctx.tenant_id,
            notes=data.tenant_membership_notes,
            tags=list(data.initial_tags),
            added_by=uuid.UUID(ctx.user_id) if _is_uuid(ctx.user_id) else None,
        )
    )
    primary_index = next((i for i, item in enumerate(data.emails) if item.is_primary), 0)
    for index, email_item in enumerate(data.emails):
        ctx.db.add(
            Email(
                person_id=person.id,
                address=str(email_item.address).lower(),
                type=_email_type(email_item.type),
                is_primary=index == primary_index,
                confidence=data.confidence,
            )
        )
    primary_index = next((i for i, item in enumerate(data.phones) if item.is_primary), 0)
    for index, phone_item in enumerate(data.phones):
        ctx.db.add(
            Phone(
                person_id=person.id,
                e164=phone_item.e164,
                type=_phone_type(phone_item.type),
                is_primary=index == primary_index,
                confidence=data.confidence,
            )
        )
    primary_index = next((i for i, item in enumerate(data.im_handles) if item.is_primary), 0)
    for index, handle_item in enumerate(data.im_handles):
        ctx.db.add(
            IMHandle(
                person_id=person.id,
                protocol=handle_item.protocol.strip().lower(),
                handle=handle_item.handle.strip(),
                label=handle_item.label,
                is_primary=index == primary_index,
                confidence=data.confidence,
            )
        )
    await ctx.db.flush()
    await _attach_organization(ctx, person, data.organization, data.confidence)
    await ctx.db.flush()
    return person


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (TypeError, ValueError):
        return False
    return True


async def _ensure_emails(
    ctx: MCPContext, person: Person, emails: list[EmailInput], confidence: float
) -> bool:
    if not emails:
        return False
    existing = (
        await ctx.db.execute(select(Email).where(Email.person_id == person.id))
    ).scalars().all()
    seen = {str(row.address).strip().lower() for row in existing}
    has_primary = any(row.is_primary for row in existing)
    preferred_key = next(
        (str(item.address).strip().lower() for item in emails if item.is_primary),
        None,
    )
    added = 0
    for item in emails:
        address = str(item.address).strip().lower()
        if address in seen:
            continue
        make_primary = not has_primary and (
            address == preferred_key if preferred_key is not None else added == 0
        )
        ctx.db.add(
            Email(
                person_id=person.id,
                address=address,
                type=_email_type(item.type),
                is_primary=make_primary,
                confidence=Decimal(str(confidence)),
            )
        )
        seen.add(address)
        added += 1
        if make_primary:
            has_primary = True
    return added > 0


async def _ensure_phones(
    ctx: MCPContext, person: Person, phones: list[PhoneInput], confidence: float
) -> bool:
    if not phones:
        return False
    existing = (
        await ctx.db.execute(select(Phone).where(Phone.person_id == person.id))
    ).scalars().all()
    seen = {row.e164.strip() for row in existing}
    has_primary = any(row.is_primary for row in existing)
    preferred_key = next(
        (item.e164.strip() for item in phones if item.is_primary),
        None,
    )
    added = 0
    for item in phones:
        e164 = item.e164.strip()
        if e164 in seen:
            continue
        make_primary = not has_primary and (
            e164 == preferred_key if preferred_key is not None else added == 0
        )
        ctx.db.add(
            Phone(
                person_id=person.id,
                e164=e164,
                type=_phone_type(item.type),
                is_primary=make_primary,
                confidence=Decimal(str(confidence)),
            )
        )
        seen.add(e164)
        added += 1
        if make_primary:
            has_primary = True
    return added > 0


async def _ensure_initial_tags(
    ctx: MCPContext, person: Person, tags: list[str]
) -> bool:
    if not tags:
        return False
    membership = await ctx.db.get(PersonTenantMembership, (person.id, ctx.tenant_id))
    if membership is None:
        membership = PersonTenantMembership(
            person_id=person.id,
            tenant_id=ctx.tenant_id,
            tags=[],
        )
        ctx.db.add(membership)
    present = set(membership.tags or [])
    incoming = {_normalize_tag(tag) for tag in tags}
    added = incoming - present
    if not added:
        return False
    membership.tags = sorted(present | incoming)
    return True


async def _ensure_im_handles(
    ctx: MCPContext, person: Person, handles: list[IMHandleInput], confidence: float
) -> list[IMHandle]:
    """Idempotently add incoming IM handles that are not already present.

    Used by upsert_person on the existing-person path so a Customer-Ops
    ingest_lead (which pushes handles through im_handles) lands handles even when
    the person was matched by email/phone rather than freshly created.
    """
    added: list[IMHandle] = []
    if not handles:
        return added
    existing = (
        await ctx.db.execute(
            select(IMHandle).where(IMHandle.person_id == person.id)
        )
    ).scalars().all()
    seen = {(h.protocol.strip().lower(), h.handle.strip().lower()) for h in existing}
    has_primary = any(h.is_primary for h in existing)
    preferred_key = next(
        ((h.protocol.strip().lower(), h.handle.strip().lower()) for h in handles if h.is_primary),
        None,
    )
    # Preserve existing preferences; only choose among new rows on ingestion.
    if preferred_key in seen:
        preferred_key = None
    for item in handles:
        key = (item.protocol.strip().lower(), item.handle.strip().lower())
        if key in seen:
            continue
        # First handle overall becomes primary when none exists (matches the
        # add/create semantics); an explicitly primary incoming handle wins the
        # still-open primary slot. We never demote an existing primary on upsert —
        # ingestion must not silently reorder a contact's preferred channel.
        make_primary = not has_primary and (key == preferred_key if preferred_key else not added)
        row = IMHandle(
            person_id=person.id,
            protocol=item.protocol.strip().lower(),
            handle=item.handle.strip(),
            label=item.label,
            is_primary=make_primary,
            confidence=Decimal(str(confidence)),
        )
        ctx.db.add(row)
        added.append(row)
        seen.add(key)
        if make_primary:
            has_primary = True
    return added


async def create_person(ctx: MCPContext, args: BaseModel) -> CreatePersonOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("person:write",))
    data = CreatePersonInput.model_validate(args)
    cached = await check_or_register(
        ctx,
        idempotency_key=str(data.idempotency_key) if data.idempotency_key else None,
        tool_name="create_person",
        stable_args_hash=stable_hash(data),
    )
    if cached is not None:
        return CreatePersonOutput.model_validate(cached)
    person = await _insert_person(ctx, data)
    await _flag_cross_category_collisions(ctx, person, include_names=True)
    event_id = await emit_action_event(
        ctx,
        event_type="person.create",
        aggregate_type="person",
        aggregate_id=person.id,
        payload_before=None,
        payload_after={"person_id": str(person.id), "display_name": person.display_name},
        confidence=data.confidence,
    )
    output = CreatePersonOutput(
        person_id=person.id,
        etag=person.etag,
        vcard_uid=person.vcard_uid or "",
        display_name=person.display_name,
        kind=person.kind.value,
        created_at=person.created_at,
        status="applied",
        event_id=event_id,
    )
    if data.idempotency_key:
        await store_result(ctx, str(data.idempotency_key), output.model_dump(mode="json"))
    return output


async def _find_by_identifier(
    ctx: MCPContext, identifiers: list[IdentifierInput]
) -> list[tuple[Person, list[IdentifierMatch]]]:
    found: dict[uuid.UUID, tuple[Person, list[IdentifierMatch]]] = {}
    for ident in identifiers:
        namespace = ident.namespace.lower()
        value = ident.value.strip()
        rows: list[tuple[Person, str]]
        if namespace == "email":
            result = await ctx.db.execute(
                select(Person, Email.address)
                .join(Email, Email.person_id == Person.id)
                .where(
                    Person.canonical_owner_tenant_id == ctx.tenant_id,
                    func.lower(Email.address) == value.lower(),
                )
            )
            rows = [(row[0], row[1]) for row in result.all()]
        elif namespace == "phone":
            result = await ctx.db.execute(
                select(Person, Phone.e164)
                .join(Phone, Phone.person_id == Person.id)
                .where(Person.canonical_owner_tenant_id == ctx.tenant_id, Phone.e164 == value)
            )
            rows = [(row[0], row[1]) for row in result.all()]
        else:
            rows = []
        for person, matched_value in rows:
            matched = IdentifierMatch(namespace=namespace, value=matched_value)
            if person.id in found:
                found[person.id][1].append(matched)
            else:
                found[person.id] = (person, [matched])
    return list(found.values())


async def upsert_person(ctx: MCPContext, args: BaseModel) -> UpsertPersonOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("person:write",))
    data = UpsertPersonInput.model_validate(args)
    cached = await check_or_register(
        ctx,
        idempotency_key=str(data.idempotency_key) if data.idempotency_key else None,
        tool_name="upsert_person",
        stable_args_hash=stable_hash(data),
    )
    if cached is not None:
        return UpsertPersonOutput.model_validate(cached)
    incoming_category = _category_for_write(ctx, data.category, data.initial_tags)
    matches = await _find_by_identifier(ctx, data.match_by)
    same = [
        (person, found) for person, found in matches if _same_category(person, incoming_category)
    ]
    other = [person for person, _found in matches if not _same_category(person, incoming_category)]
    if len(same) > 1:
        raise ToolError(AMBIGUOUS_MATCH, "multiple natural-key matches found", retryable=False)
    if not same:
        if data.display_name is None:
            raise ToolError(VALIDATION_FAILED, "display_name is required when creating")
        # An opposite-category email/phone hit is a different record. Do not
        # update, merge, or overwrite it.
        person = await _insert_person(ctx, data, category=incoming_category)
        event_type = "person.upsert.create"
        action: Literal["created", "updated", "noop"] = "created"
        changed_fields = ["*"]
        await _flag_cross_category_collisions(ctx, person, include_names=True, also=other)
    else:
        person = same[0][0]
        changed_fields = []
        for field in (
            "display_name",
            "given_name",
            "family_name",
            "pronouns",
            "headline",
            "bio",
            "occupation_title",
        ):
            incoming = getattr(data, field)
            if incoming is None:
                continue
            current = getattr(person, field)
            if data.conflict_strategy == "prefer_existing" and current:
                continue
            if current != incoming:
                setattr(person, field, incoming)
                changed_fields.append(field)
        if await _ensure_im_handles(ctx, person, data.im_handles, data.confidence):
            changed_fields.append("im_handles")
        if await _ensure_emails(ctx, person, data.emails, data.confidence):
            changed_fields.append("emails")
        if await _ensure_phones(ctx, person, data.phones, data.confidence):
            changed_fields.append("phones")
        if await _ensure_initial_tags(ctx, person, data.initial_tags):
            changed_fields.append("initial_tags")
        if await _attach_organization(ctx, person, data.organization, data.confidence):
            changed_fields.append("organization")
        if changed_fields:
            person.etag = str(uuid.uuid4())
        action = "updated" if changed_fields else "noop"
        event_type = "person.upsert.update"
        await _flag_cross_category_collisions(ctx, person, include_names=False, also=other)
    await ctx.db.flush()
    event_id = await emit_action_event(
        ctx,
        event_type=event_type,
        aggregate_type="person",
        aggregate_id=person.id,
        payload_before=None,
        payload_after={"action": action, "changed_fields": changed_fields},
        confidence=data.confidence,
    )
    output = UpsertPersonOutput(
        person_id=person.id,
        action=action,
        changed_fields=changed_fields,
        etag=person.etag,
        status="applied",
        event_id=event_id,
    )
    if data.idempotency_key:
        await store_result(ctx, str(data.idempotency_key), output.model_dump(mode="json"))
    return output


async def get_person(ctx: MCPContext, args: BaseModel) -> GetPersonOutput:
    require_role(ctx, "CLIENT")
    require_scopes(ctx, ("person:read",))
    data = GetPersonInput.model_validate(args)
    person = await load_person(ctx, data.person_id, for_read=True)
    emails = None
    phones = None
    im_handles = None
    identifiers = None
    urls = None
    if "emails" in data.include:
        result = await ctx.db.execute(
            select(Email).where(Email.person_id == person.id).order_by(Email.is_primary.desc())
        )
        emails = [
            {
                "id": str(row.id),
                "address": row.address,
                "type": row.type.value,
                "is_primary": row.is_primary,
            }
            for row in result.scalars()
        ]
    if "phones" in data.include:
        result = await ctx.db.execute(
            select(Phone).where(Phone.person_id == person.id).order_by(Phone.is_primary.desc())
        )
        phone_rows = cast(list[Phone], result.scalars().all())
        phones = [
            {
                "id": str(row.id),
                "e164": row.e164,
                "type": row.type.value,
                "is_primary": row.is_primary,
            }
            for row in phone_rows
        ]
    if "im_handles" in data.include:
        result = await ctx.db.execute(
            select(IMHandle).where(IMHandle.person_id == person.id).order_by(IMHandle.is_primary.desc())
        )
        im_handles = [
            {
                "id": str(row.id),
                "etag": row.updated_at.isoformat(),
                "protocol": row.protocol,
                "handle": row.handle,
                "label": row.label,
                "is_primary": row.is_primary,
            }
            for row in result.scalars()
        ]
    if "identifiers" in data.include:
        result = await ctx.db.execute(
            select(Identifier).where(Identifier.person_id == person.id)
        )
        identifiers = [
            {
                "id": str(row.id),
                "etag": row.updated_at.isoformat(),
                "namespace": row.namespace,
                "value": row.value,
                "url": row.url,
                "verified": row.verified,
            }
            for row in result.scalars()
        ]
    if "urls" in data.include:
        result = await ctx.db.execute(
            select(Url).where(Url.person_id == person.id).order_by(Url.is_primary.desc())
        )
        urls = [
            {
                "id": str(row.id),
                "etag": row.updated_at.isoformat(),
                "url": row.url,
                "type": row.type,
                "label": row.label,
                "is_primary": row.is_primary,
            }
            for row in result.scalars()
        ]
    membership = await ctx.db.get(PersonTenantMembership, (person.id, ctx.tenant_id))
    relationship_category = (
        (membership.custom_attrs or {}).get("relationship_category") if membership else None
    )
    events = await ctx.db.execute(
        select(ActionEvent)
        .where(ActionEvent.tenant_id == ctx.tenant_id, ActionEvent.aggregate_id == person.id)
        .order_by(ActionEvent.proposed_at.desc())
        .limit(10)
    )
    return GetPersonOutput(
        person_id=person.id,
        etag=person.etag,
        vcard_uid=person.vcard_uid,
        display_name=person.display_name,
        kind=person.kind.value,
        category=person.category.value if hasattr(person.category, "value") else person.category,
        status="archived" if person.merge_status == MergeStatus.archived else "active",
        merged_into_id=person.merged_into_id,
        given_name=person.given_name,
        family_name=person.family_name,
        additional_names=person.additional_names or [],
        honorific_prefix=person.honorific_prefix,
        honorific_suffix=person.honorific_suffix,
        phonetic_given_name=person.phonetic_given_name,
        phonetic_family_name=person.phonetic_family_name,
        nicknames=person.nicknames or [],
        file_as=person.file_as,
        pronouns=person.pronouns,
        emails=emails,
        phones=phones,
        im_handles=im_handles,
        identifiers=identifiers,
        urls=urls,
        relationship_category=relationship_category,
        recent_events=[
            {
                "event_id": str(event.event_id),
                "event_type": event.event_type,
                "status": event.status.value,
            }
            for event in events.scalars()
        ],
    )


async def set_relationship_category(
    ctx: MCPContext, args: BaseModel
) -> SetRelationshipCategoryOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("person:write",))
    data = SetRelationshipCategoryInput.model_validate(args)
    person = await load_person(ctx, data.person_id)
    category = (data.category or "").strip() or None

    membership = await ctx.db.get(PersonTenantMembership, (person.id, ctx.tenant_id))
    if membership is None:
        membership = PersonTenantMembership(person_id=person.id, tenant_id=ctx.tenant_id)
        ctx.db.add(membership)
    # Reassign a NEW dict so SQLAlchemy flags the JSONB column dirty (in-place
    # mutation of a JSONB dict isn't tracked).
    attrs = dict(membership.custom_attrs or {})
    if category:
        attrs["relationship_category"] = category
    else:
        attrs.pop("relationship_category", None)
    membership.custom_attrs = attrs
    await ctx.db.flush()
    return SetRelationshipCategoryOutput(
        person_id=person.id, relationship_category=category
    )


async def update_person(ctx: MCPContext, args: BaseModel) -> UpdatePersonOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("person:write",))
    data = UpdatePersonInput.model_validate(args)
    person = await load_person(ctx, data.person_id)
    if person.etag != data.etag:
        raise ToolError(STALE_ETAG, "etag does not match current person version", retryable=False)
    before = {"etag": person.etag, "display_name": person.display_name}
    changed = []
    supplied = data.model_fields_set
    for field in (
        "display_name",
        "given_name",
        "family_name",
        "additional_names",
        "honorific_prefix",
        "honorific_suffix",
        "phonetic_given_name",
        "phonetic_family_name",
        "nicknames",
        "file_as",
        "pronouns",
        "headline",
        "bio",
        "occupation_title",
    ):
        if field in supplied and getattr(person, field) != getattr(data, field):
            setattr(person, field, getattr(data, field))
            changed.append(field)
    if changed:
        person.etag = str(uuid.uuid4())
    await ctx.db.flush()
    # touch_updated replaces the etag in PostgreSQL; return/audit that stored version.
    await ctx.db.refresh(person)
    event_id = await emit_action_event(
        ctx,
        event_type="person.update",
        aggregate_type="person",
        aggregate_id=person.id,
        payload_before=before,
        payload_after={"changed_fields": changed, "etag": person.etag},
        confidence=data.confidence,
        evidence={"source_label": data.source_label, "request_id": ctx.request_id},
    )
    return UpdatePersonOutput(
        person_id=person.id,
        etag=person.etag,
        changed_fields=changed,
        status="applied",
        event_id=event_id,
    )


async def archive_person(ctx: MCPContext, args: BaseModel) -> ArchivePersonOutput:
    require_role(ctx, "MANAGER")
    require_scopes(ctx, ("person:archive",))
    data = ArchivePersonInput.model_validate(args)
    person = await load_person(ctx, data.person_id)
    archived_at = now_utc()
    person.merge_status = MergeStatus.archived
    person.etag = str(uuid.uuid4())
    await ctx.db.execute(
        sa.update(PersonTenantMembership)
        .where(
            PersonTenantMembership.person_id == person.id,
            PersonTenantMembership.tenant_id == ctx.tenant_id,
        )
        .values(visibility="archived")
    )
    await ctx.db.flush()
    event_id = await emit_action_event(
        ctx,
        event_type="person.archive",
        aggregate_type="person",
        aggregate_id=person.id,
        payload_before=None,
        payload_after={"reason": data.reason, "reason_note": data.reason_note},
        confidence=data.confidence,
    )
    return ArchivePersonOutput(
        person_id=person.id, status="applied", archived_at=archived_at, event_id=event_id
    )


async def delete_person(ctx: MCPContext, args: BaseModel) -> DeletePersonOutput:
    require_role(ctx, "ADMIN")
    require_scopes(ctx, ("person:delete",))
    data = DeletePersonInput.model_validate(args)
    if data.confirmation_phrase != "DELETE THIS PERSON PERMANENTLY":
        raise ToolError(CONFIRMATION_PHRASE_MISMATCH, "confirmation phrase mismatch")
    person = await load_person(ctx, data.person_id)
    if person.legal_hold:
        raise ToolError(DEPENDENCY_VIOLATION, "person is under legal hold")
    if person.merge_status != MergeStatus.archived:
        raise ToolError(DEPENDENCY_VIOLATION, "delete_person requires an archived person first")
    deleted_at = now_utc()
    # Count what we actually remove so cascade_summary reports the TRUTH
    # (it was hardcoded to zeros). rowcount is reliable for these DELETEs.
    emails_res = await ctx.db.execute(sa.delete(Email).where(Email.person_id == person.id))
    phones_res = await ctx.db.execute(sa.delete(Phone).where(Phone.person_id == person.id))
    memberships_res = await ctx.db.execute(
        sa.delete(PersonTenantMembership).where(PersonTenantMembership.person_id == person.id)
    )
    # dedup_pair_candidates.person_a_id / person_b_id are FKs to persons.id with
    # NO ondelete (RESTRICT) — a pending dedup candidate makes the person delete
    # ERROR. Clear them first, or this tool throws on any contact that has one.
    candidates_res = await ctx.db.execute(
        sa.delete(MergeCandidate).where(
            sa.or_(
                MergeCandidate.person_a_id == person.id,
                MergeCandidate.person_b_id == person.id,
            )
        )
    )
    # NOTE: ondelete=CASCADE tables (addresses, identifiers, im_handles, urls,
    # photos, person_org_role, relations, aliases, voice_consent/fingerprint) are
    # cleaned by the DB on the person delete below. The no-FK orphan tables
    # (facts.subject_id, notes.target_id, merge_history, field_provenance) and the
    # external stores (Garage bytes, Qdrant vectors, FalkorDB nodes) are NOT
    # purged here — that full Art.17 erasure lands with the dormant compliance
    # engine (services/compliance_erasure.py). This tool stays honest about what
    # it does: the cascade_summary below reflects ONLY the rows it removed.
    await ctx.db.delete(person)
    await ctx.db.flush()
    event_id = await emit_action_event(
        ctx,
        event_type="person.delete",
        aggregate_type="person",
        aggregate_id=data.person_id,
        payload_before={"person_id": str(data.person_id)},
        payload_after={
            "reason": data.reason,
            "retain_anonymized_audit": data.retain_anonymized_audit,
        },
        status="applied",
    )
    return DeletePersonOutput(
        person_id=data.person_id,
        deleted_at=deleted_at,
        event_id=event_id,
        undo_until=None,  # immediate hard delete — there is no undo window
        status="applied",
        cascade_summary={
            "emails": emails_res.rowcount or 0,
            "phones": phones_res.rowcount or 0,
            "memberships": memberships_res.rowcount or 0,
            "merge_candidates": candidates_res.rowcount or 0,
        },
    )


async def _has_open_possible_same(ctx: MCPContext, left: uuid.UUID, right: uuid.UUID) -> bool:
    row = await ctx.audit_db.execute(
        sa.text(
            """
            SELECT 1
            FROM action_event
            WHERE tenant_id = CAST(:tenant AS uuid)
              AND event_type = 'person.possible_same_person'
              AND status = 'proposed'
              AND payload->'after'->>'person_a_id' IN (:a, :b)
              AND payload->'after'->>'person_b_id' IN (:a, :b)
            LIMIT 1
            """
        ),
        {"tenant": str(ctx.tenant_id), "a": str(left), "b": str(right)},
    )
    return row.first() is not None


async def _opposite_identifier_ids(ctx: MCPContext, person: Person) -> list[uuid.UUID]:
    addresses = (
        await ctx.db.scalars(select(Email.address).where(Email.person_id == person.id))
    ).all()
    phones = (await ctx.db.scalars(select(Phone.e164).where(Phone.person_id == person.id))).all()
    identifiers = [
        IdentifierInput(namespace="email", value=address) for address in addresses if address
    ]
    identifiers.extend(
        IdentifierInput(namespace="phone", value=phone) for phone in phones if phone
    )
    if not identifiers:
        return []
    matches = await _find_by_identifier(ctx, identifiers)
    found: list[uuid.UUID] = []
    for other, _matched in matches:
        if other.id == person.id or other.merge_status == MergeStatus.merged_into:
            continue
        if categories_conflict(person.category, other.category):
            found.append(other.id)
    return found


async def _opposite_name_ids(ctx: MCPContext, person: Person) -> list[uuid.UUID]:
    normalized_name = normalize_display_name(person.display_name)
    if not normalized_name:
        return []
    stored_name = func.lower(
        func.regexp_replace(func.btrim(Person.display_name), r"\s+", " ", "g")
    )
    rows = await ctx.db.scalars(
        select(Person.id).where(
            Person.canonical_owner_tenant_id == ctx.tenant_id,
            Person.id != person.id,
            Person.category != person.category,
            Person.merge_status != MergeStatus.merged_into,
            stored_name == normalized_name,
        )
    )
    return list(rows.all())


async def _flag_cross_category_collisions(
    ctx: MCPContext,
    person: Person,
    *,
    include_names: bool,
    also: list[Person] | None = None,
) -> None:
    """Link and review opposite-category matches. Never writes the other row."""
    other_ids: list[uuid.UUID] = []
    for other in also or []:
        if other.id == person.id or other.merge_status == MergeStatus.merged_into:
            continue
        if categories_conflict(person.category, other.category):
            other_ids.append(other.id)
    other_ids.extend(await _opposite_identifier_ids(ctx, person))
    if include_names:
        other_ids.extend(await _opposite_name_ids(ctx, person))
    seen: set[uuid.UUID] = set()
    for other_id in other_ids:
        if other_id in seen or other_id == person.id:
            continue
        seen.add(other_id)
        await link_suspected_same_as(
            ctx.db, tenant_id=ctx.tenant_id, left_id=person.id, right_id=other_id
        )
        if await _has_open_possible_same(ctx, person.id, other_id):
            continue
        await emit_action_event(
            ctx,
            event_type=POSSIBLE_SAME_PERSON_EVENT,
            aggregate_type="person",
            aggregate_id=person.id,
            affected_ids=[other_id],
            payload_before=None,
            payload_after={
                "person_a_id": str(person.id),
                "person_b_id": str(other_id),
                "marker": "suspected_same_as",
                "reason": "possible same person",
            },
            status="proposed",
            confidence=0.5,
            rationale="Cross-category identity collision; the records were not merged.",
        )


def _apply_list_filters(
    stmt: Select[tuple[Person]], ctx: MCPContext, data: ListPeopleInput
) -> Select[tuple[Person]]:
    stmt = stmt.where(Person.canonical_owner_tenant_id == ctx.tenant_id)
    if not data.include_archived:
        stmt = stmt.where(Person.merge_status != MergeStatus.archived)
    if data.current_org_id:
        stmt = stmt.where(Person.current_org_id == data.current_org_id)
    if data.relationship_temperature_any:
        stmt = stmt.where(
            Person.relationship_temperature.in_(
                [TemperatureState(v) for v in data.relationship_temperature_any]
            )
        )
    if data.has_email is True:
        stmt = stmt.where(sa.exists(select(Email.id).where(Email.person_id == Person.id)))
    if data.has_email is False:
        stmt = stmt.where(~sa.exists(select(Email.id).where(Email.person_id == Person.id)))
    if data.has_email_domain:
        stmt = stmt.where(
            sa.exists(
                select(Email.id).where(
                    Email.person_id == Person.id, Email.address.ilike(f"%@{data.has_email_domain}")
                )
            )
        )
    if data.tags_any:
        stmt = stmt.where(
            sa.exists(
                select(PersonTenantMembership.person_id).where(
                    PersonTenantMembership.person_id == Person.id,
                    PersonTenantMembership.tenant_id == ctx.tenant_id,
                    PersonTenantMembership.tags.overlap(data.tags_any),
                )
            )
        )
    if data.tags_all:
        stmt = stmt.where(
            sa.exists(
                select(PersonTenantMembership.person_id).where(
                    PersonTenantMembership.person_id == Person.id,
                    PersonTenantMembership.tenant_id == ctx.tenant_id,
                    PersonTenantMembership.tags.contains(data.tags_all),
                )
            )
        )
    resolved = _resolved_read_category(ctx, data.category)
    if resolved is not None:
        stmt = stmt.where(Person.category == resolved)
    return stmt


async def _current_org_names(ctx: MCPContext, people: list[Person]) -> dict[uuid.UUID, str]:
    """One query per page; never reveal a foreign tenant's organization name."""
    ids = {p.current_org_id for p in people if p.current_org_id is not None}
    if not ids:
        return {}
    rows = await ctx.db.execute(
        select(Organization.id, Organization.display_name).where(
            Organization.id.in_(ids),
            Organization.canonical_owner_tenant_id == ctx.tenant_id,
        )
    )
    return dict(rows.all())


async def list_people(ctx: MCPContext, args: BaseModel) -> ListPeopleOutput:
    require_role(ctx, "CLIENT")
    require_scopes(ctx, ("person:read",))
    data = ListPeopleInput.model_validate(args)
    if not any(
        [
            data.tags_any,
            data.tags_all,
            data.current_org_id,
            data.has_email is not None,
            data.has_email_domain,
            data.relationship_temperature_any,
        ]
    ):
        raise ToolError(
            NO_FILTER_PROVIDED,
            "list_people requires at least one narrowing filter",
            hint="use search_people for free-text",
        )
    stmt = _apply_list_filters(select(Person), ctx, data)
    order_col = Person.display_name if data.sort == "display_name" else Person.created_at
    stmt = stmt.order_by(order_col.desc() if data.sort_order == "desc" else order_col.asc()).limit(
        data.limit
    )
    result = await ctx.db.execute(stmt)
    people = result.scalars().all()
    org_names = await _current_org_names(ctx, people)
    items = [
        person_summary(person, await primary_email_for(ctx, person.id),
                       current_org_name=org_names.get(person.current_org_id))
        for person in people
    ]
    return ListPeopleOutput(items=items, count=len(items), next_cursor=None)


async def search_people(ctx: MCPContext, args: BaseModel) -> SearchPeopleOutput:
    require_role(ctx, "CLIENT")
    require_scopes(ctx, ("person:read",))
    data = SearchPeopleInput.model_validate(args)
    stmt = _apply_list_filters(select(Person), ctx, data)
    if data.query:
        q = f"%{data.query}%"
        stmt = stmt.where(
            or_(
                Person.display_name.ilike(q),
                Person.given_name.ilike(q),
                Person.family_name.ilike(q),
                Person.bio.ilike(q),
                Person.headline.ilike(q),
            )
        )
    total = await ctx.db.scalar(select(func.count()).select_from(stmt.subquery()))
    # Offset pagination via the cursor (a stringified offset). search_people was
    # previously single-page (next_cursor always None), so the directory could
    # only ever show one page; this lets the UI walk the whole tenant A→Z.
    offset = 0
    if data.cursor:
        try:
            offset = max(0, int(data.cursor))
        except (TypeError, ValueError):
            offset = 0
    stmt = stmt.order_by(Person.display_name.asc()).offset(offset).limit(data.limit)
    result = await ctx.db.execute(stmt)
    rows = result.scalars().all()
    # Batch-load this page's relationship categories (the owner's per-tenant view)
    # in one query, so the directory can show + edit them without an N+1.
    cat_map: dict[uuid.UUID, str | None] = {}
    if rows:
        membership_rows = await ctx.db.execute(
            select(PersonTenantMembership.person_id, PersonTenantMembership.custom_attrs).where(
                PersonTenantMembership.tenant_id == ctx.tenant_id,
                PersonTenantMembership.person_id.in_([p.id for p in rows]),
            )
        )
        cat_map = {pid: (attrs or {}).get("relationship_category") for pid, attrs in membership_rows}
    org_names = await _current_org_names(ctx, rows)
    items = [
        SearchResult(
            **person_summary(person, await primary_email_for(ctx, person.id),
                             current_org_name=org_names.get(person.current_org_id)).model_dump(),
            match_score=1.0,
            match_snippets=[],
            relationship_category=cat_map.get(person.id),
        )
        for person in rows
    ]
    next_offset = offset + len(rows)
    next_cursor = str(next_offset) if total and next_offset < int(total) else None
    return SearchPeopleOutput(
        items=items, count=len(items), total_count=int(total or 0), next_cursor=next_cursor
    )


async def find_person_by_identifier(
    ctx: MCPContext, args: BaseModel
) -> FindPersonByIdentifierOutput:
    require_role(ctx, "CLIENT")
    require_scopes(ctx, ("person:read",))
    data = FindPersonByIdentifierInput.model_validate(args)
    resolved = _resolved_read_category(ctx, data.category)
    matches = await _find_by_identifier(ctx, data.identifiers)
    if resolved is not None:
        matches = [(person, found) for person, found in matches if _same_category(person, resolved)]
    if data.match_mode == "all_must_match":
        needed = {(i.namespace.lower(), i.value.lower()) for i in data.identifiers}
        matches = [
            (person, found)
            for person, found in matches
            if needed <= {(m.namespace, m.value.lower()) for m in found}
        ]
    if len(matches) > 1:
        raise ToolError(
            AMBIGUOUS_MATCH,
            "identifier matched multiple people",
            retryable=False,
            hint="use suggest_merge to resolve",
        )
    org_names = await _current_org_names(ctx, [person for person, _found in matches])
    items = [
        IdentifierMatchOutput(
            **person_summary(
                person,
                await primary_email_for(ctx, person.id),
                current_org_name=org_names.get(person.current_org_id),
            ).model_dump(),
            matched_on=found,
        )
        for person, found in matches
    ]
    return FindPersonByIdentifierOutput(matches=items, ambiguous=False)


def _identity_match(
    query: str,
    *,
    display_name: str,
    primary_email: str | None,
) -> tuple[float, str]:
    """Return an explicit lexical confidence and its observable basis.

    This is deliberately not a probabilistic identity assertion. It is a
    deterministic UI ranking signal over name/email only; no embeddings,
    voiceprints, biography, or inferred attributes participate.
    """

    needle = query.casefold()
    name = (display_name or "").strip().casefold()
    email = (primary_email or "").strip().casefold()
    if email and email == needle:
        return 1.0, "exact_email"
    if name and name == needle:
        return 0.95, "exact_name"
    if email and email.startswith(needle):
        return 0.90, "email_prefix"
    if name and name.startswith(needle):
        return 0.85, "name_prefix"
    if email and needle in email:
        return 0.75, "email_contains"
    return 0.70, "name_contains"


async def search_people_for_identity_link(
    ctx: MCPContext, args: BaseModel
) -> IdentityLinkSearchOutput:
    """Workspace-bound, response-minimized person search for manual linking."""

    require_role(ctx, "CLIENT")
    require_scopes(ctx, ("person:read",))
    data = IdentityLinkSearchInput.model_validate(args)
    category = read_category_filter(ctx)
    query = data.query.strip()
    normalized = query.casefold()
    escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    contains = f"%{escaped}%"
    prefix = f"{escaped}%"
    primary_email = (
        select(Email.address)
        .where(Email.person_id == Person.id)
        .order_by(Email.is_primary.desc(), Email.created_at.asc())
        .limit(1)
        .correlate(Person)
        .scalar_subquery()
    )
    normalized_name = func.lower(Person.display_name)
    normalized_email = func.lower(primary_email)
    match_priority = sa.case(
        (normalized_email == normalized, 0),
        (normalized_name == normalized, 1),
        (normalized_email.like(prefix, escape="\\"), 2),
        (normalized_name.like(prefix, escape="\\"), 3),
        else_=4,
    )
    rows = (
        await ctx.db.execute(
            select(Person, primary_email.label("primary_email"))
            .where(
                Person.canonical_owner_tenant_id == ctx.tenant_id,
                Person.merge_status == MergeStatus.canonical,
                *([Person.category == category] if category is not None else []),
                or_(
                    normalized_name.like(contains, escape="\\"),
                    normalized_email.like(contains, escape="\\"),
                ),
            )
            .order_by(
                match_priority.asc(),
                normalized_name.asc(),
                Person.id.asc(),
            )
            .limit(100)
        )
    ).all()

    ranked: list[IdentityLinkSearchResult] = []
    for person, email in rows:
        confidence, basis = _identity_match(
            query,
            display_name=person.display_name,
            primary_email=email,
        )
        ranked.append(
            IdentityLinkSearchResult(
                person_id=person.id,
                display_name=person.display_name,
                primary_email=email,
                match_confidence=confidence,
                match_basis=cast(Any, basis),
            )
        )
    ranked.sort(
        key=lambda item: (
            -item.match_confidence,
            item.display_name.casefold(),
            str(item.person_id),
        )
    )
    items = ranked[: data.limit]
    top_score = items[0].match_confidence if items else None
    ambiguous = bool(
        top_score is not None
        and sum(1 for item in items if item.match_confidence == top_score) > 1
    )
    return IdentityLinkSearchOutput(
        items=items,
        count=len(items),
        ambiguous=ambiguous,
    )


async def resolve_person_id(
    ctx: MCPContext, args: BaseModel
) -> ResolvePersonIdOutput:
    """Resolve a possibly stale merged person id to its live canonical id.

    Every hop is explicitly tenant-filtered in addition to the transaction RLS
    binding. Reverse aliases are returned so Meeting-Ops can match historical
    participant links after Contact-Ops merges without copying person data.
    """

    require_role(ctx, "CLIENT")
    require_scopes(ctx, ("person:read",))
    data = ResolvePersonIdInput.model_validate(args)
    requested = data.person_id
    current = requested
    visited: set[uuid.UUID] = set()

    for _ in range(32):
        if current in visited:
            return ResolvePersonIdOutput(
                requested_person_id=requested,
                status="not_linkable",
            )
        visited.add(current)
        person = await ctx.db.scalar(
            select(Person).where(
                Person.id == current,
                Person.canonical_owner_tenant_id == ctx.tenant_id,
            )
        )
        if person is None:
            return ResolvePersonIdOutput(
                requested_person_id=requested,
                status="not_found",
            )
        if person.merge_status == MergeStatus.canonical:
            canonical = person.id
            break
        if (
            person.merge_status != MergeStatus.merged_into
            or person.merged_into_id is None
        ):
            return ResolvePersonIdOutput(
                requested_person_id=requested,
                status="not_linkable",
            )
        current = person.merged_into_id
    else:
        return ResolvePersonIdOutput(
            requested_person_id=requested,
            status="not_linkable",
        )

    # Walk reverse merge links with an explicit tenant predicate on *every*
    # hop. Besides preserving the RLS boundary, this remains testable on the
    # SQLite contract fixture without weakening the production Postgres query.
    alias_ids: list[uuid.UUID] = []
    seen = {canonical}
    frontier = [canonical]
    for _ in range(32):
        if not frontier:
            break
        rows = (
            await ctx.db.scalars(
                select(Person.id).where(
                    Person.canonical_owner_tenant_id == ctx.tenant_id,
                    Person.merge_status == MergeStatus.merged_into,
                    Person.merged_into_id.in_(frontier),
                )
            )
        ).all()
        frontier = [person_id for person_id in rows if person_id not in seen]
        seen.update(frontier)
        alias_ids.extend(frontier)
    alias_ids.sort(key=str)
    return ResolvePersonIdOutput(
        requested_person_id=requested,
        canonical_person_id=canonical,
        alias_ids=alias_ids,
        status="canonical" if requested == canonical else "redirected",
    )


async def bulk_upsert_people(ctx: MCPContext, args: BaseModel) -> BulkUpsertPeopleOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("person:write", "person:bulk"))
    data = BulkUpsertPeopleInput.model_validate(args)
    cached = await check_or_register(
        ctx,
        idempotency_key=str(data.idempotency_key) if data.idempotency_key else None,
        tool_name="bulk_upsert_people",
        stable_args_hash=stable_hash(data),
    )
    if cached is not None:
        return BulkUpsertPeopleOutput.model_validate(cached)
    results: list[BulkResult] = []
    created = updated = noop = errors = 0
    for index, item in enumerate(data.people):
        try:
            item_output = await upsert_person(ctx, item)
            created += int(item_output.action == "created")
            updated += int(item_output.action == "updated")
            noop += int(item_output.action == "noop")
            results.append(
                BulkResult(index=index, action=item_output.action, person_id=item_output.person_id)
            )
        except ToolError as exc:
            errors += 1
            results.append(
                BulkResult(
                    index=index, action="error", error_code=exc.code, error_message=exc.message
                )
            )
    batch_event_id = await emit_action_event(
        ctx,
        event_type="person.bulk_upsert",
        aggregate_type="person",
        aggregate_id=uuid.uuid4(),
        payload_before=None,
        payload_after={"count": len(results)},
    )
    batch_output = BulkUpsertPeopleOutput(
        created=created,
        updated=updated,
        noop=noop,
        errors=errors,
        results=results,
        batch_event_id=batch_event_id,
    )
    if data.idempotency_key:
        await store_result(ctx, str(data.idempotency_key), batch_output.model_dump(mode="json"))
    return batch_output


async def bulk_archive_people(ctx: MCPContext, args: BaseModel) -> BulkArchivePeopleOutput:
    require_role(ctx, "MANAGER")
    require_scopes(ctx, ("person:archive", "person:bulk"))
    data = BulkArchivePeopleInput.model_validate(args)
    results: list[BulkResult] = []
    archived = already = errors = 0
    for index, person_id in enumerate(data.person_ids):
        try:
            person = await load_person(ctx, person_id)
            if person.merge_status == MergeStatus.archived:
                already += 1
                results.append(
                    BulkResult(index=index, action="already_archived", person_id=person_id)
                )
                continue
            output = await archive_person(
                ctx,
                ArchivePersonInput(
                    person_id=person_id,
                    reason=data.reason,
                    reason_note=data.reason_note,
                    confidence=data.confidence,
                ),
            )
            archived += 1
            results.append(BulkResult(index=index, action="archived", person_id=output.person_id))
        except ToolError as exc:
            errors += 1
            results.append(
                BulkResult(index=index, action="error", person_id=person_id, error_code=exc.code)
            )
    batch_event_id = await emit_action_event(
        ctx,
        event_type="person.bulk_archive",
        aggregate_type="person",
        aggregate_id=uuid.uuid4(),
        payload_before=None,
        payload_after={"count": len(results)},
    )
    return BulkArchivePeopleOutput(
        archived=archived,
        already_archived=already,
        errors=errors,
        results=results,
        batch_event_id=batch_event_id,
    )


def register_people_tools() -> None:
    base = {"destructiveHint": False, "openWorldHint": False}
    register(
        name="create_person",
        description="Create a brand-new person in the caller tenant, optionally attaching an organization and role. Use only when the person is known to be new; STAFF with person:write required.",
        input_model=CreatePersonInput,
        output_model=CreatePersonOutput,
        handler=create_person,
        required_role="STAFF",
        required_scopes=("person:write",),
        annotations={**base, "readOnlyHint": False, "idempotentHint": False},
        idempotency="idempotency-key",
    )
    register(
        name="upsert_person",
        description="Create or patch a person by natural identifier, merging contact points and tags and optionally attaching an organization and role. Use for ingestion and uncertain existence checks; STAFF with person:write required.",
        input_model=UpsertPersonInput,
        output_model=UpsertPersonOutput,
        handler=upsert_person,
        required_role="STAFF",
        required_scopes=("person:write",),
        annotations={**base, "readOnlyHint": False, "idempotentHint": True},
        idempotency="natural-key",
    )
    register(
        name="get_person",
        description=(
            "Fetch one visible person by system ID with optional expansions. "
            "Contact-point arrays are returned only when named in include "
            "(emails, phones, identifiers, URLs, or IM handles); person:read "
            "is the only scope required. Read-only; CLIENT with person:read required."
        ),
        input_model=GetPersonInput,
        output_model=GetPersonOutput,
        handler=get_person,
        required_role="CLIENT",
        required_scopes=("person:read",),
        annotations={**base, "readOnlyHint": True, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="update_person",
        description="Patch editable person fields with etag concurrency. Use for single-record edits; STAFF with person:write required.",
        input_model=UpdatePersonInput,
        output_model=UpdatePersonOutput,
        handler=update_person,
        required_role="STAFF",
        required_scopes=("person:write",),
        annotations={**base, "readOnlyHint": False, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="set_relationship_category",
        description=(
            "Set the OWNER's relationship to a contact (friend, coworker, family, "
            "client, …) — a per-tenant personal label, not a shared fact. Empty "
            "category clears it. STAFF with person:write required."
        ),
        input_model=SetRelationshipCategoryInput,
        output_model=SetRelationshipCategoryOutput,
        handler=set_relationship_category,
        required_role="STAFF",
        required_scopes=("person:write",),
        annotations={**base, "readOnlyHint": False, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="archive_person",
        description="Soft-archive a person while retaining audit and relationship history. MANAGER with person:archive required.",
        input_model=ArchivePersonInput,
        output_model=ArchivePersonOutput,
        handler=archive_person,
        required_role="MANAGER",
        required_scopes=("person:archive",),
        annotations={**base, "readOnlyHint": False, "idempotentHint": True},
        idempotency="natural-key",
    )
    register(
        name="delete_person",
        description="Glass-break hard-delete for archived people only. Requires ADMIN, person:delete, and exact confirmation phrase.",
        input_model=DeletePersonInput,
        output_model=DeletePersonOutput,
        handler=delete_person,
        required_role="ADMIN",
        required_scopes=("person:delete",),
        annotations={
            **base,
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
        },
        idempotency="natural-key",
    )
    register(
        name="list_people",
        description="Filtered person listing for known narrow criteria. Refuses unfiltered tenant dumps; CLIENT with person:read required.",
        input_model=ListPeopleInput,
        output_model=ListPeopleOutput,
        handler=list_people,
        required_role="CLIENT",
        required_scopes=("person:read",),
        annotations={**base, "readOnlyHint": True, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="search_people",
        description="Free-text and structured person search. Uses lexical matching in Phase 1 with vector hook preserved; CLIENT with person:read required.",
        input_model=SearchPeopleInput,
        output_model=SearchPeopleOutput,
        handler=search_people,
        required_role="CLIENT",
        required_scopes=("person:read",),
        annotations={**base, "readOnlyHint": True, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="find_person_by_identifier",
        description="Exact lookup by email, phone, or future namespaced identifiers. Returns AMBIGUOUS_MATCH when multiple people match.",
        input_model=FindPersonByIdentifierInput,
        output_model=FindPersonByIdentifierOutput,
        handler=find_person_by_identifier,
        required_role="CLIENT",
        required_scopes=("person:read",),
        annotations={**base, "readOnlyHint": True, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="search_people_for_identity_link",
        description=(
            "Minimal lexical name/email search for manual cross-app identity "
            "linking. Returns explicit confidence+basis and no biometric or "
            "embedding fields; CLIENT with person:read required."
        ),
        input_model=IdentityLinkSearchInput,
        output_model=IdentityLinkSearchOutput,
        handler=search_people_for_identity_link,
        required_role="CLIENT",
        required_scopes=("person:read",),
        annotations={**base, "readOnlyHint": True, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="resolve_person_id",
        description=(
            "Resolve a stale merged Contact-Ops person id to the current "
            "workspace-bound canonical id and historical alias ids."
        ),
        input_model=ResolvePersonIdInput,
        output_model=ResolvePersonIdOutput,
        handler=resolve_person_id,
        required_role="CLIENT",
        required_scopes=("person:read",),
        annotations={**base, "readOnlyHint": True, "idempotentHint": True},
        idempotency="none",
    )
    register(
        name="bulk_upsert_people",
        description="Upsert up to 50 people with per-item outcomes and a batch audit event. STAFF with person:write and person:bulk required.",
        input_model=BulkUpsertPeopleInput,
        output_model=BulkUpsertPeopleOutput,
        handler=bulk_upsert_people,
        required_role="STAFF",
        required_scopes=("person:write", "person:bulk"),
        annotations={**base, "readOnlyHint": False, "idempotentHint": True},
        idempotency="idempotency-key",
    )
    register(
        name="bulk_archive_people",
        description="Archive up to 50 people with per-item outcomes and a batch audit event. MANAGER with archive and bulk scopes required.",
        input_model=BulkArchivePeopleInput,
        output_model=BulkArchivePeopleOutput,
        handler=bulk_archive_people,
        required_role="MANAGER",
        required_scopes=("person:archive", "person:bulk"),
        annotations={**base, "readOnlyHint": False, "idempotentHint": True},
        idempotency="idempotency-key",
    )
