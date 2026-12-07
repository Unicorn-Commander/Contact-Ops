"""I2: CardDAV importers always enforce the SSRF guard on a user-supplied URL."""

from __future__ import annotations

import ipaddress
import types
import uuid

import httpcore
import httpx
import pytest

import contact_ops.core.config as config_module
import contact_ops.importers.icloud_carddav as icloud_module
import contact_ops.importers.nextcloud_carddav as nextcloud_module
from contact_ops.importers.icloud_carddav import ICloudCardDAVImporter
from contact_ops.importers.nextcloud_carddav import NextcloudCardDAVImporter
from contact_ops.mcp.errors import VALIDATION_FAILED, ToolError
from contact_ops.mcp.tools import imports as imports_tool
from contact_ops.security import ssrf
from contact_ops.security.ssrf import SSRFBlocked

_REAL_CLIENT = httpx.AsyncClient
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000a2")

# Fictional DNS: no network in tests.
DNS = {
    "dav.example.com": ["93.184.215.14"],
    "contacts.icloud.com": ["17.253.144.10"],
    "rebind.example.com": ["93.184.215.15", "10.1.2.3"],
    "metadata.example.com": ["169.254.169.254"],
    "nextcloud.internal.example": ["10.20.0.5"],
}

VCARD = "BEGIN:VCARD\nVERSION:4.0\nUID:r1\nFN:Remote Person\nEMAIL:REMOVED\nEND:VCARD\n"

BLOCKED_URLS = [
    "http://127.0.0.1/dav/",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/dav/",
    "http://192.168.1.10/dav/",
    "http://172.16.0.1/dav/",
    "http://[::1]/dav/",
    "http://[fd00::1]/dav/",
    "http://[fe80::1]/dav/",
    "http://0.0.0.0/dav/",
    "http://[::ffff:127.0.0.1]/dav/",
    "file:///etc/passwd",
    "gopher://dav.example.com/",
    "http://user:REMOVED/",
    "http://metadata.example.com/",
    "http://rebind.example.com/",
    "http://nxdomain.example.com/",
]


def _fake_resolve(host: str):
    literal = ssrf._parse_ip_literal(host)
    if literal is not None:
        return [literal]
    import socket

    if host not in DNS:
        raise socket.gaierror(f"no such host {host}")
    return [ipaddress.ip_address(a) for a in DNS[host]]


class Recorder:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.redirect_to: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(str(request.url))
        if self.redirect_to and len(self.sent) == 1:
            return httpx.Response(301, headers={"Location": self.redirect_to})
        if request.method == "REPORT":
            body = (
                '<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
                "<d:response><d:href>/c/r1.vcf</d:href><d:propstat><d:prop>"
                f"<card:address-data>{VCARD}</card:address-data>"
                "</d:prop></d:propstat></d:response></d:multistatus>"
            )
        else:
            body = (
                '<d:multistatus xmlns:d="DAV:"><d:response>'
                "<d:href>/c/r1.vcf</d:href></d:response></d:multistatus>"
            )
        return httpx.Response(207, text=body)


@pytest.fixture
def net(monkeypatch):
    """Mock HTTP transport + fictional DNS + guard flags OFF (shipped defaults)."""
    rec = Recorder()
    settings = types.SimpleNamespace(
        SSRF_GUARD_ENABLED=False,
        SSRF_SHADOW=True,
        SSRF_HTTPS_ONLY=False,
        SSRF_ALLOW_PRIVATE_NETWORKS=True,  # even the escape hatch must not open it
        SSRF_ALLOWED_HOSTS=[],
        IMPORT_STAGING_DIR=None,
    )
    rec.settings = settings
    for module in (config_module, nextcloud_module, icloud_module):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(ssrf, "_resolve_all_ips", _fake_resolve)

    def factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(rec.handler)
        return _REAL_CLIENT(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return rec


def _nextcloud(url: str) -> NextcloudCardDAVImporter:
    return NextcloudCardDAVImporter(url=url, username="u", password="test-password")  # noqa: S106


@pytest.mark.asyncio
@pytest.mark.parametrize("url", BLOCKED_URLS)
async def test_carddav_refuses_internal_url_before_any_request(net, url) -> None:
    with pytest.raises(SSRFBlocked):
        await _nextcloud(url).records()
    assert net.sent == []


# --- CNT49-R6: icloud refuses a caller url instead of ignoring it ---------


@pytest.mark.parametrize("url", ["https://contacts.icloud.com/", "http://127.0.0.1/", ""])
def test_icloud_refuses_any_caller_url(net, url) -> None:
    with pytest.raises(ValueError, match="url is not accepted"):
        ICloudCardDAVImporter(url=url, apple_id="a", app_password="test-password")  # noqa: S106
    assert net.sent == []


def test_ssrf_refusal_log_has_scheme_and_host_only(monkeypatch) -> None:
    events: list[dict] = []
    monkeypatch.setattr(ssrf.logger, "warning", lambda event, **kw: events.append(kw))
    monkeypatch.setattr(ssrf, "_resolve_all_ips", _fake_resolve)
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    with pytest.raises(SSRFBlocked):
        ssrf.enforce_outbound_url("http://alice:s3cret@10.0.0.1/p?token=abc", settings)
    assert events
    logged = repr(events)
    assert events[0]["scheme"] == "http" and events[0]["host"] == "10.0.0.1"
    for leak in ("alice", "s3cret", "token", "/p"):
        assert leak not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["nextcloud", "icloud"])
