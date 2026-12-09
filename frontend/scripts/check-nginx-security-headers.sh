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
# The SPA shell is loaded inside a same-origin hidden iframe by the OIDC
# silent-renew (auth.ts uses automaticSilentRenew, and useMcp.ts +
# useOnboarding.ts call signinSilent with forceIframeAuth), so the frame
# policy must permit same-origin framing: X-Frame-Options "SAMEORIGIN" plus
# Content-Security-Policy "frame-ancestors 'self'". DENY would block the
# silent-renew iframe and break sign-in.
#
# Checks, in order (all hard fail):
#   1. proxy_hide_header X-Frame-Options and X-Content-Type-Options are
#      present (the upstream copies must be hidden on proxied routes);
#   2. the server-level public values are exactly:
#        add_header X-Frame-Options "SAMEORIGIN" always
#        add_header X-Content-Type-Options "nosniff" always
#        add_header Content-Security-Policy "frame-ancestors 'self'" always
#      An old DENY value, or a missing line, fails;
#   3. PER LOCATION: nginx add_header inheritance means a location that defines
#      ANY add_header drops the server-level ones, so every location with its
#      own add_header must ALSO carry (or include the snippet with) the
#      X-Frame-Options SAMEORIGIN, X-Content-Type-Options nosniff, and
#      Content-Security-Policy frame-ancestors lines;
#   4. the obsolete X-XSS-Protection header is GONE (deprecated no-op in
#      every modern browser; #7 dropped it);
#   5. if an nginx binary is reachable (system `nginx` or a `docker` CLI with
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

# The public value triple every route must end up with.
XFO='add_header X-Frame-Options "SAMEORIGIN" always'
XCTO='add_header X-Content-Type-Options "nosniff" always'
CSP='add_header Content-Security-Policy "frame-ancestors '"'"'self'"'"'" always'

WORK="${TMPDIR:-/tmp}/nginx-guard-$$"
mkdir -p "$WORK"
trap 'rm -rf "$WORK"' EXIT

# 1. The upstream copies must be hidden.
for h in "proxy_hide_header X-Frame-Options" "proxy_hide_header X-Content-Type-Options"; do
  if ! live | grep -Fq -- "$h"; then
    err "missing: $h"
  fi
done
[ "$fail" -eq 0 ] && echo "1. upstream copies hidden (proxy_hide_header): OK"

# 2. nginx owns the public values at server level, exactly.
for h in "$XFO" "$XCTO" "$CSP"; do
  if ! live | grep -Fq -- "$h"; then
    err "missing (or changed) at server level: $h"
  fi
done
if live | grep -Fq 'add_header X-Frame-Options "DENY"'; then
  err 'X-Frame-Options is still DENY; it must be SAMEORIGIN (the OIDC silent-renew iframe loads the SPA shell on this origin)'
fi
[ "$fail" -eq 0 ] && echo "2. server-level public values are single and correct (SAMEORIGIN / nosniff / frame-ancestors 'self'): OK"

# 3. Per-location coverage: an add_header in a location drops the server-level
#    ones, so each such location must re-carry the triple (directly or via an
#    include of the snippet that defines it).
live | grep -E '^[[:space:]]*include[[:space:]]' \
  | sed -E 's/^[[:space:]]*include[[:space:]]+//; s/;.*$//' > "$WORK/includes.txt" || true

snippet_includes=()
while IFS= read -r inc; do
  [ -n "$inc" ] || continue
  case "$inc" in
    /*) target="$inc" ;;
    *) target="$(dirname "$CONF")/$inc" ;;
  esac
  if [ -f "$target" ] && sed 's/#.*//' "$target" | grep -Fq -- 'X-Frame-Options "SAMEORIGIN"'; then
    snippet_includes+=("$inc")
  fi
done < "$WORK/includes.txt"

# Names of every location that owns at least one add_header (nginx: a
# location with its own add_header inherits NONE of the server-level ones).
live | awk '
  /^[[:space:]]*location[[:space:]]/ {
    name=$2
    if (name == "{") next
    print name
    next
  }
' > "$WORK/locnames.txt"

