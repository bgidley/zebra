#!/usr/bin/env bash
# zebra-work.sh: the sandboxed work Zebra (#336, WZ2 of #334).
#
#   zebra-work.sh up                      create what is missing, (re)start everything, health-check
#   zebra-work.sh down                    stop the containers (volumes and images stay)
#   zebra-work.sh restart [daemon]        recreate web + daemon (as up); `daemon`: only it
#   zebra-work.sh upgrade [--image REF]   build (or take REF), migrate, restart; roll back to
#                                         :previous on a failed health check
#   zebra-work.sh status                  containers, images, volumes, health (exit 1: not healthy)
#   zebra-work.sh status --json           one JSON object for the menu-bar app; exit 0 whenever the
#                                         runtime answered, health is in the JSON: {"runtime",
#                                         "prefix","port","home","containers":{"pg","egress","web",
#                                         "daemon": "running"|"stopped"},"images":{"current",
#                                         "previous": id|null},"volume_pg":bool,"health":bool}
#   zebra-work.sh backup [DIR]            pg_dump + library tarball + Commons keys, to DIR
#   zebra-work.sh restore DIR             replace database, library and keys from a backup
#   zebra-work.sh uninstall [--purge]     remove containers, network, images; --purge also
#                                         removes the data (volume and folders) and generated secrets
#
# Runs on Apple `container` (macOS 26, default) or Podman (ZEBRA_WORK_RUNTIME=podman, the
# fallback and the Linux rehearsal). Every command is idempotent. Topology:
#
#   host 127.0.0.1:$PORT ──► $P-web ──┐
#                            $P-daemon ├── network $P-int (--internal: no route out)
#                            $P-pg ────┘
#                            $P-egress ── $P-int + the default network ──► allowlist only (WZ3)
#
# web, daemon and the one-shot embed step connect to Postgres as the DML-only role zebra_app;
# only the one-shot migrate container gets the owner's (zebra_owner) password. The only host
# folder mounted is the bridge (read-only): the Bedrock token (WZ6) and the optional corporate
# CA (corp-ca.pem). work.env is passed as environment, never mounted.
#
# PATH: an app launches this with a minimal PATH, so /opt/homebrew/bin, /usr/local/bin and
# /usr/bin are prepended below when absent; the `container` / `podman` binary is found there.
#
# Settings (environment; defaults in brackets):
#   ZEBRA_WORK_RUNTIME     container | podman                                    [container]
#   ZEBRA_WORK_PREFIX      name prefix of containers, network, volumes, images  [zebra]
#   ZEBRA_WORK_PORT        host port, bound to 127.0.0.1 only                    [8100]
#   ZEBRA_WORK_HOME        state folder: work.env, db.env, run/, bridge/, data/        [macOS: ~/Library/
#                          Application Support/ZebraWork; elsewhere ~/.local/share/zebra-work]
#   ZEBRA_WORK_ENV         the owner's settings file                             [$HOME/work.env]
#   ZEBRA_WORK_BRIDGE      read-only bridge folder                               [$HOME/bridge]
#   ZEBRA_WORK_SRC         Zebra source checkout to build from                   [this repo]
#   ZEBRA_WORK_EXT_NETWORK the runtime's network with a route out                [default|podman]
#   ZEBRA_WORK_HEALTH_TIMEOUT  seconds to wait for /api/health/                  [180]
#   ZEBRA_WORK_EMBED_CMD   manage.py command that backfills embeddings (#306)    [load_embedding_model]
#   ZEBRA_WORK_EGRESS_DNS  resolvers for zebra-egress (an internal network's DNS does not
#                          forward)                [podman: the host's; container: runtime's]
set -euo pipefail

for _d in /usr/bin /usr/local/bin /opt/homebrew/bin; do   # homebrew ends up first
  case ":$PATH:" in *":$_d:"*) ;; *) PATH="$_d:$PATH" ;; esac
done
export PATH

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME="${ZEBRA_WORK_RUNTIME:-container}"
case "$RUNTIME" in
  container | podman) ;;
  *) echo "ZEBRA_WORK_RUNTIME must be container or podman, not '$RUNTIME'" >&2; exit 2 ;;