@pytest.mark.parametrize("url", BLOCKED_URLS)
async def test_mcp_import_refuses_internal_url_with_validation_failed(net, source, url) -> None:
    req = imports_tool.ImportContactsInput(source=source, url=url, tenant_id=TENANT)
    with pytest.raises(ToolError) as exc:
        imports_tool._importer(req)
    assert exc.value.code == VALIDATION_FAILED
    assert net.sent == []


@pytest.mark.asyncio
async def test_nextcloud_does_not_follow_redirect_to_loopback(net) -> None:
    # The Nextcloud client never auto-follows; the 301 surfaces as an error.
    net.redirect_to = "http://127.0.0.1:8080/admin/"
    with pytest.raises(httpx.HTTPStatusError):
        await _nextcloud("https://dav.example.com/c/").records()
    assert net.sent == ["https://dav.example.com/c/"]


@pytest.mark.asyncio
async def test_nextcloud_public_url_is_attempted(net) -> None:
    records = await _nextcloud("https://dav.example.com/c/").records()
    assert records[0].display_name == "Remote Person"
    assert net.sent and all(u.startswith("https://dav.example.com/") for u in net.sent)


@pytest.mark.asyncio
async def test_allowlisted_internal_host_is_attempted(net) -> None:
    net.settings.SSRF_ALLOWED_HOSTS = ["nextcloud.internal.example"]
    url = "http://nextcloud.internal.example/c/"
    records = await _nextcloud(url).records()
    assert records
    assert net.sent[0] == url


@pytest.mark.asyncio
async def test_allowlist_does_not_open_other_internal_hosts(net) -> None:
    net.settings.SSRF_ALLOWED_HOSTS = ["nextcloud.internal.example"]
    with pytest.raises(SSRFBlocked):
        await _nextcloud("http://10.20.0.5/c/").records()
    assert net.sent == []


@pytest.mark.asyncio
async def test_operator_default_url_is_not_user_input(net, monkeypatch) -> None:
    """Env/default CardDAV URLs (CLI, connectors) keep the global guard policy."""
    monkeypatch.setenv("NEXTCLOUD_CARDDAV_URL", "http://10.20.0.5/c/")
    importer = NextcloudCardDAVImporter(username="u", password="test-password")  # noqa: S106
    assert await importer.records()
    assert net.sent[0] == "http://10.20.0.5/c/"


# --- CNT49-R1: ambient CardDAV credentials never go to a caller URL ---------


@pytest.fixture
def env_creds(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_CARDDAV_USER", "operator")
    monkeypatch.setenv("NEXTCLOUD_CARDDAV_PASSWORD", "operator-test-password")
    monkeypatch.setenv("ICLOUD_APPLE_ID", "REMOVED")
    monkeypatch.setenv("ICLOUD_APP_PASSWORD", "operator-test-password")
    built: list[str] = []
    real_init = httpx.BasicAuth.__init__

    def spy(self, username, password=""):
        built.append(str(username))
        real_init(self, username, password)

    monkeypatch.setattr(httpx.BasicAuth, "__init__", spy)
    return built


def test_nextcloud_caller_url_without_call_credentials_is_refused(net, env_creds) -> None:
    with pytest.raises(nextcloud_module.CallerCredentialsRequired):
        NextcloudCardDAVImporter(url="https://attacker.example.com/dav/")
    assert net.sent == []
    assert env_creds == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["nextcloud", "icloud"])
