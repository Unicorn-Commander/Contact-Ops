"""SSRF egress guard — validate any outbound URL before Contact-Ops fetches it.

Contact-Ops makes server-side HTTP calls on behalf of tenants (connector
webhooks, enrichment fetches, avatar/image pulls, federation hops to sibling
``-ops`` services and ``unicorn-garage``). Any user-influenced URL is an SSRF
vector: a tenant who can steer a fetch at ``http://169.254.169.254/...`` or a
private RFC-1918 host can pivot into cloud metadata or the internal network.

This module is the single chokepoint. Callers run a candidate URL through
:func:`validate_outbound_url` (or the boolean :func:`check_outbound`) before
issuing the request, and use :func:`build_ssrf_safe_client` so a 30x redirect
to a metadata address can't bypass the up-front check.

DORMANT-SAFE + SHADOW-FIRST (mirrors ``entitlement.py`` and the email/Sentry
dormant pattern):

  * The guard does nothing unless ``settings.SSRF_GUARD_ENABLED`` is True.
  * Even when enabled, ``settings.SSRF_SHADOW`` (default True) makes it
    log ``ssrf_would_block`` and ALLOW the request (return the URL). It only
    raises :class:`SSRFBlocked` once the operator flips
    ``SSRF_GUARD_ENABLED`` on AND ``SSRF_SHADOW`` off. This matches the
    ``MEMBERSHIP_GATE_ENFORCED`` / ``ENTITLEMENT_ENFORCED`` rollout caution: a
    too-aggressive allowlist would otherwise hard-break legitimate suite
    egress (sibling ops / garage on private addresses) the moment it shipped.

The module is wired into the app conditionally in ``main.py`` (not here); it
reads all of its tuning from the ``Settings`` object passed to its callables —
it never imports ``get_settings`` itself, so it stays trivially testable.

Residual TOCTOU: :func:`validate_outbound_url` alone resolves the hostname,
asserts every address is public, then hands the ORIGINAL url to httpx, which
resolves it again at connect time (a DNS-rebinding window). Hostile,
caller-supplied URLs (CardDAV imports) close that window with
:class:`PinnedAsyncTransport`: its network backend resolves once at connect,
checks every address, and connects to that checked IP while TLS SNI and
verification stay on the hostname. Other callers (federation, the dormant
shadow path) still have the window.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import httpcore
import httpx
import structlog

logger = structlog.get_logger(__name__)


class SSRFBlocked(Exception):  # noqa: N818 - public name used across the codebase
    """Raised when an outbound URL is denied by the egress guard.

    Only raised in ENFORCE mode (``SSRF_GUARD_ENABLED`` True and
    ``SSRF_SHADOW`` False). In shadow mode the offending URL is logged
    (``ssrf_would_block``) and allowed, so this never surfaces.
    """

    def __init__(self, reason: str, *, url: str | None = None) -> None:
        self.reason = reason
        self.url = url
        super().__init__(reason)


# Cloud-metadata endpoints that are NOT caught by the generic private/link-local
# checks in every form, kept explicit so the intent is auditable. The IPv4
# 169.254.169.254 IS link-local (caught anyway) but listed for clarity; the
# IPv6 fd00:ec2::254 is in the unique-local fc00::/7 block (is_private catches
# it) — both are belt-and-suspenders so a future relaxation of the generic
# checks can never silently re-expose metadata.
_METADATA_ADDRS: frozenset[str] = frozenset(
    {
        "169.254.169.254",  # AWS/GCP/Azure/OpenStack IMDS (IPv4)
        "fd00:ec2::254",  # AWS IMDS (IPv6)
    }
)


# Ranges denied regardless of what ``ipaddress`` says about them.
# 192.0.0.0/24 (IETF protocol assignments, RFC 6890): 192.0.0.9 (PCP anycast)
# and 192.0.0.10 (TURN anycast) are ``is_global`` on Python 3.12.
_DENY_NETS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("192.0.0.0/24"),
)


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> str | None:
    """Return a reason string if ``ip`` is non-public, else None.

    Rejects RFC-1918 / loopback / link-local / reserved / multicast /
    unspecified ranges plus the explicit cloud-metadata addresses, and then
    EVERY address that is not ``is_global`` (CGNAT 100.64.0.0/10 - where the
    suite's Tailscale hosts live - 198.18.0.0/15, docs ranges, ...). The
    IETF protocol-assignment block 192.0.0.0/24 is denied explicitly: Python
    marks 192.0.0.9 and 192.0.0.10 ``is_global``. An IPv4-mapped
    (``::ffff:a.b.c.d``) or NAT64 (``64:ff9b::/96``) IPv6 address is unwrapped
    first so a private v4 target can't sneak in wearing a v6 costume.
    """
    ip = _unwrap_v4(ip)

    if str(ip) in _METADATA_ADDRS:
        return "cloud_metadata"
    if any(ip in net for net in _DENY_NETS if net.version == ip.version):
        return "denied_range"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if ip.is_multicast:
        return "multicast"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_reserved:
        return "reserved"
    if ip.is_private:
        return "private"
    if not ip.is_global:
        return "non_global"
    return None


_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def _unwrap_v4(ip: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
    """Return the IPv4 address an IPv6 address embeds, else ``ip`` unchanged."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return ip
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def _parse_ip_literal(host: str) -> ipaddress._BaseAddress | None:
    """Parse a host that is an IP literal in ANY form a resolver accepts.

    Besides dotted quads and bracketed IPv6 this catches the legacy inet_aton
    spellings (``2130706433``, ``0x7f.1``, ``0177.0.0.1``, ``127.1``) that
    getaddrinfo would quietly turn into 127.0.0.1.
    """
    stripped = host.strip("[]")
    try:
        return ipaddress.ip_address(stripped.split("%", 1)[0])
    except ValueError:
        pass
    if _INET_ATON_RE.match(stripped):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(stripped))
        except OSError:
            return None
    return None