esac
RT="${ZEBRA_WORK_RUNTIME_BIN:-$RUNTIME}"   # tests point this at a stub
P="${ZEBRA_WORK_PREFIX:-zebra}"
PORT="${ZEBRA_WORK_PORT:-8100}"
if [ -n "${ZEBRA_WORK_HOME:-}" ]; then
  WORK_HOME="$ZEBRA_WORK_HOME"
elif [ "$(uname -s)" = Darwin ]; then
  WORK_HOME="$HOME/Library/Application Support/ZebraWork"
else
  WORK_HOME="$HOME/.local/share/zebra-work"
fi
ENV_FILE="${ZEBRA_WORK_ENV:-$WORK_HOME/work.env}"
BRIDGE="${ZEBRA_WORK_BRIDGE:-$WORK_HOME/bridge}"
SRC="${ZEBRA_WORK_SRC:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
if [ "$RUNTIME" = podman ]; then EXT_NET_DEFAULT=podman; else EXT_NET_DEFAULT=default; fi
EXT_NET="${ZEBRA_WORK_EXT_NETWORK:-$EXT_NET_DEFAULT}"
HEALTH_TIMEOUT="${ZEBRA_WORK_HEALTH_TIMEOUT:-180}"
EMBED_CMD="${ZEBRA_WORK_EMBED_CMD:-load_embedding_model}"
if [ -n "${ZEBRA_WORK_EGRESS_DNS+set}" ]; then
  EGRESS_DNS="$ZEBRA_WORK_EGRESS_DNS"
elif [ "$RUNTIME" = podman ]; then
  # Podman's DNS on an --internal network answers container names only, and it would be the
  # egress container's first resolver: give egress the host's upstream resolvers first.
  EGRESS_DNS="$(awk '$1 == "nameserver" && $2 !~ /^127\./ && $2 != "::1" {print $2}' \
                /etc/resolv.conf 2>/dev/null | tr '\n' ' ')"
else
  EGRESS_DNS=""
fi

DB_ENV="$WORK_HOME/db.env"     # generated secrets (0600): DB passwords, Django secret key
RUN_DIR="$WORK_HOME/run"       # generated per-container env files (0600)
NET="$P-int"
APP_IMAGE="$P-app"             # :current, :previous, :candidate
EGRESS_IMAGE="$P-egress:current"
# pgvector/pgvector:pg17, multi-arch index (arm64 + amd64); bump deliberately.
PG_IMAGE="docker.io/pgvector/pgvector:pg17@sha256:b513c48566e4777cd3370451400000c78eda6a08131d68f4c31d4a76f27bd8fd"
VOL_PG="$P-pgdata"
# Library and Commons keys are host folders (bind mounts), not named volumes: web and daemon
# both mount them, and Apple container attaches a named volume (an ext4 image) to one VM only.
DIR_LIBRARY="$WORK_HOME/data/library"
DIR_KEYS="$WORK_HOME/data/commons-keys"
C_PG="$P-pg"
C_EGRESS="$P-egress"
C_WEB="$P-web"
C_DAEMON="$P-daemon"
DB_NAME=zebra
DB_OWNER=zebra_owner
DB_APP=zebra_app
# Inside the app image
LIBRARY_DIR=/root/.zebra/workflows
KEYS_DIR=/root/.zebra-agent/commons-keys

