#!/usr/bin/env bash
# frontend/nginx.conf /api/ proxy guard (zero-dep; nginx optional).
#
# Regresses the #42 bug (task 4a410149): the /api/ location used
#   proxy_pass $backend_upstream/api/;
# where the URI part (/api/) makes nginx substitute the matched location
# prefix for that URI and DROP the rest of the path -- every
# contacts.<domain>/api/<anything> call reached the backend as plain /api/
# and was answered by the /api/ root. The correct form is
#   proxy_pass $backend_upstream;
# (no URI) so the full original request line, path + query, is forwarded
# unchanged.
#
# Checks, in order:
#   1. the /api/ location's proxy_pass carries NO URI part (hard fail);
#   2. every header the block sets today is still present with its exact value
#      (hard fail; a renamed value, e.g. Connection 'upgrade' -> close, fails);
#   3. if an nginx binary is reachable (system `nginx` or a `docker` CLI with a
#      pullable image), run `nginx -t` on the real config and hard-fail unless
#      nginx itself reports "syntax is ok" (its parse verdict, printed after a
#      clean parse and before it probes the listen socket or opens the logs,
#      so a rootless bind() failure still passes). When neither is available,
#      or docker runs but nginx never starts (no "nginx:" line), the step is
#      SKIPPED (not a fail) so the guard still runs on runners without
#      nginx/docker. The docker branch feeds the scratch files to the image over
#      STDIN (tar | docker run -i ... sh -c 'tar -C /work -xf -') and the
#      generated main.conf references only container paths (/work/...): no
#      bind mount, so the files are inside the container no matter where the
#      daemon runs -- a bind mount of the host-side scratch dir is resolved by
#      the daemon ON THE HOST, and when this script itself runs inside a CI
#      job container (docker-in-docker) that host path does not exist, the
#      mount is empty, and nginx -t fails on a VALID config with
#      open() "/work/main.conf" failed.
#
# Run from frontend/:  bash scripts/check-nginx-api-proxy.sh
set -euo pipefail

CONF="${1:-nginx.conf}"
[ -f "$CONF" ] || CONF="$(cd "$(dirname "$0")/.." && pwd)/nginx.conf"
[ -f "$CONF" ] || { echo "config not found: $CONF" >&2; exit 1; }

fail=0
err() { printf '%s\n' "$1" >&2; fail=1; }

# Pull the `location /api/ { ... }` block out of the file (brace-balanced).
api_block="$(awk '
  /location[ \t]+\/api\// { inblk=1; depth=0 }
  inblk {
    line=$0
    for (i = 1; i <= length(line); i++) {
      c = substr(line, i, 1)
      if (c == "{") depth++
      else if (c == "}") depth--
    }
    print
    if (depth <= 0) { inblk=0 }
  }
' "$CONF")"

[ -n "$api_block" ] || { err "no 'location /api/' block found in $CONF"; exit 1; }

# 1. The proxy_pass inside the /api/ block must NOT carry a URI part.
#    A bare `proxy_pass $backend_upstream;` (or a bare scheme+host:port) is
#    correct. The equivalent `proxy_pass $backend_upstream$request_uri;` is
#    ALSO correct: $request_uri is the full original request URI (path +
#    query), so it forwards the tail unchanged -- allow it. Anything with a
#    literal path segment after the upstream (e.g. `$backend_upstream/api/`,
#    `http://host:8501/api/`) is the bug.
bad_proxy="$(printf '%s\n' "$api_block" \
  | grep -E '^[ \t]*proxy_pass[ \t]+' \
  | grep -vE '^[ \t]*proxy_pass[ \t]+(\$[A-Za-z_][A-Za-z0-9_]*|https?://[A-Za-z0-9._:-]+(:[0-9]+)?)(\$request_uri)?[ \t]*;' \
  || true)"
if [ -n "$bad_proxy" ]; then
  err "the /api/ location's proxy_pass carries a URI part (drops the path tail):"
  printf '%s\n' "$bad_proxy" >&2
else
  echo "1. proxy_pass has no URI part: OK"
fi

# 2. Every directive the block sets today must still be present with its
#    EXACT value. A renamed value (e.g. the Connection header changing from
#    'upgrade' to close) or a dropped directive fails; a directive that only
#    appears in a comment never counts.
required_directives=(
  'proxy_http_version 1.1'
  'proxy_set_header Upgrade $http_upgrade'
  "proxy_set_header Connection 'upgrade'"
  'proxy_set_header Host $host'
  'proxy_set_header X-Real-IP $remote_addr'
  'proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for'
  'proxy_set_header X-Forwarded-Proto $scheme'
  'proxy_set_header X-Forwarded-User $http_x_forwarded_user'
  'proxy_set_header Authorization $http_authorization'
  'proxy_cache_bypass $http_upgrade'
  'proxy_read_timeout 300s'
)
missing=0
for h in "${required_directives[@]}"; do
  # Strip comments and blank lines first so a commented-out directive cannot
  # satisfy the guard, then require the complete directive, whitespace-normalized.
  if ! printf '%s\n' "$api_block" \
       | sed 's/#.*//' | awk 'NF' \
       | tr -s ' \t' ' ' | sed 's/^ //' \
       | grep -Fq -- "$h"; then
    err "missing (or changed) in the /api/ block: $h"
    missing=1
  fi
