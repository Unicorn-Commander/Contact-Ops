#!/usr/bin/env python3
"""Fail when a tracked file carries an email address that is not invented.

Fixture data in this repo is invented only. Every address in a tracked file
must use a reserved documentation domain (RFC 2606 / RFC 6761: example.com,
example.org, example.net and their subdomains, or the .example, .test,
.invalid, .localhost and .local TLDs), one of our own company domains, or be
listed in the allow-list file. Free-mail providers (gmail, googlemail, icloud,
me.com, yahoo, outlook, hotmail, ...) are never allowed by domain; a fixture
that must exercise provider-specific logic lists its exact invented address
against its exact file in the allow-list.

Allow-list format (one entry per line, `#` starts a comment):

    domain <domain>             any address at this domain or a subdomain
    address <path> <address>    this exact address, only in this exact file
    path <path>                 skip this file entirely (generated files)

Usage: python scripts/check_fixture_addresses.py [--allowlist FILE] [--root DIR]
Exit status 0 when clean, 1 when an address is not allowed.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ALLOWLIST = ".address-allowlist"

ADDRESS_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"([A-Za-z0-9][A-Za-z0-9._%+-]*)@"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,24})"
    r"(?![A-Za-z0-9-])"
)

RESERVED_DOMAINS = ("example.com", "example.org", "example.net")
RESERVED_TLDS = ("example", "test", "invalid", "localhost", "local")

# Never allowed by a `domain` entry: a real person's mailbox lives here.
FREEMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "icloud.com", "me.com", "mac.com",
    "yahoo.com", "ymail.com", "rocketmail.com", "outlook.com", "hotmail.com",
    "live.com", "msn.com", "aol.com", "proton.me", "protonmail.com",
    "pm.me", "gmx.com", "gmx.net", "mail.com", "zoho.com", "yandex.com",
    "fastmail.com", "hey.com", "comcast.net", "att.net", "verizon.net",
})

# Things that match the address shape but are not addresses.
_NOT_AN_ADDRESS_LOCALS = frozenset({"git"})
_NOT_AN_ADDRESS_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".js", ".ts", ".tsx",
    ".css", ".py",
)


@dataclass
class Allowlist:
    domains: set[str] = field(default_factory=set)
    addresses: set[tuple[str, str]] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    address: str


class AllowlistError(ValueError):
    pass


def parse_allowlist(text: str) -> Allowlist:
    allow = Allowlist()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        kind = parts[0]
        if kind == "domain" and len(parts) == 2:
            domain = parts[1].lower()
            if _is_freemail(domain):
                raise AllowlistError(
                    f"line {lineno}: free-mail domain {domain} cannot be allowed"
                    " by domain; list the exact invented address with its file"
                )
            allow.domains.add(domain)
        elif kind == "address" and len(parts) == 3:
            allow.addresses.add((parts[1], parts[2].lower()))
        elif kind == "path" and len(parts) == 2:
            allow.paths.add(parts[1])
        else:
            raise AllowlistError(f"line {lineno}: cannot parse {raw!r}")
    return allow


def _domain_matches(domain: str, allowed: str) -> bool:
    return domain == allowed or domain.endswith("." + allowed)


def _is_freemail(domain: str) -> bool:
    return any(_domain_matches(domain, d) for d in FREEMAIL_DOMAINS)


def is_reserved(domain: str) -> bool:
    if any(_domain_matches(domain, d) for d in RESERVED_DOMAINS):
        return True
    return domain.rsplit(".", 1)[-1] in RESERVED_TLDS


def is_allowed(path: str, address: str, allow: Allowlist) -> bool:
    address = address.lower()
    domain = address.rsplit("@", 1)[1]
    if (path, address) in allow.addresses:
        return True
    if _is_freemail(domain):
        return False
    if is_reserved(domain):
        return True
    return any(_domain_matches(domain, d) for d in allow.domains)


def _looks_like_address(local: str, domain: str) -> bool:
    if local.lower() in _NOT_AN_ADDRESS_LOCALS:
        return False
    # Retina asset names (REMOVED) and scoped package specifiers.
    return not domain.lower().endswith(_NOT_AN_ADDRESS_SUFFIXES)


def scan_text(path: str, text: str, allow: Allowlist) -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in ADDRESS_RE.finditer(line):
            local, domain = match.group(1), match.group(2)
            if not _looks_like_address(local, domain):
                continue
            address = f"{local}@{domain}"
            if not is_allowed(path, address, allow):
                findings.append(Finding(path, lineno, address))
    return findings


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    ).stdout
    return [p for p in out.decode().split("\0") if p]


def scan_repo(
    root: Path, allow: Allowlist, allowlist_rel: str = DEFAULT_ALLOWLIST
) -> list[Finding]:
    findings: list[Finding] = []
    for rel in tracked_files(root):
        # The allow-list names its exact addresses; it is the exemption record.
        if rel == allowlist_rel or rel in allow.paths:
            continue
        try:
            data = (root / rel).read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            continue
        if b"\0" in data[:8192]:
            continue
        findings.extend(scan_text(rel, data.decode("utf-8", "replace"), allow))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=None)
    parser.add_argument("--allowlist", default=None)
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else Path(__file__).resolve().parent.parent
    allow_path = Path(args.allowlist) if args.allowlist else root / DEFAULT_ALLOWLIST
    allow = parse_allowlist(allow_path.read_text(encoding="utf-8"))
    try:
        allowlist_rel = allow_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        allowlist_rel = DEFAULT_ALLOWLIST
    findings = scan_repo(root, allow, allowlist_rel)
    for f in findings:
        # The address is printed so the author can fix it; it is already in
        # the tracked file, so this reveals nothing new.
        print(f"{f.path}:{f.line}: address not allowed: {f.address}")
    if findings:
        print(
            f"\n{len(findings)} address(es) outside the allow-list. Use an"
            " example.com form (or another reserved domain), or add an exact"
            f" entry to {DEFAULT_ALLOWLIST} with a reason.",
            file=sys.stderr,
        )
        return 1
    print("address check: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