checked=0
while IFS= read -r name; do
  [ -n "$name" ] || continue
  body=$(live | awk -v n="$name" '
    /^[[:space:]]*location[[:space:]]+/ && $2 ~ ("^" n "$|^" n "[[:space:]]") { depth=1; next }
    depth>0 {
      if ($0 ~ /^}/) { depth=0 }
      print
    }
  ')
  if ! printf '%s\n' "$body" | grep -Eq '^[[:space:]]*add_header[[:space:]]'; then
    continue
  fi
  checked=$((checked + 1))
  ok=1
  for h in "$XFO" "$XCTO" "$CSP"; do
    if ! printf '%s\n' "$body" | grep -Fq -- "$h"; then
      covered=0
      if [ "${#snippet_includes[@]}" -gt 0 ]; then
        for inc in "${snippet_includes[@]}"; do
          if printf '%s\n' "$body" | grep -Fq "include $inc"; then
            covered=1
            break
          fi
        done
      fi
      [ "$covered" -eq 1 ] || { err "location $name has its own add_header but is missing (or changed): $h"; ok=0; }
    fi
  done
done < "$WORK/locnames.txt"
[ "$checked" -ge 1 ] || err "internal: no location with its own add_header found (parser failure?)"
[ "$fail" -eq 0 ] && echo "3. per-location: all $checked location(s) with their own add_header carry the full triple: OK"

# 4. The obsolete header must be gone.
if live | grep -Fq 'X-XSS-Protection'; then
  err 'X-XSS-Protection is still emitted; it is obsolete and must be dropped'
fi
[ "$fail" -eq 0 ] && echo "4. obsolete X-XSS-Protection dropped: OK"

# 5. nginx -t when an nginx binary is reachable (same policy as
#    check-nginx-api-proxy.sh: pass only on nginx's own "syntax is ok").
stage_includes() { # $1 = scratch dir; copy relative includes next to the config
  local dest="$1" inc
  while IFS= read -r inc; do
    [ -n "$inc" ] || continue
    case "$inc" in
      /*) : ;;
      *) cp -n "$(dirname "$CONF")/$inc" "$dest/" 2>/dev/null || true ;;
    esac
  done < "$WORK/includes.txt"
}

nginx_t() {
  local bin="$1"
  mkdir -p "$WORK/logs"
  cp "$CONF" "$WORK/default.conf"
  stage_includes "$WORK"
  cat > "$WORK/nginx.conf" <<NG
worker_processes 1;
pid $WORK/nginx.pid;
error_log $WORK/logs/error.log;
events { worker_connections 16; }
http {
  access_log $WORK/logs/access.log;
  client_body_temp_path $WORK/logs;
  proxy_temp_path $WORK/logs;
  fastcgi_temp_path $WORK/logs;
  uwsgi_temp_path $WORK/logs;
  scgi_temp_path $WORK/logs;
  include $WORK/default.conf;
}
NG
  local out
  out="$("$bin" -t -c "$WORK/nginx.conf" 2>&1)" || true
  if ! printf '%s\n' "$out" | grep -q 'syntax is ok'; then
    printf '%s\n' "$out" >&2
    err "nginx -t FAILED: config error (see above)"
    return 1
  fi
  echo "5. nginx -t: OK (syntax valid)"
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
    mkdir -p "$WORK/docker"
    cp "$CONF" "$WORK/docker/default.conf"
    stage_includes "$WORK/docker"
    # Container-visible paths only (see check-nginx-api-proxy.sh for why):
    # the files land in the container's /work, so main.conf references
    # /work/... and is fed over STDIN, never bind-mounted.
    cat > "$WORK/docker/main.conf" <<NG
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
    out="$(tar -C "$WORK/docker" -cf - . | docker run --rm -i "$img" \
          sh -c 'mkdir -p /work && tar -C /work -xf - && nginx -t -c /work/main.conf' \
          2>&1)" || true
    if ! printf '%s\n' "$out" | grep -q 'nginx:'; then
      printf '%s\n' "$out" >&2
      echo "5. nginx -t: SKIPPED (docker run did not reach nginx)"
    elif ! printf '%s\n' "$out" | grep -q 'syntax is ok'; then
      printf '%s\n' "$out" >&2
      err "nginx -t (docker $img) FAILED: config error (see above)"
    else
      echo "5. nginx -t (docker $img): OK"
    fi
  else
    echo "5. nginx -t: SKIPPED (no system nginx, docker pull unavailable)"
  fi
else
  echo "5. nginx -t: SKIPPED (no nginx binary, no docker)"
fi

if [ "$fail" -ne 0 ]; then
  echo "" >&2
  echo "ERROR: $CONF security-header dedupe guard failed." >&2
  exit 1
fi
echo "nginx security-header dedupe guard: OK"