_INET_ATON_RE = re.compile(r"^(0[xX][0-9a-fA-F]*|[0-9]+)(\.(0[xX][0-9a-fA-F]*|[0-9]+)){0,3}$")


def _resolve_all_ips(host: str) -> list[ipaddress._BaseAddress]:
    """Resolve a hostname to ALL its A/AAAA addresses.

    Every returned address must pass :func:`_is_blocked_ip` for the host to be
    accepted — a DNS answer mixing one public and one private record (a classic
    SSRF trick) is rejected on the private record.

    A bare IP literal is parsed directly (getaddrinfo would echo it, but parsing
    avoids a needless syscall and normalizes bracketed v6).
    """
    literal = _parse_ip_literal(host)
    if literal is not None:
        return [literal]

    results: list[ipaddress._BaseAddress] = []
    # AF_UNSPEC → both A and AAAA. Raises socket.gaierror on NXDOMAIN/timeout.
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    for info in infos:
        sockaddr = info[4]
        addr = sockaddr[0]
        # Strip any IPv6 scope id (``fe80::1%eth0``) before parsing.
        addr = addr.split("%", 1)[0]
        try:
            results.append(ipaddress.ip_address(addr))
        except ValueError:
            # An address family we can't parse is treated as unresolvable →
            # caller fails closed.
            continue
    return results


def _evaluate(url: str, settings) -> str | None:
    """Pure policy check. Return a reason string if the URL is unsafe, else None.

    No logging, no raising — the gating wrappers (:func:`validate_outbound_url`,
    :func:`check_outbound`) own the shadow/enforce decision. Allowlisted hosts
    and the ``SSRF_ALLOW_PRIVATE_NETWORKS`` escape hatch short-circuit to
    allowed so suite-internal egress (sibling ``-ops`` / ``unicorn-garage`` /
    ``cloud.example.com``) keeps working.
    """
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        return f"unparseable_url:{exc}"

    scheme = (parts.scheme or "").lower()
    https_only = getattr(settings, "SSRF_HTTPS_ONLY", False)
    allowed_schemes = {"https"} if https_only else {"http", "https"}
    if scheme not in allowed_schemes:
        return f"scheme_not_allowed:{scheme or '(none)'}"

    # Reject any embedded credentials (user:pass@host) — both an exfil risk and
    # a parser-confusion vector (``http://expected@evil/``).
    if parts.username is not None or parts.password is not None:
        return "userinfo_present"

    host = parts.hostname
    if not host:
        return "missing_host"

    # Exact-host allowlist: suite-internal names the operator has vouched for.
    allowed_hosts = {h.lower() for h in (getattr(settings, "SSRF_ALLOWED_HOSTS", None) or [])}
    if host.lower() in allowed_hosts:
        return None

    # Operator escape hatch for fully-trusted private deployments (e.g. an
    # all-on-one-box self-host cell). When True, private targets are permitted
    # but cloud-metadata addresses are STILL refused — there is no legitimate
    # reason to fetch IMDS through this guard.
    allow_private = bool(getattr(settings, "SSRF_ALLOW_PRIVATE_NETWORKS", False))

    try:
        ips = _resolve_all_ips(host)
    except socket.gaierror as exc:
        return f"dns_resolution_failed:{exc}"
    except Exception as exc:  # noqa: BLE001 - any resolution failure → fail closed
        return f"dns_resolution_error:{exc}"

    if not ips:
        return "dns_no_records"

    for ip in ips:
        reason = _is_blocked_ip(ip)
        if reason is None:
            continue
        if reason == "cloud_metadata":
            # Never permitted, even under the private-network escape hatch.
            return f"blocked_ip:{reason}:{ip}"
        if allow_private:
            continue
        return f"blocked_ip:{reason}:{ip}"

    return None