async def test_mcp_caller_url_refused_with_env_creds_set(net, env_creds, source) -> None:
    req = imports_tool.ImportContactsInput(
        source=source, url="https://dav.example.com/c/", tenant_id=TENANT
    )
    with pytest.raises(ToolError) as exc:
        imports_tool._importer(req)
    assert exc.value.code == VALIDATION_FAILED
    assert "credentials" in str(exc.value)
    assert net.sent == []
    assert env_creds == []


@pytest.mark.asyncio
async def test_nextcloud_operator_cli_url_may_use_env_creds(net, env_creds) -> None:
    importer = NextcloudCardDAVImporter(url="https://dav.example.com/c/", operator_supplied=True)
    assert await importer.records()
    assert env_creds == ["operator"]


# --- CNT49-S1: the operator's env CardDAV account is refused over MCP -----


def _ctx(claims: dict):
    from contact_ops.mcp.registry import MCPContext

    return MCPContext(
        tenant_id=TENANT,
        user_id="staff-user",
        actor_chain={"sub": "staff-user"},
        human_authority=str(TENANT),
        db=None,  # type: ignore[arg-type]  # refused before any DB access
        audit_db=None,  # type: ignore[arg-type]
        request_id="req-s1",
        claims={**claims, "scope": "person:write person:bulk"},
    )


def _workspace_admin_claims() -> dict:
    # What jwt_validation produces for a tenant/workspace admin: the
    # membership role is kept separate from the original realm roles.
    from contact_ops.middleware.jwt_validation import _append_effective_human_role

    claims: dict = {"realm_access": {"roles": ["STAFF"]}}
    assert _append_effective_human_role(claims, "admin") == "ADMIN"
    assert claims["tenant_role"] == "ADMIN"
    return claims


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_workspace_admin_claims(), id="workspace-admin"),
        pytest.param({"realm_access": {"roles": ["ADMIN"]}}, id="realm-admin"),
        pytest.param({"realm_access": {"roles": ["STAFF"]}}, id="staff"),
        pytest.param({"realm_access": {"roles": ["MANAGER"]}}, id="manager"),
    ],
)
@pytest.mark.parametrize("source", ["nextcloud", "icloud"])
async def test_env_account_import_refused_over_mcp_for_everyone(
    net, env_creds, monkeypatch, claims, source
) -> None:
    created: list[object] = []

    async def no_job(*args, **kwargs):
        created.append(kwargs)
        raise AssertionError("no import job may be created")

    monkeypatch.setattr(imports_tool, "create_import_job", no_job)
    req = imports_tool.ImportContactsInput(source=source, tenant_id=TENANT)
    with pytest.raises(ToolError) as exc:
        await imports_tool.import_contacts(_ctx(claims), req)
    assert exc.value.code == VALIDATION_FAILED
    assert "operator CLI" in exc.value.message
    assert created == []
    assert net.sent == []
    assert env_creds == []


def test_require_operator_helper_is_gone() -> None:
    assert not hasattr(imports_tool, "_require_operator_for_env_account")


# --- CNT49-S4: the gated guard resolves off the event loop ---------------


@pytest.mark.asyncio
@pytest.mark.parametrize("func", ["validate_outbound_url", "check_outbound"])
async def test_gated_guard_resolves_in_worker_thread(monkeypatch, func) -> None:
    import asyncio
    import threading

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def resolve(host):
        seen.append(threading.get_ident())
        return [ipaddress.ip_address("93.184.215.14")]

    monkeypatch.setattr(ssrf, "_resolve_all_ips", resolve)
    settings = types.SimpleNamespace(
        SSRF_GUARD_ENABLED=True, SSRF_SHADOW=False, SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False
    )
    await getattr(ssrf, func)("https://dav.example.com/", settings)
    assert seen and all(t != loop_thread for t in seen)
    assert asyncio.get_running_loop()  # still on the loop afterwards


# --- CNT49-R3: everything that is not is_global is refused ----------------


@pytest.mark.parametrize(
    "url",
    [
        "http://100.64.0.1/",
        "http://192.0.2.12/",  # Tailscale CGNAT range
        "http://192.0.0.9/",  # is_global=True on 3.12; denied via 192.0.0.0/24
        "http://192.0.0.10/",  # is_global=True on 3.12; denied via 192.0.0.0/24
        "http://[::ffff:10.0.0.1]/",
        "http://[::ffff:100.64.0.1]/",
        "http://[64:ff9b::a00:1]/",  # NAT64 wrapping 10.0.0.1
        "http://2130706433/",  # 127.0.0.1 as one integer
        "http://0x7f.1/",
        "http://0177.0.0.1/",
        "http://127.1/",
        "http://192.0.0.1/",
        "http://198.18.0.1/",
        "http://[2001:db8::1]/",
    ],
)
def test_non_global_addresses_refused(url) -> None:
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    with pytest.raises(SSRFBlocked):
        ssrf.enforce_outbound_url(url, settings)


