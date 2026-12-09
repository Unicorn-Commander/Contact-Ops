#!/usr/bin/env bash
# frontend/nginx.conf security-header dedupe guard (zero-dep; nginx optional).
#
# Regresses CO-HDR-DEDUPE-1 (re-file of PR #7, commit 5c096b8, never landed):
# the backend's security-headers middleware attaches X-Frame-Options and
# X-Content-Type-Options to every proxied response, and nginx's own
# server-level add_header lines re-attach its copies, so a browser saw TWO of
# each header on every proxied route (/api/, /docs, /redoc, /openapi.json,
# /health). The fix, per #7: nginx OWNS the public values for every route and
# hides the upstream copies with proxy_hide_header.
#
# Checks, in order (all hard fail):
#   1. proxy_hide_header X-Frame-Options and X-Content-Type-Options are
#      present (the upstream copies must be hidden on proxied routes);
#   2. the public values are exactly:
#        add_header X-Frame-Options "DENY" always
#        add_header X-Content-Type-Options "nosniff" always
#      DENY matches the backend middleware's own value; no suite frontend
#      embeds this app in a frame (checked 2026-12-09), so DENY is safe.
#      An old SAMEORIGIN value, or a missing line, fails;
#   3. the obsolete X-XSS-Protection header is GONE (deprecated no-op in
#      every modern browser; #7 dropped it);
#   4. if an nginx binary is reachable (system `nginx` or a `docker` CLI with
#      a pullable image), run `nginx -t` on the real config and hard-fail
#      unless nginx itself reports "syntax is ok" (its parse verdict, printed
#      after a clean parse and before it probes the listen socket or opens
#      the logs, so a rootless bind() failure still passes). When neither is
#      available, the step is SKIPPED (not a fail) so the guard still runs on
#      runners without nginx/docker.
#
# Run from frontend/:  bash scripts/check-nginx-security-headers.sh
set -euo pipefail

CONF="${1:-nginx.conf}"
[ -f "$CONF" ] || CONF="$(cd "$(dirname "$0")/.." && pwd)/nginx.conf"
[ -f "$CONF" ] || { echo "config not found: $CONF" >&2; exit 1; }

fail=0
err() { printf '%s\n' "$1" >&2; fail=1; }

# Strip comments and blank lines so a commented-out directive never counts,
# then normalize whitespace to single spaces.
live() { sed 's/#.*//' "$CONF" | awk 'NF' | tr -s ' \t' ' ' | sed 's/^ //'; }

# 1. The upstream copies must be hidden.
for h in "proxy_hide_header X-Frame-Options" "proxy_hide_header X-Content-Type-Options"; do
  if ! live | grep -Fq -- "$h"; then
    err "missing: $h"
  fi
done
[ "$fail" -eq 0 ] && echo "1. upstream copies hidden (proxy_hide_header): OK"

# 2. nginx owns the public values, exactly.
for h in 'add_header X-Frame-Options "DENY" always' \
         'add_header X-Content-Type-Options "nosniff" always'; do
  if ! live | grep -Fq -- "$h"; then
    err "missing (or changed): $h"
  fi
done
if live | grep -Fq 'add_header X-Frame-Options "SAMEORIGIN"'; then
  err 'X-Frame-Options is still SAMEORIGIN; it must be DENY (the backend value)'
fi
[ "$fail" -eq 0 ] && echo "2. public values are single and correct (DENY / nosniff): OK"

# 3. The obsolete header must be gone.
if live | grep -Fq 'X-XSS-Protection'; then
  err 'X-XSS-Protection is still emitted; it is obsolete and must be dropped'
fi
[ "$fail" -eq 0 ] && echo "3. obsolete X-XSS-Protection dropped: OK"

# 4. nginx -t when an nginx binary is reachable (same policy as
#    check-nginx-api-proxy.sh: pass only on nginx's own "syntax is ok").
nginx_t() {
  local bin="$1"
  local work="${TMPDIR:-/tmp}/nginx-t-$$"
  mkdir -p "$work/logs"
  cp "$CONF" "$work/default.conf"
  cat > "$work/nginx.conf" <<NG
worker_processes 1;
pid $work/nginx.pid;
error_log $work/logs/error.log;
events { worker_connections 16; }
http {
  access_log $work/logs/access.log;
  client_body_temp_path $work/logs;
  proxy_temp_path $work/logs;
  fastcgi_temp_path $work/logs;
  uwsgi_temp_path $work/logs;
  scgi_temp_path $work/logs;
  include $work/default.conf;
}
NG
  local out
  out="$("$bin" -t -c "$work/nginx.conf" 2>&1)" || true
  if ! printf '%s\n' "$out" | grep -q 'syntax is ok'; then
    printf '%s\n' "$out" >&2
    err "nginx -t FAILED: config error (see above)"
    return 1
  fi
  echo "4. nginx -t: OK (syntax valid)"
  return 0
}

if command -v nginx >/dev/null 2>&1; then
  nginx_t nginx || true
elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  img="nginx:1.27-alpine"
  docker image inspect "$img" >/dev/null 2>&1 \
    || docker pull "$img" >/dev/null 2>&1 \
    || img=""
  if [ -n "$img" ]; then
    work="${TMPDIR:-/tmp}/nginx-docker-$$"
    mkdir -p "$work"
    cp "$CONF" "$work/default.conf"
    # Container-visible paths only (see check-nginx-api-proxy.sh for why):
    # the files land in the container's /work, so main.conf references
    # /work/... and is fed over STDIN, never bind-mounted.
    cat > "$work/main.conf" <<NG
worker_processes 1;
pid /work/nginx.pid;
error_log /dev/stdout;
events { worker_connections 16; }
http {
  client_body_temp_path /work;
  proxy_temp_path /work;
  fastcgi_temp_path /work;
  uwsgi_temp_path /work;
  scgi_temp_path /work;
  include /work/default.conf;
}
NG
    out="$(tar -C "$work" -cf - . | docker run --rm -i "$img" \
          sh -c 'mkdir -p /work && tar -C /work -xf - && nginx -t -c /work/main.conf' \
          2>&1)" || true
    if ! printf '%s\n' "$out" | grep -q 'nginx:'; then
      printf '%s\n' "$out" >&2
      echo "4. nginx -t: SKIPPED (docker run did not reach nginx)"
    elif ! printf '%s\n' "$out" | grep -q 'syntax is ok'; then
      printf '%s\n' "$out" >&2
      err "nginx -t (docker $img) FAILED: config error (see above)"
    else
      echo "4. nginx -t (docker $img): OK"
    fi
  else
    echo "4. nginx -t: SKIPPED (no system nginx, docker pull unavailable)"
  fi
else
  echo "4. nginx -t: SKIPPED (no nginx binary, no docker)"
fi

if [ "$fail" -ne 0 ]; then
  echo "" >&2
  echo "ERROR: $CONF security-header dedupe guard failed." >&2
  exit 1
fi
echo "nginx security-header dedupe guard: OK"