log() { printf '== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
rt() { "$RT" "$@"; }

# --- runtime abstraction ------------------------------------------------------------------
# Everything that differs between Apple `container` and Podman is in this block.

runtime_ready() {
  command -v "$RT" >/dev/null 2>&1 || die "'$RT' not found (ZEBRA_WORK_RUNTIME=$RUNTIME)"
  if [ "$RUNTIME" = container ]; then
    rt system status >/dev/null 2>&1 || rt system start
  fi
}

exists_network() { rt network inspect "$1" >/dev/null 2>&1; }
exists_volume() { rt volume inspect "$1" >/dev/null 2>&1; }
exists_image() { rt image inspect "$1" >/dev/null 2>&1; }
exists_container() { rt inspect "$1" >/dev/null 2>&1; }

is_running() {
  local out
  out="$(rt inspect "$1" 2>/dev/null)" || return 1
  # podman: "Running": true / "Status": "running"; container: "state": "running"
  printf '%s' "$out" | tr -d ' \n' | grep -Eqi '"(state|status)":"running"|"running":true'
}

remove_container() {  # stop and delete if present
  if exists_container "$1"; then
    rt stop "$1" >/dev/null 2>&1 || true
    rt rm -f "$1" >/dev/null 2>&1 || true
  fi
}

image_id() { rt image inspect "$1" 2>/dev/null | tr -d ' \n' | grep -Eo '"(Id|digest)":"[^"]+"' | head -1 | cut -d'"' -f4; }

# The address another container uses to reach $1 on $NET. Podman resolves container names on a
# user network; Apple `container` does not resolve bare names on a custom network yet
# (apple/container#1809), so we use the container's IPv4 address on $NET.
addr_of() {
  if [ "$RUNTIME" = podman ]; then
    printf '%s' "$1"
    return
  fi
  local json ip
  json="$(rt inspect "$1")"
  ip="$(printf '%s' "$json" | tr -d ' \n' \
        | grep -Eo '\{[^{}]*"network":"'"$NET"'"[^{}]*\}' \
        | grep -Eo '"ipv4Address":"[0-9.]+' | head -1 | cut -d'"' -f4)"
  [ -n "$ip" ] || die "no address for $1 on $NET (container inspect $1)"
  printf '%s' "$ip"
}

# --- files --------------------------------------------------------------------------------

rand() { openssl rand -hex "${1:-24}"; }

env_value() {  # env_value KEY FILE: the last KEY=value in FILE (no shell expansion)
  [ -f "$2" ] || return 0
  grep -E "^[[:space:]]*$1=" "$2" | tail -1 | sed -E "s/^[[:space:]]*$1=//" || true
}

ensure_dirs() {
  mkdir -p "$WORK_HOME" "$RUN_DIR" "$BRIDGE"
  chmod 700 "$WORK_HOME" "$RUN_DIR" "$BRIDGE"
  [ -f "$ENV_FILE" ] || die "no $ENV_FILE: copy deploy/mac-container/work.env.example there and edit it"
}

ensure_secrets() {
  [ -s "$DB_ENV" ] && return 0
  log "Generating database passwords and Django secret key in $DB_ENV"
  (
    umask 077
    {
      echo "# Generated by zebra-work.sh; keep it with your backups of the pgdata volume."
      echo "POSTGRES_PASSWORD=$(rand)"
      echo "ZEBRA_PG_OWNER_PASSWORD=$(rand)"
      echo "ZEBRA_PG_APP_PASSWORD=$(rand)"
      echo "DJANGO_SECRET_KEY=$(rand 48)"
    } > "$DB_ENV"
  )
}

# Write the per-container env files: the owner's work.env first, then what the sandbox needs
# (last value wins in both runtimes). Secrets travel only in these 0600 files.
write_env_files() {
  local pg_host=$1 proxy_host=$2 proxy no_proxy
  proxy="http://$proxy_host:3128"
  no_proxy="$pg_host,localhost,127.0.0.1"
  (
    umask 077
    {
      grep -vE '^[[:space:]]*(#|$)' "$ENV_FILE"
      echo "DJANGO_SECRET_KEY=$(env_value DJANGO_SECRET_KEY "$DB_ENV")"
      echo "DJANGO_DEBUG=0"
      echo "DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1"
      echo "CSRF_TRUSTED_ORIGINS=http://localhost:$PORT"
      echo "WEBAUTHN_RP_ID=localhost"
      echo "WEBAUTHN_ORIGIN=http://localhost:$PORT"
      echo "ZEBRA_DB_ENGINE=postgresql"
      echo "PGHOST=$pg_host"
      echo "PGPORT=5432"
      echo "PGDATABASE=$DB_NAME"
      echo "PGUSER=$DB_APP"
      echo "PGPASSWORD=$(env_value ZEBRA_PG_APP_PASSWORD "$DB_ENV")"
      echo "ZEBRA_DAEMON_AUTO_START=0"
      echo "ZEBRA_SKIP_SETUP=1"
      echo "ZEBRA_LOG_FILES=0"
      echo "HTTPS_PROXY=$proxy"
      echo "HTTP_PROXY=$proxy"
      echo "https_proxy=$proxy"
      echo "http_proxy=$proxy"
      echo "NO_PROXY=$no_proxy"
      echo "no_proxy=$no_proxy"
      if [ -f "$BRIDGE/corp-ca.pem" ]; then echo "ZEBRA_EXTRA_CA_FILE=/bridge/corp-ca.pem"; fi
      if [ -z "$(env_value ZEBRA_BEDROCK_TOKEN_FILE "$ENV_FILE")" ]; then
        echo "ZEBRA_BEDROCK_TOKEN_FILE=/bridge/bedrock-token"
      fi
    } > "$RUN_DIR/app.env"
    {
      cat "$RUN_DIR/app.env"
      echo "ZEBRA_PG_MIGRATE_USER=$DB_OWNER"
      echo "ZEBRA_PG_MIGRATE_PASSWORD=$(env_value ZEBRA_PG_OWNER_PASSWORD "$DB_ENV")"
    } > "$RUN_DIR/migrate.env"
    {
      echo "ZEBRA_EGRESS_ALLOW=$(env_value ZEBRA_EGRESS_ALLOW "$ENV_FILE")"
      local parent
      parent="$(env_value ZEBRA_EGRESS_PARENT_PROXY "$ENV_FILE")"
      if [ -n "$parent" ]; then echo "ZEBRA_EGRESS_PARENT_PROXY=$parent"; fi
    } > "$RUN_DIR/egress.env"
    echo "POSTGRES_PASSWORD=$(env_value POSTGRES_PASSWORD "$DB_ENV")" > "$RUN_DIR/pg.env"
  )
}

# --- images -------------------------------------------------------------------------------

build_app() {  # build_app TAG
  [ -f "$SRC/Dockerfile" ] || die "no Dockerfile in $SRC (set ZEBRA_WORK_SRC)"
  if [ ! -f "$SRC/version.json" ] || grep -q '"source": "zebra-work.sh"' "$SRC/version.json"; then
    # The image COPYs version.json (CI writes it). A checkout without one gets a minimal file,
    # refreshed on every build so the footer shows the commit that was built.
    printf '{"short_hash": "%s", "source": "zebra-work.sh"}\n' \
      "$(cd "$SRC" && git rev-parse --short HEAD 2>/dev/null || echo unknown)" > "$SRC/version.json"
  fi
  log "Building $APP_IMAGE:$1 from $SRC"
  rt build -t "$APP_IMAGE:$1" -f "$SRC/Dockerfile" "$SRC"
}

ensure_images() {
  exists_image "$APP_IMAGE:current" || { build_app current; }
  if ! exists_image "$EGRESS_IMAGE"; then
    log "Building $EGRESS_IMAGE"
    rt build -t "$EGRESS_IMAGE" -f "$SRC/deploy/mac-container/egress/Containerfile" \
      "$SRC/deploy/mac-container/egress"
  fi
  exists_image "$PG_IMAGE" || rt image pull "$PG_IMAGE"
}

# --- containers ---------------------------------------------------------------------------

ensure_network_and_volumes() {
  if ! exists_network "$NET"; then
    log "Creating internal network $NET"
    rt network create --internal "$NET" >/dev/null
  fi
  exists_volume "$VOL_PG" || { log "Creating volume $VOL_PG"; rt volume create "$VOL_PG" >/dev/null; }
  (umask 077; mkdir -p "$DIR_LIBRARY" "$DIR_KEYS")
  chmod 700 "$DIR_KEYS"
}

start_pg() {
  if ! is_running "$C_PG"; then
    remove_container "$C_PG"
    log "Starting $C_PG"
    # PGDATA in a subfolder: a fresh block volume has lost+found at its root.
    rt run -d --rm --name "$C_PG" --network "$NET" \
      -v "$VOL_PG:/var/lib/postgresql/data" -e PGDATA=/var/lib/postgresql/data/pgdata \
      --env-file "$RUN_DIR/pg.env" "$PG_IMAGE" >/dev/null
  fi
  local i
  for i in $(seq 90); do
    # TCP check: the image's first-start init server listens on the socket only
    rt exec "$C_PG" pg_isready -q -h 127.0.0.1 -U postgres >/dev/null 2>&1 && break
    sleep 1
  done
  rt exec "$C_PG" pg_isready -q -h 127.0.0.1 -U postgres >/dev/null 2>&1 || die "$C_PG not ready"
  log "Applying least-privilege roles ($DB_OWNER, $DB_APP)"
  {
    printf '\\set owner_pw %s\n' "$(env_value ZEBRA_PG_OWNER_PASSWORD "$DB_ENV")"
    printf '\\set app_pw %s\n' "$(env_value ZEBRA_PG_APP_PASSWORD "$DB_ENV")"
    cat "$SCRIPT_DIR/pg/roles.sql"
  } | rt exec -i "$C_PG" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -f - >/dev/null
}

start_egress() {
  remove_container "$C_EGRESS"
  log "Starting $C_EGRESS (allowlist: $(env_value ZEBRA_EGRESS_ALLOW "$ENV_FILE"))"
  local extra=() dns
  if [ -d "$WORK_HOME/allowlist.d" ]; then
    extra+=(-v "$WORK_HOME/allowlist.d:/etc/squid/allowlist.d:ro")
  fi
  for dns in ${EGRESS_DNS//,/ }; do extra+=(--dns "$dns"); done
  rt run -d --rm --name "$C_EGRESS" --network "$NET" --network "$EXT_NET" \
    --env-file "$RUN_DIR/egress.env" ${extra[@]+"${extra[@]}"} "$EGRESS_IMAGE" >/dev/null
}

# Common flags of every app container: internal network only, read-only root with tmpfs,
# generated env file, the read-only bridge and the library and key folders.
app_flags() {  # app_flags ENV_FILE
  printf '%s\n' --network "$NET" --read-only --tmpfs /tmp --tmpfs /app/workspace \
    --env-file "$1" -v "$BRIDGE:/bridge:ro" \
    -v "$DIR_LIBRARY:$LIBRARY_DIR" -v "$DIR_KEYS:$KEYS_DIR"
}

run_oneshot() {  # run_oneshot NAME ENV_FILE manage.py-args...
  local name=$1 env=$2 flags=()
  shift 2
  while IFS= read -r f; do flags+=("$f"); done < <(app_flags "$env")
  remove_container "$name"
  rt run --rm --name "$name" "${flags[@]}" --entrypoint /app/docker/with-extra-ca.sh \
    "$APP_IMAGE:current" python zebra-agent-web/manage.py "$@"
}

migrate() {
  log "Migrating as $DB_OWNER (one-shot $P-migrate)"
  run_oneshot "$P-migrate" "$RUN_DIR/migrate.env" migrate --noinput
}

embed() {
  log "Embeddings backfill as $DB_APP (one-shot $P-embed: manage.py $EMBED_CMD)"
  run_oneshot "$P-embed" "$RUN_DIR/app.env" "$EMBED_CMD" \
    || echo "WARNING: embeddings backfill failed; memory search uses keyword ranking" >&2
}

start_web() {
  local flags=()
  while IFS= read -r f; do flags+=("$f"); done < <(app_flags "$RUN_DIR/app.env")
  remove_container "$C_WEB"
  log "Starting $C_WEB on 127.0.0.1:$PORT"
  # The entrypoint applies the extra CA, skips setup (ZEBRA_SKIP_SETUP=1) and runs daphne.
  rt run -d --rm --name "$C_WEB" "${flags[@]}" -p "127.0.0.1:$PORT:8000" \
    "$APP_IMAGE:current" >/dev/null
}

start_daemon() {
  local flags=()
  while IFS= read -r f; do flags+=("$f"); done < <(app_flags "$RUN_DIR/app.env")
  remove_container "$C_DAEMON"
  log "Starting $C_DAEMON"
  # Through with-extra-ca.sh, so the corporate CA reaches the daemon too (#341).
  rt run -d --rm --name "$C_DAEMON" "${flags[@]}" --entrypoint /app/docker/with-extra-ca.sh \
    "$APP_IMAGE:current" python zebra-agent-web/manage.py run_daemon >/dev/null
}

health() {
  local i code
  for i in $(seq "$HEALTH_TIMEOUT"); do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 \
            "http://127.0.0.1:$PORT/api/health/" 2>/dev/null || true)"
    if [ "$code" = 200 ]; then
      log "Healthy: http://127.0.0.1:$PORT/api/health/ 200"
      return 0
    fi
    is_running "$C_WEB" || break
    sleep 1
  done
  echo "health check failed (last HTTP status: ${code:-none})" >&2
  rt logs "$C_WEB" 2>&1 | tail -20 >&2 || true
  return 1
}

prepare() {  # everything up to (and including) migrate
  runtime_ready
  ensure_dirs
  ensure_secrets
  ensure_images
  ensure_network_and_volumes
  write_env_files "$C_PG" "$C_EGRESS"   # pg.env / egress.env do not depend on addresses
  start_pg
  start_egress
  write_env_files "$(addr_of "$C_PG")" "$(addr_of "$C_EGRESS")"
}

stop_app() {
  remove_container "$C_DAEMON"   # daemon first: never two daemons, never one on an old schema
  remove_container "$C_WEB"
}

# --- commands -----------------------------------------------------------------------------

port_free() {  # nothing listens on 127.0.0.1:$PORT (bash /dev/tcp; macOS bash 3.2 has it)
  ! (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null
}

cmd_up() {
  prepare
  stop_app
  port_free || die "127.0.0.1:$PORT is in use by another program; set ZEBRA_WORK_PORT"
  migrate
  embed
  start_web
  health || die "web is not healthy; see '$RT logs $C_WEB'"
  start_daemon
  log "Zebra is up: http://localhost:$PORT/"
}

cmd_restart() {
  if [ "${1:-}" != daemon ]; then
    cmd_up
    return
  fi
  # Only the daemon, e.g. after pairing (WZ5): web stays up, same env and addresses.
  runtime_ready
  [ -s "$RUN_DIR/app.env" ] || die "no $RUN_DIR/app.env: run 'zebra-work.sh up' first"
  is_running "$C_WEB" || die "$C_WEB is not running: run 'zebra-work.sh up'"
  start_daemon
  log "Daemon restarted"
}

cmd_down() {
  log "Stopping"
  stop_app
  remove_container "$C_EGRESS"
  remove_container "$C_PG"
}

cmd_upgrade() {
  local ref=""
  if [ "${1:-}" = --image ]; then ref=${2:?--image needs an image reference}; fi
  runtime_ready
  ensure_dirs
  if [ -n "$ref" ]; then
    exists_image "$ref" || rt image pull "$ref"
    rt image tag "$ref" "$APP_IMAGE:candidate"
    # A fresh install (the tray app, no source checkout) has no :current to keep: use the pulled
    # image instead of building one from a Dockerfile that is not there.
    exists_image "$APP_IMAGE:current" || rt image tag "$ref" "$APP_IMAGE:current"
  else
    build_app candidate
  fi
  if exists_image "$APP_IMAGE:current"; then
    rt image tag "$APP_IMAGE:current" "$APP_IMAGE:previous"
  fi
  prepare
  # Migrations only go forward: keep a dump to restore if :previous cannot run on the new schema.
  cmd_backup "$WORK_HOME/backups/pre-upgrade-$(date -u +%Y%m%dT%H%M%SZ)" >/dev/null
  stop_app
  port_free || die "127.0.0.1:$PORT is in use by another program; set ZEBRA_WORK_PORT"
  rt image tag "$APP_IMAGE:candidate" "$APP_IMAGE:current"
  if migrate && embed && start_web && health; then
    start_daemon
    log "Upgraded; the old image is $APP_IMAGE:previous"
    return 0
  fi
  log "ROLLBACK to $APP_IMAGE:previous"
  stop_app
  exists_image "$APP_IMAGE:previous" || die "upgrade failed and there is no :previous image"
  rt image tag "$APP_IMAGE:previous" "$APP_IMAGE:current"
  start_web
  health || die "rollback is not healthy either; see '$RT logs $C_WEB'"
  start_daemon
  die "upgrade failed its health check; rolled back to the previous image"
}

cmd_status() {
  local c v
  echo "runtime: $RUNTIME   prefix: $P   port: 127.0.0.1:$PORT   home: $WORK_HOME"
  for c in "$C_PG" "$C_EGRESS" "$C_WEB" "$C_DAEMON"; do
    if is_running "$c"; then echo "  $c: running"; else echo "  $c: stopped"; fi
  done
  for v in current previous; do
    if exists_image "$APP_IMAGE:$v"; then echo "  image $APP_IMAGE:$v: $(image_id "$APP_IMAGE:$v")"; fi
  done
  if exists_volume "$VOL_PG"; then echo "  volume $VOL_PG: present"; else echo "  volume $VOL_PG: missing"; fi
  for v in "$DIR_LIBRARY" "$DIR_KEYS"; do
    if [ -d "$v" ]; then echo "  folder $v: present"; else echo "  folder $v: missing"; fi
  done
  if curl -sf --max-time 3 "http://127.0.0.1:$PORT/api/health/" >/dev/null 2>&1; then
    echo "  health: 200"
  else
    echo "  health: not answering"
    return 1
  fi
}

json_str() {  # json_str VALUE: a JSON string literal (backslash and quote escaped)
  local v=${1//\\/\\\\}
  printf '"%s"' "${v//\"/\\\"}"
}

cmd_status_json() {
  local c state=() img cur=null prev=null health=false vol=false id
  for c in "$C_PG" "$C_EGRESS" "$C_WEB" "$C_DAEMON"; do
    if is_running "$c"; then state+=(running); else state+=(stopped); fi
  done
  for img in current previous; do
    id=null
    if exists_image "$APP_IMAGE:$img"; then id="$(json_str "$(image_id "$APP_IMAGE:$img")")"; fi
    if [ "$img" = current ]; then cur=$id; else prev=$id; fi
  done
  if exists_volume "$VOL_PG"; then vol=true; fi
  if curl -sf --max-time 3 "http://127.0.0.1:$PORT/api/health/" >/dev/null 2>&1; then health=true; fi
  printf '{"runtime": %s, "prefix": %s, "port": %s, "home": %s, ' \
    "$(json_str "$RUNTIME")" "$(json_str "$P")" "$PORT" "$(json_str "$WORK_HOME")"
  printf '"containers": {"pg": "%s", "egress": "%s", "web": "%s", "daemon": "%s"}, ' \
    "${state[0]}" "${state[1]}" "${state[2]}" "${state[3]}"
  printf '"images": {"current": %s, "previous": %s}, "volume_pg": %s, "health": %s}\n' \
    "$cur" "$prev" "$vol" "$health"
}

tar_dir() {  # tar_dir DIR OUTFILE: a gzip tarball of a data folder
  tar -C "$1" -czf "$2" .
}

cmd_backup() {
  local dir=${1:-$WORK_HOME/backups/$(date -u +%Y%m%dT%H%M%SZ)}
  runtime_ready
  is_running "$C_PG" || die "$C_PG is not running: run 'zebra-work.sh up' first"
  (umask 077; mkdir -p "$dir")
  chmod 700 "$dir"
  log "Backing up to $dir"
  (
    umask 077
    rt exec "$C_PG" pg_dump -U postgres -Fc "$DB_NAME" > "$dir/zebra.pgdump"
    tar_dir "$DIR_LIBRARY" "$dir/library.tar.gz"
    # The Commons secret keys (the Zebra and device nsec): treat this file like a password.
    tar_dir "$DIR_KEYS" "$dir/commons-keys.tar.gz"
  )
  [ -s "$dir/zebra.pgdump" ] || die "empty database dump"
  ls -l "$dir"
}

untar_dir() {  # untar_dir DIR INFILE: replace a data folder's content with a tarball
  mkdir -p "$1"
  find "$1" -mindepth 1 -delete
  tar -xzf "$2" -C "$1"
}

cmd_restore() {
  local dir=${1:?restore needs the backup folder}
  local f
  for f in zebra.pgdump library.tar.gz commons-keys.tar.gz; do
    [ -s "$dir/$f" ] || die "$dir/$f is missing"
  done
  prepare
  stop_app
  log "Restoring the database from $dir (replaces the current one)"
  rt exec "$C_PG" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres \
    -c "DROP DATABASE IF EXISTS $DB_NAME WITH (FORCE)" >/dev/null
  start_pg   # roles.sql re-creates the empty database, owned by $DB_OWNER
  # Objects become the owner's (--no-owner --role); grants come from roles.sql (--no-acl). The
  # vector extension is skipped: roles.sql created it as the superuser, and the owner may not
  # touch it (COMMENT ON EXTENSION would fail).
  rt exec -i "$C_PG" sh -c 'f=/tmp/zebra-restore; cat > "$f.dump" \
    && pg_restore -l "$f.dump" | grep -v " EXTENSION " > "$f.list" \
    && pg_restore -U postgres -d "$1" --exit-on-error --no-owner --no-acl --role="$2" \
         -L "$f.list" "$f.dump"; rc=$?; rm -f "$f.dump" "$f.list"; exit $rc' \
    restore "$DB_NAME" "$DB_OWNER" < "$dir/zebra.pgdump"
  start_pg   # re-apply the app role's grants to the restored tables
  log "Restoring the library and the Commons keys"
  untar_dir "$DIR_LIBRARY" "$dir/library.tar.gz"
  untar_dir "$DIR_KEYS" "$dir/commons-keys.tar.gz"
  cmd_up
}

cmd_uninstall() {
  local purge=0
  if [ "${1:-}" = --purge ]; then purge=1; fi
  runtime_ready
  cmd_down
  remove_container "$P-migrate"
  remove_container "$P-embed"
  if exists_network "$NET"; then rt network rm "$NET" >/dev/null 2>&1 || true; fi
  local i
  for i in "$APP_IMAGE:current" "$APP_IMAGE:previous" "$APP_IMAGE:candidate" "$EGRESS_IMAGE"; do
    if exists_image "$i"; then rt image rm "$i" >/dev/null 2>&1 || true; fi
  done
  rm -rf "$RUN_DIR"
  if [ "$purge" = 1 ]; then
    log "Purging volume $VOL_PG, folders $DIR_LIBRARY $DIR_KEYS and $DB_ENV"
    if exists_volume "$VOL_PG"; then rt volume rm "$VOL_PG" >/dev/null; fi
    rm -rf "$DIR_LIBRARY" "$DIR_KEYS"
    rm -f "$DB_ENV"
  else
    log "Data kept (volume $VOL_PG, folders $DIR_LIBRARY $DIR_KEYS); 'uninstall --purge' removes it"
  fi
  log "Uninstalled. work.env, bridge/ and backups/ in $WORK_HOME are left for you to remove."
}

main() {
  local cmd=${1:-}
  shift || true
  case "$cmd" in
    up) cmd_up ;;
    down) runtime_ready; cmd_down ;;
    restart) cmd_restart "$@" ;;
    upgrade) cmd_upgrade "$@" ;;
    status)
      runtime_ready
      if [ "${1:-}" = --json ]; then cmd_status_json; else cmd_status; fi ;;
    backup) cmd_backup "$@" ;;
    restore) cmd_restore "$@" ;;
    uninstall) cmd_uninstall "$@" ;;
    *) sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; [ -z "$cmd" ] || exit 2 ;;
  esac
}

main "$@"