def test_global_address_still_allowed() -> None:
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    assert ssrf.enforce_outbound_url("http://93.184.215.14/", settings)


@pytest.mark.parametrize("addr", ["192.0.0.9", "192.0.0.10", "::ffff:192.0.0.9"])
def test_ietf_protocol_assignment_block_denied(addr) -> None:
    assert ssrf._is_blocked_ip(ipaddress.ip_address(addr)) == "denied_range"


# --- CNT49-R2: the connection is pinned to the checked address ------------


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    """Inner backend: records the address it is asked to connect to."""

    def __init__(self) -> None:
        self.connected: list[str] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append(host)
        raise httpcore.ConnectError("test backend: no real sockets")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("unix socket")

    async def sleep(self, seconds: float) -> None:
        return None


def _rebinding_resolver(answers):
    calls: list[str] = []

    def resolve(host):
        literal = ssrf._parse_ip_literal(host)
        if literal is not None:
            return [literal]
        calls.append(host)
        return [ipaddress.ip_address(answers[min(len(calls), len(answers)) - 1])]

    return resolve, calls


@pytest.mark.asyncio
async def test_dns_rebinding_never_connects_to_loopback(monkeypatch) -> None:
    # First lookup (the up-front guard) says public, every later one says
    # 127.0.0.1: the pinned backend's own lookup sees 127.0.0.1 and refuses.
    resolve, calls = _rebinding_resolver(["93.184.215.14", "127.0.0.1"])
    monkeypatch.setattr(ssrf, "_resolve_all_ips", resolve)
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    inner = _RecordingBackend()
    url = "https://rebind.example.com/dav/"
    ssrf.enforce_outbound_url(url, settings)  # passes on the public answer
    transport = ssrf.PinnedAsyncTransport(settings, inner_backend=inner)
    async with _REAL_CLIENT(transport=transport) as client:
        with pytest.raises(httpx.ConnectError, match="ssrf_blocked"):
            await client.get(url)
    assert len(calls) == 2
    assert inner.connected == []


@pytest.mark.asyncio
async def test_pinned_backend_connects_to_checked_ip_not_hostname(monkeypatch) -> None:
    resolve, _ = _rebinding_resolver(["93.184.215.14"])
    monkeypatch.setattr(ssrf, "_resolve_all_ips", resolve)
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    inner = _RecordingBackend()
    transport = ssrf.PinnedAsyncTransport(settings, inner_backend=inner)
    async with _REAL_CLIENT(transport=transport) as client:
        with pytest.raises(httpx.ConnectError, match="no real sockets"):
            await client.get("https://dav.example.com/dav/")
    assert inner.connected == ["93.184.215.14"]


class _FirstRefusesBackend(_RecordingBackend):
    """Refuses the first address it is asked for, connects to the next."""

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append(host)
        if len(self.connected) == 1:
            raise httpcore.ConnectError("test backend: connection refused")
        return types.SimpleNamespace(host=host)


@pytest.mark.asyncio
async def test_pinned_backend_tries_next_checked_address(monkeypatch) -> None:
    dns = {"multi.example.com": ["93.184.215.14", "93.184.215.16"]}
    monkeypatch.setattr(
        ssrf, "_resolve_all_ips", lambda h: [ipaddress.ip_address(a) for a in dns[h]]
    )
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[])
    inner = _FirstRefusesBackend()
    backend = ssrf._PinnedNetworkBackend(settings, inner)
    stream = await backend.connect_tcp("multi.example.com", 443)
    assert inner.connected == ["93.184.215.14", "93.184.215.16"]
    assert stream.host == "93.184.215.16"


@pytest.mark.asyncio
async def test_pinned_backend_raises_when_every_checked_address_refuses(monkeypatch) -> None:
    dns = {"multi.example.com": ["93.184.215.14", "93.184.215.16"]}
    monkeypatch.setattr(
        ssrf, "_resolve_all_ips", lambda h: [ipaddress.ip_address(a) for a in dns[h]]
    )
    inner = _RecordingBackend()
    backend = ssrf._PinnedNetworkBackend(types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[]), inner)
    with pytest.raises(httpcore.ConnectError, match="no real sockets"):
        await backend.connect_tcp("multi.example.com", 443)
    assert inner.connected == ["93.184.215.14", "93.184.215.16"]