async def validate_outbound_url(url: str, settings) -> str:
    """Validate an outbound URL; return it when safe (or when not enforcing).

    Behavior matrix (mirrors the entitlement shadow-first gate):

    ====================  ============  ===========================================
    SSRF_GUARD_ENABLED    SSRF_SHADOW   result
    ====================  ============  ===========================================
    False                 (any)         return url unchanged (guard dormant)
    True                  True          if unsafe: log ``ssrf_would_block``, ALLOW
    True                  False         if unsafe: log ``ssrf_blocked``, RAISE
    ====================  ============  ===========================================

    Safe URLs always return unchanged. Despite the ``async`` signature (so
    callers can ``await`` it uniformly and a future transport-pinning version
    can do async resolution), the current implementation does blocking DNS via
    ``socket.getaddrinfo``; resolves are small and cached by the OS, acceptable
    for the pre-flight check. A follow-up can move it to a thread executor.
    """
    if not getattr(settings, "SSRF_GUARD_ENABLED", False):
        return url

    reason = _evaluate(url, settings)
    if reason is None:
        return url

    shadow = getattr(settings, "SSRF_SHADOW", True)
    if shadow:
        logger.info("ssrf_would_block", **_log_target(url), reason=reason)
        return url

    logger.warning("ssrf_blocked", **_log_target(url), reason=reason)
    raise SSRFBlocked(reason, url=url)


async def check_outbound(url: str, settings) -> tuple[bool, str | None]:
    """Boolean event hook: ``(allowed, reason)``.

    A non-raising sibling of :func:`validate_outbound_url` for callers that want
    to branch on the result (e.g. validating a redirect ``Location`` mid-stream)
    rather than catch an exception. ``allowed`` honors the same shadow/enforce
    semantics: in shadow mode an unsafe URL returns ``(True, reason)`` so the
    caller can proceed while the reason is still surfaced for logging.
    """
    if not getattr(settings, "SSRF_GUARD_ENABLED", False):
        return True, None

    reason = _evaluate(url, settings)
    if reason is None:
        return True, None

    shadow = getattr(settings, "SSRF_SHADOW", True)
    if shadow:
        logger.info("ssrf_would_block", **_log_target(url), reason=reason)
        return True, reason

    logger.warning("ssrf_blocked", **_log_target(url), reason=reason)
    return False, reason


def enforce_outbound_url(url: str, settings) -> str:
    """Always-on variant of :func:`validate_outbound_url` for hostile URLs.

    Ignores ``SSRF_GUARD_ENABLED`` / ``SSRF_SHADOW`` and the
    ``SSRF_ALLOW_PRIVATE_NETWORKS`` escape hatch: used where a tenant user
    supplies the target (CardDAV import URLs). Only ``SSRF_ALLOWED_HOSTS``
    re-permits a named suite host. Raises :class:`SSRFBlocked` on refusal.
    Every resolved address is checked. Pair it with :class:`PinnedAsyncTransport`
    so the connection itself goes to a checked address (no DNS rebinding).
    """
    policy = _StrictPolicy(
        SSRF_ALLOWED_HOSTS=list(getattr(settings, "SSRF_ALLOWED_HOSTS", None) or []),
        SSRF_HTTPS_ONLY=bool(getattr(settings, "SSRF_HTTPS_ONLY", False)),
    )
    reason = _evaluate(url, policy)
    if reason is None:
        return url
    logger.warning("ssrf_blocked", **_log_target(url), reason=reason, enforced="always")
    raise SSRFBlocked(reason, url=url)


def enforcing_request_hook(settings):
    """httpx ``event_hooks["request"]`` callable running :func:`enforce_outbound_url`.

    httpx calls request hooks before EVERY request it sends, including each
    redirect hop it follows, so a 30x to a private address is refused before
    the hop is connected.
    """

    async def _hook(request: httpx.Request) -> None:
        # getaddrinfo blocks: run the check off the event loop.
        await asyncio.to_thread(enforce_outbound_url, str(request.url), settings)

    return _hook