done
[ "$missing" -eq 0 ] && echo "2. all expected /api/ directives intact: OK"

# 3. nginx -t when an nginx binary is reachable. The real config is a bare
#    server{} block; wrap it in a minimal http{} main (temp paths under a
#    scratch dir) before validating so the test reflects the shipped config.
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
  # Key on nginx's own parse verdict, not on the exit code or on classifying
  # [emerg] lines. A prior version grepped for [emerg] and treated anything
  # matching an "infra" pattern (bind/open/mkdir/access_log/...) as a pass.
  # That was wrong: a REAL config error that nginx reports as
  #   open() "/nonexistent/snippet.conf" failed (2: No such file or directory)
  # -- a missing include, mime.types, ssl_certificate, auth_basic_user_file --
  # contains "open()" and was classed as infra, so a broken config printed
  # "nginx -t: OK". Instead: nginx prints "syntax is ok" AFTER a successful
  # parse and BEFORE it probes the listen socket or opens the log/temp files,
  # so a rootless bind() failure (Permission denied) still passes, while every
  # parse error (unknown directive, missing include, unterminated block, bad
  # log format) omits the line and fails.
  if ! printf '%s\n' "$out" | grep -q 'syntax is ok'; then
    printf '%s\n' "$out" >&2
    err "nginx -t FAILED: config error (see above)"
    return 1
  fi
  echo "3. nginx -t: OK (syntax valid)"
  return 0
}

if command -v nginx >/dev/null 2>&1; then
  nginx_t nginx || true
elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  # Validate inside an nginx image: mount the real conf + a tiny main and run
  # nginx -t. Pull is best-effort; if it cannot, skip rather than fail.
  img="nginx:1.27-alpine"
  docker image inspect "$img" >/dev/null 2>&1 \
    || docker pull "$img" >/dev/null 2>&1 \
    || img=""
  if [ -n "$img" ]; then
    work="${TMPDIR:-/tmp}/nginx-docker-$$"
    mkdir -p "$work"
    cp "$CONF" "$work/default.conf"
    # Container-visible paths only: the files land in the container's /work
    # (see the tar below), so main.conf must reference /work/... (include +
    # temp paths), never the host-side $work path.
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
    # Feed the scratch dir to the image over STDIN (tar | docker run -i ...
    # sh -c 'tar -C /work -xf -') instead of bind-mounting it: a -v mount of a
    # host-side path is resolved by the daemon ON THE HOST, and in CI this
    # script runs inside a job container (docker-in-docker), so the host-side
    # scratch dir does not exist on the daemon's host, the mount comes up
    # EMPTY, and nginx -t fails on a VALID config with
    #   open() "/work/main.conf" failed (2: No such file or directory).
    # Stdin works from any location: whatever the daemon runs, the bytes are
    # in the container's /work before nginx starts. sh is present in
    # nginx:1.27-alpine (busybox); the image entrypoint is bypassed by the
    # explicit sh -c command.
    out="$(tar -C "$work" -cf - . | docker run --rm -i "$img" \
          sh -c 'mkdir -p /work && tar -C /work -xf - && nginx -t -c /work/main.conf' \
          2>&1)" || true
    # Same verdict as the system-nginx branch: pass only on nginx's own
    # "syntax is ok". This also closes the error-swallowing bug: `docker run`
    # can fail without printing any [emerg] at all (daemon or runtime error,
    # a mount error, the image entrypoint dying), and the old
    # `|| true` + else-branch then printed OK when nginx never ran. So:
    #   * no "nginx:" line in the output -> nginx never started -> SKIPPED;
    #   * a "nginx:" line but no "syntax is ok" -> real config error -> fail;
    #   * "syntax is ok" -> pass (bind() Permission denied tolerated).
    if ! printf '%s\n' "$out" | grep -q 'nginx:'; then
      printf '%s\n' "$out" >&2
      echo "3. nginx -t: SKIPPED (docker run did not reach nginx)"
    elif ! printf '%s\n' "$out" | grep -q 'syntax is ok'; then
      printf '%s\n' "$out" >&2
      err "nginx -t (docker $img) FAILED: config error (see above)"
    else
      echo "3. nginx -t (docker $img): OK"
    fi
  else
    echo "3. nginx -t: SKIPPED (no system nginx, docker pull unavailable)"
  fi
else
  echo "3. nginx -t: SKIPPED (no nginx binary, no docker)"
fi

if [ "$fail" -ne 0 ]; then
  echo "" >&2
  echo "ERROR: $CONF /api/ proxy guard failed." >&2
  exit 1
fi
echo "nginx /api/ proxy guard: OK"