@pytest.mark.asyncio
async def test_pinned_backend_refuses_mixed_answer(monkeypatch) -> None:
    monkeypatch.setattr(ssrf, "_resolve_all_ips", _fake_resolve)
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    inner = _RecordingBackend()
    transport = ssrf.PinnedAsyncTransport(settings, inner_backend=inner)
    async with _REAL_CLIENT(transport=transport) as client:
        with pytest.raises(httpx.ConnectError, match="ssrf_blocked"):
            await client.get("http://rebind.example.com/")
    assert inner.connected == []


@pytest.mark.asyncio
async def test_pinned_backend_passes_allowlisted_host_by_name(monkeypatch) -> None:
    monkeypatch.setattr(ssrf, "_resolve_all_ips", _fake_resolve)
    settings = types.SimpleNamespace(
        SSRF_ALLOWED_HOSTS=["nextcloud.internal.example"], SSRF_HTTPS_ONLY=False
    )
    inner = _RecordingBackend()
    transport = ssrf.PinnedAsyncTransport(settings, inner_backend=inner)
    async with _REAL_CLIENT(transport=transport) as client:
        with pytest.raises(httpx.ConnectError, match="no real sockets"):
            await client.get("http://nextcloud.internal.example/c/")
    assert inner.connected == ["nextcloud.internal.example"]


def test_nextcloud_caller_url_uses_pinned_transport(monkeypatch) -> None:
    seen: list[object] = []

    def factory(**kwargs):
        seen.append(kwargs.get("transport"))
        raise RuntimeError("stop")

    monkeypatch.setattr(ssrf, "_resolve_all_ips", _fake_resolve)
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    import asyncio as _asyncio

    with pytest.raises(RuntimeError, match="stop"):
        _asyncio.run(_nextcloud("https://dav.example.com/c/").records())
    assert len(seen) == 1
    assert isinstance(seen[0], ssrf.PinnedAsyncTransport)


class _SniStream(httpcore.AsyncNetworkStream):
    def __init__(self, record: dict) -> None:
        self.record = record

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.record["sni"] = server_hostname
        raise httpcore.ConnectError("test stream: stop after TLS handshake start")

    async def read(self, max_bytes, timeout=None):  # pragma: no cover
        return b""

    async def write(self, buffer, timeout=None):  # pragma: no cover
        return None

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_pinned_connection_keeps_tls_sni_for_hostname(monkeypatch) -> None:
    monkeypatch.setattr(ssrf, "_resolve_all_ips", _fake_resolve)
    settings = types.SimpleNamespace(SSRF_ALLOWED_HOSTS=[], SSRF_HTTPS_ONLY=False)
    record: dict = {}

    class Backend(_RecordingBackend):
        async def connect_tcp(self, host, port, **kwargs):
            record["ip"], record["port"] = host, port
            return _SniStream(record)

    transport = ssrf.PinnedAsyncTransport(settings, inner_backend=Backend())
    async with _REAL_CLIENT(transport=transport) as client:
        with pytest.raises(httpx.ConnectError, match="stop after TLS"):
            await client.get("https://dav.example.com/dav/")
    assert record == {"ip": "93.184.215.14", "port": 443, "sni": "dav.example.com"}


# --- CNT49-S5: the CLI refuses --url for icloud with a clean error --------


def test_cli_refuses_url_for_icloud(monkeypatch, capsys) -> None:
    from contact_ops.cli import import_contacts as cli

    built: list[str] = []
    monkeypatch.setattr(cli, "ICloudCardDAVImporter", lambda **kw: built.append("icloud"))
    parser = cli._parser()
    args = parser.parse_args(
        ["--source", "icloud", "--url", "https://dav.example.com/", "--tenant", "t"]
    )
    with pytest.raises(SystemExit) as exc:
        cli._check_args(parser, args)
    assert exc.value.code == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert err[-1].endswith(
        "--url is not accepted for --source icloud (only nextcloud takes --url)"
    )
    assert "Traceback" not in "\n".join(err)
    assert built == []


def test_cli_accepts_url_for_nextcloud_and_icloud_without_url() -> None:
    from contact_ops.cli import import_contacts as cli

    parser = cli._parser()
    for argv in (
        ["--source", "nextcloud", "--url", "https://dav.example.com/", "--tenant", "t"],
        ["--source", "icloud", "--tenant", "t"],
    ):
        cli._check_args(parser, parser.parse_args(argv))  # no exit
