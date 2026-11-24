# Changelog

## Unreleased

### Security: breaking changes for API clients

- **Personal access tokens minted with no scopes are now read-only**
  (CNT-SEC-3, CNT59-R2-2). A PAT whose `scopes` list is empty used to
  inherit 20 broad scopes, including `pat:write`, `carddav:admin`,
  `dedup:apply` and `proposal:auto-apply`. It now inherits only read
  scopes, so any write it attempts is refused with `INSUFFICIENT_SCOPE`.
  The first refused write per PAT logs one WARN line,
  `empty_scope_pat_write_refused`, with the PAT id prefix and the owner id
  (never the token).
  To restore write access, re-mint the PAT with an explicit scopes list,
  then revoke the old one:
  1. `issue_personal_access_token` with
     `{"display_name": "...", "scopes": ["person:read", "person:write", ...]}`.
     The scopes must be a subset of your own (CNT-SEC-2); only an ADMIN may
     put `pat:write` on a PAT.
  2. Replace the token in the client.
  3. `revoke_personal_access_token` with the old `pat_id`.
- **A PAT is re-checked against its owner at every use** (CNT59-R2-1). The
  owner must still be an active member of the PAT's tenant (else 401), the
  PAT acts with the owner's current role capped at STAFF, and a demoted
  owner's PATs lose the scopes the new role does not carry (admin-only
  scopes for manager or member, everything but `*:read` for viewer).
- **`confirm_voice_upload` now requires a voice consent token** (CNT-SEC-4,
  CNT59-R2-3). It indexes speaker embeddings into the same Qdrant
  collection as `enroll_voice`, so it now enforces the same biometric
  consent gate: the caller needs the `consent:write` scope (alongside
  `media:write` and `voice:write`) and must pass `consent_token`, a token
  from `record_consent` for the sample's person. The token is single-use
  (its jti is claimed on success; a replay is refused with
  `CONSENT_TOKEN_INVALID`), must reference an active, unrevoked consent at
  the current consent text version, and a sample with no person is
  refused. A call without a token is rejected before anything is indexed.
  Clients that call `confirm_voice_upload` must call `record_consent`
  first and pass the returned `consent_token`.