class _StrictPolicy:
    SSRF_ALLOW_PRIVATE_NETWORKS = False

    def __init__(self, *, SSRF_ALLOWED_HOSTS: list[str], SSRF_HTTPS_ONLY: bool) -> None:  # noqa: N803
        self.SSRF_ALLOWED_HOSTS = SSRF_ALLOWED_HOSTS
        self.SSRF_HTTPS_ONLY = SSRF_HTTPS_ONLY


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore network backend that connects ONLY to an address it checked.

    httpcore hands ``connect_tcp`` the origin hostname. This backend resolves
    it exactly once, refuses the connection if ANY resolved address fails
    :func:`_is_blocked_ip`, and then dials the checked IP literals in order
    (first that connects wins), so a second (rebinding) DNS answer can never
    be connected to. TLS is untouched: httpcore still runs ``start_tls`` with
    ``server_hostname`` = the original host, so SNI and certificate
    verification are for the hostname, and the Host header is unchanged.
    A host named in ``SSRF_ALLOWED_HOSTS`` is passed through unchecked.
    """

    def __init__(self, settings, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._allowed = {h.lower() for h in (getattr(settings, "SSRF_ALLOWED_HOSTS", None) or [])}
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        if host.lower() in self._allowed:
            return await self._inner.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        try:
            ips = await asyncio.to_thread(_resolve_all_ips, host)
        except Exception as exc:  # noqa: BLE001 - any resolution failure fails closed
            raise httpcore.ConnectError(f"ssrf_blocked:dns_resolution_failed:{host}") from exc
        if not ips:
            raise httpcore.ConnectError(f"ssrf_blocked:dns_no_records:{host}")
        for ip in ips:
            reason = _is_blocked_ip(ip)
            if reason is not None:
                logger.warning(
                    "ssrf_blocked", host=host, reason=f"blocked_ip:{reason}", stage="connect"
                )
                raise httpcore.ConnectError(f"ssrf_blocked:blocked_ip:{reason}:{host}")
        # Every address passed the check above: dial them in resolver order,
        # first that connects wins (a dead first record must not fail the
        # import). Only these checked literals are ever dialled.
        last_exc: Exception | None = None
        for ip in ips:
            try:
                return await self._inner.connect_tcp(
                    str(ip),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("ssrf_blocked:unix_socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PinnedAsyncTransport(httpx.AsyncHTTPTransport):
    """``httpx.AsyncHTTPTransport`` whose sockets go through the pinned backend.

    httpx builds its httpcore pool in ``__init__`` with no network-backend
    parameter, so the pool is rebuilt here with :class:`_PinnedNetworkBackend`
    (same ssl context and http1/http2 settings). Proxies and Unix sockets are
    not supported on this transport by design. Every request, including each
    redirect hop httpx follows, opens its connection through the same check.
    """

    def __init__(
        self, settings, *, inner_backend: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            http1=True,
            http2=False,
            network_backend=_PinnedNetworkBackend(settings, inner_backend),
        )


def _log_target(url: str) -> dict[str, str | None]:
    """Scheme + host only: never log a path, query or ``user:pass@`` userinfo."""
    try:
        parts = urlsplit(url)
        return {"scheme": parts.scheme or None, "host": parts.hostname}
    except ValueError:
        return {"scheme": None, "host": None}


def build_ssrf_safe_client(settings, **kwargs) -> httpx.AsyncClient:
    """Construct an ``httpx.AsyncClient`` hardened against redirect-based SSRF.

    ``follow_redirects`` is forced OFF: an allowed initial URL can 30x to
    ``http://169.254.169.254/...`` and httpx, left to auto-follow, would chase
    it AFTER our pre-flight check already passed. With auto-follow disabled the
    caller sees the 30x, extracts ``Location``, and MUST re-run it through
    :func:`check_outbound` / :func:`validate_outbound_url` before fetching it.

    A sane default ``timeout`` (10s) is applied unless the caller overrides it.
    Any other ``httpx.AsyncClient`` kwarg passes through, EXCEPT
    ``follow_redirects`` which is always pinned to False (a caller override is
    ignored on purpose — re-enabling it would reopen the bypass).

    TOCTOU: pass ``transport=PinnedAsyncTransport(settings)`` to pin the
    connection to the checked address (the CardDAV importers do); without it
    httpx re-resolves at connect time.
    """
    kwargs.pop("follow_redirects", None)
    kwargs.setdefault("timeout", 10.0)
    return httpx.AsyncClient(follow_redirects=False, **kwargs)
