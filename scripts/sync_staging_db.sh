#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SANITIZE_SCRIPT="${SCRIPT_DIR}/sanitize_staging_db.py"
DEFAULT_STAGING_VOLUME="health-coach-staging_health-coach-data"

PROD_CONTAINER="${PROD_CONTAINER:-health-coach-bot}"
STAGING_CONTAINER="${STAGING_CONTAINER:-health-coach-bot-staging}"
PROD_VOLUME="${PROD_VOLUME:-}"
STAGING_VOLUME="${STAGING_VOLUME:-}"
STAGING_ENV_FILE="${STAGING_ENV_FILE:-.env.staging}"
ADMIN_TELEGRAM_USER_ID="${ADMIN_TELEGRAM_USER_ID:-}"
HELPER_IMAGE="${HELPER_IMAGE:-}"
DB_FILENAME="${DB_FILENAME:-health_coach.db}"

MODE="snapshot"
STOP_POLICY="refuse"
TMP_DIR=""

usage() {
  cat <<'EOF'
Usage: scripts/sync_staging_db.sh [--reset] [--restart | --stop] [-h | --help]

Synchronize a sanitized online SQLite snapshot from production into the
isolated staging Docker volume, or wipe staging for a clean-slate reset.

Modes:
  (default)    Online WAL-safe backup from production, keep only
               ADMIN_TELEGRAM_USER_ID (/llm, /auth, /profile) with
               weekly_summary_enabled=0, purge queues/drafts/history, VACUUM,
               and swap cleanly into the staging volume.
  --reset      Wipe health_coach.db* and media_cache/ in the staging volume so
               the next startup initializes an empty database.

Running staging container behavior:
  (default)    Refuse to modify the staging volume while the staging container
               is running.
  --restart    Stop the staging container before swap/reset, then start it
               again afterward (only if it was running).
  --stop       Stop the staging container before swap/reset and leave it
               stopped.

Environment overrides:
  PROD_CONTAINER          Default: health-coach-bot
  STAGING_CONTAINER       Default: health-coach-bot-staging
  PROD_VOLUME             Default: auto-detected from PROD_CONTAINER (/app/data)
  STAGING_VOLUME          Default: auto-detected or health-coach-staging_health-coach-data
  STAGING_ENV_FILE        Default: .env.staging
  ADMIN_TELEGRAM_USER_ID  Default: read safely from STAGING_ENV_FILE
  HELPER_IMAGE            Default: PROD/STAGING image or python:3.15-slim
  DB_FILENAME             Default: health_coach.db
EOF
}

cleanup() {
  if [[ -n "${TMP_DIR}" && -d "${TMP_DIR}" ]]; then
    rm -rf "${TMP_DIR}"
  fi
}
trap cleanup EXIT

fail() {
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

container_exists() {
  docker container inspect "$1" >/dev/null 2>&1
}

container_is_running() {
  local running
  running="$(docker container inspect -f '{{.State.Running}}' "$1" 2>/dev/null || true)"
  [[ "${running}" == "true" ]]
}

detect_container_volume() {
  local container="$1"
  if ! container_exists "${container}"; then
    return 0
  fi
  docker container inspect \
    -f '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Name}}{{end}}{{end}}' \
    "${container}" 2>/dev/null || true
}

volume_exists() {
  docker volume inspect "$1" >/dev/null 2>&1
}

ensure_staging_volume() {
  local vol="$1"
  if volume_exists "${vol}"; then
    return 0
  fi
  if [[ "${vol}" == "${DEFAULT_STAGING_VOLUME}" ]]; then
    docker volume create \
      --label "com.docker.compose.project=health-coach-staging" \
      --label "com.docker.compose.volume=health-coach-data" \
      "${vol}" >/dev/null
  else
    docker volume create "${vol}" >/dev/null
  fi
}

read_admin_id_from_env() {
  local env_file="$1"
  local line key value
  [[ -f "${env_file}" ]] || fail "ADMIN_TELEGRAM_USER_ID is not set and '${env_file}' was not found."

  local found=""
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    # Trim leading whitespace.
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    [[ "${line}" == *=* ]] || continue
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "${key}" == "ADMIN_TELEGRAM_USER_ID" ]] || continue

    value="${line#*=}"
    value="${value#"${value%%[![:space:]]*}"}"
    if [[ "${value}" == \"* ]]; then
      value="${value#\"}"
      value="${value%%\"*}"
    elif [[ "${value}" == \'* ]]; then
      value="${value#\'}"
      value="${value%%\'*}"
    else
      value="${value%%#*}"
    fi
    value="${value%"${value##*[![:space:]]}"}"
    found="${value}"
  done < "${env_file}"

  printf '%s' "${found}"
}

assert_distinct_containers() {
  if [[ "${PROD_CONTAINER}" == "${STAGING_CONTAINER}" ]]; then
    fail "STAGING_CONTAINER and PROD_CONTAINER must not be the same container ('${STAGING_CONTAINER}')."
  fi
}

assert_distinct_volumes() {
  if [[ -n "${PROD_VOLUME}" && -n "${STAGING_VOLUME}" && "${STAGING_VOLUME}" == "${PROD_VOLUME}" ]]; then
    fail "STAGING_VOLUME and PROD_VOLUME must not be the same volume ('${STAGING_VOLUME}')."
  fi
}

assert_safe_staging_volume_project() {
  local vol="$1"
  if ! volume_exists "${vol}"; then
    return 0
  fi
  local project
  project="$(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}' "${vol}" 2>/dev/null || true)"
  if [[ -n "${project}" && "${project}" != "health-coach-staging" ]]; then
    fail "Refusing to modify volume '${vol}' belonging to Compose project '${project}' (expected 'health-coach-staging')."
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --reset)
      MODE="reset"
      shift
      ;;
    --restart)
      if [[ "${STOP_POLICY}" == "stop" ]]; then
        printf 'Error: --restart and --stop cannot be used together.\n' >&2
        exit 2
      fi
      STOP_POLICY="restart"
      shift
      ;;
    --stop)
      if [[ "${STOP_POLICY}" == "restart" ]]; then
        printf 'Error: --restart and --stop cannot be used together.\n' >&2
        exit 2
      fi
      STOP_POLICY="stop"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Error: unknown argument: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

assert_distinct_containers
assert_distinct_volumes

if [[ "${MODE}" == "snapshot" ]]; then
  [[ -f "${SANITIZE_SCRIPT}" ]] || fail "Sanitizer script not found: ${SANITIZE_SCRIPT}"
  if [[ -z "${ADMIN_TELEGRAM_USER_ID}" ]]; then
    ADMIN_TELEGRAM_USER_ID="$(read_admin_id_from_env "${STAGING_ENV_FILE}")"
  fi
  if [[ ! "${ADMIN_TELEGRAM_USER_ID}" =~ ^[1-9][0-9]*$ ]]; then
    fail "ADMIN_TELEGRAM_USER_ID must be a positive integer (check env override or ${STAGING_ENV_FILE})."
  fi
fi

command -v docker >/dev/null 2>&1 || fail "Docker CLI is required but was not found on PATH."
docker info >/dev/null 2>&1 || fail "Docker daemon is not reachable."

if [[ -z "${STAGING_VOLUME}" ]]; then
  STAGING_VOLUME="$(detect_container_volume "${STAGING_CONTAINER}")"
  STAGING_VOLUME="${STAGING_VOLUME:-${DEFAULT_STAGING_VOLUME}}"
fi

if [[ -z "${PROD_VOLUME}" ]]; then
  PROD_VOLUME="$(detect_container_volume "${PROD_CONTAINER}")"
  if [[ -z "${PROD_VOLUME}" ]]; then
    mapfile -t candidate_volumes < <(
      docker volume ls --format '{{.Name}}' |
        grep -E '(^|_)health-coach-data$' |
        grep -vxF "${STAGING_VOLUME}" || true
    )
    if [[ "${#candidate_volumes[@]}" -eq 1 ]]; then
      PROD_VOLUME="${candidate_volumes[0]}"
    fi
  fi
fi

assert_distinct_volumes
assert_safe_staging_volume_project "${STAGING_VOLUME}"

STAGING_WAS_RUNNING="false"
if container_is_running "${STAGING_CONTAINER}"; then
  STAGING_WAS_RUNNING="true"
  if [[ "${STOP_POLICY}" == "refuse" ]]; then
    fail "Staging container '${STAGING_CONTAINER}' is currently running. Stop it first (docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml stop) or re-run with --restart or --stop."
  fi
fi

if [[ -z "${HELPER_IMAGE}" ]]; then
  if container_exists "${PROD_CONTAINER}"; then
    HELPER_IMAGE="$(docker container inspect -f '{{.Image}}' "${PROD_CONTAINER}")"
  elif container_exists "${STAGING_CONTAINER}"; then
    HELPER_IMAGE="$(docker container inspect -f '{{.Image}}' "${STAGING_CONTAINER}")"
  else
    HELPER_IMAGE="python:3.15-slim"
  fi
fi

stop_staging_if_running() {
  if [[ "${STAGING_WAS_RUNNING}" == "true" ]]; then
    printf 'Stopping staging container %s...\n' "${STAGING_CONTAINER}"
    docker stop "${STAGING_CONTAINER}" >/dev/null
  fi
}

restart_staging_if_requested() {
  if [[ "${STAGING_WAS_RUNNING}" == "true" && "${STOP_POLICY}" == "restart" ]]; then
    printf 'Restarting staging container %s...\n' "${STAGING_CONTAINER}"
    docker start "${STAGING_CONTAINER}" >/dev/null
  fi
}

if [[ "${MODE}" == "reset" ]]; then
  ensure_staging_volume "${STAGING_VOLUME}"
  stop_staging_if_running

  printf 'Resetting staging volume %s...\n' "${STAGING_VOLUME}"
  docker run --rm --user 0:0 \
    -v "${STAGING_VOLUME}:/data" \
    "${HELPER_IMAGE}" \
    python3 -B -c '
import os, shutil, sys
from pathlib import Path

db_name = sys.argv[1]
data_dir = Path("/data")
for suffix in ("", "-wal", "-shm", "-journal"):
    target = data_dir / f"{db_name}{suffix}"
    if target.exists() or target.is_symlink():
        target.unlink()

media_dir = data_dir / "media_cache"
if media_dir.exists() or media_dir.is_symlink():
    if media_dir.is_dir() and not media_dir.is_symlink():
        shutil.rmtree(media_dir)
    else:
        media_dir.unlink()

media_dir.mkdir(parents=True, exist_ok=True)
for path in (data_dir, media_dir):
    os.chown(path, 10001, 10001)
    os.chmod(path, 0o700)
' "${DB_FILENAME}"

  restart_staging_if_requested
  printf 'Staging volume %s reset cleanly.\n' "${STAGING_VOLUME}"
  exit 0
fi

TMP_DIR="$(mktemp -d)"
chmod 700 "${TMP_DIR}"
SNAPSHOT_PATH="${TMP_DIR}/snapshot.db"

if container_is_running "${PROD_CONTAINER}"; then
  printf 'Creating online WAL-safe backup from running container %s...\n' "${PROD_CONTAINER}"
  docker exec "${PROD_CONTAINER}" python3 -B -c '
import contextlib, os, sqlite3, sys, tempfile
from pathlib import Path

os.umask(0o077)
src_path = Path(sys.argv[1])
if not src_path.is_file():
    sys.stderr.write(f"Source database not found: {src_path}\n")
    raise SystemExit(1)

fd, tmp_name = tempfile.mkstemp(prefix="staging_snap_", suffix=".db", dir="/tmp")
os.close(fd)
tmp_path = Path(tmp_name)
try:
    with contextlib.closing(
        sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=10.0)
    ) as src:
        src.execute("PRAGMA busy_timeout = 5000;")
        with contextlib.closing(sqlite3.connect(tmp_path, timeout=10.0)) as dst:
            src.backup(dst)
    with tmp_path.open("rb") as fh:
        while chunk := fh.read(65536):
            sys.stdout.buffer.write(chunk)
finally:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{tmp_path}{suffix}").unlink(missing_ok=True)
' "/app/data/${DB_FILENAME}" > "${SNAPSHOT_PATH}"
else
  [[ -n "${PROD_VOLUME}" ]] || fail "Production container '${PROD_CONTAINER}' is not running and PROD_VOLUME could not be auto-detected."
  volume_exists "${PROD_VOLUME}" || fail "Production volume '${PROD_VOLUME}' does not exist."
  printf 'Creating backup from stopped production volume %s (read-only mount)...\n' "${PROD_VOLUME}"
  docker run --rm --user 0:0 \
    -v "${PROD_VOLUME}:/src:ro" \
    "${HELPER_IMAGE}" \
    python3 -B -c '
import contextlib, os, shutil, sqlite3, sys, tempfile
from pathlib import Path

os.umask(0o077)
src_path = Path(sys.argv[1])
if not src_path.is_file():
    sys.stderr.write(f"Source database not found: {src_path}\n")
    raise SystemExit(1)

with tempfile.TemporaryDirectory(prefix="staging_ro_work_") as work_dir:
    work_path = Path(work_dir)
    local_src = work_path / src_path.name
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{src_path}{suffix}")
        if candidate.is_file():
            shutil.copy2(candidate, Path(f"{local_src}{suffix}"))

    out_path = work_path / "snapshot.db"
    with contextlib.closing(sqlite3.connect(local_src, timeout=10.0)) as src:
        with contextlib.closing(sqlite3.connect(out_path, timeout=10.0)) as dst:
            src.backup(dst)

    with out_path.open("rb") as fh:
        while chunk := fh.read(65536):
            sys.stdout.buffer.write(chunk)
' "/src/${DB_FILENAME}" > "${SNAPSHOT_PATH}"
fi

if [[ ! -s "${SNAPSHOT_PATH}" ]]; then
  fail "Captured snapshot is empty."
fi

SQLITE_MAGIC="$(LC_ALL=C dd if="${SNAPSHOT_PATH}" bs=16 count=1 2>/dev/null | tr -d '\0')"
if [[ "${SQLITE_MAGIC}" != "SQLite format 3" ]]; then
  fail "Captured snapshot does not have a valid SQLite header."
fi

SANITIZE_USER="$(id -u):$(id -g)"
if docker info -f '{{.SecurityOptions}}' 2>/dev/null | grep -q rootless; then
  SANITIZE_USER="0:0"
fi

printf 'Sanitizing snapshot for admin user %s...\n' "${ADMIN_TELEGRAM_USER_ID}"
docker run --rm -i \
  --user "${SANITIZE_USER}" \
  -v "${TMP_DIR}:/work" \
  "${HELPER_IMAGE}" \
  python3 -B - "/work/snapshot.db" "${ADMIN_TELEGRAM_USER_ID}" < "${SANITIZE_SCRIPT}"

ensure_staging_volume "${STAGING_VOLUME}"
stop_staging_if_running

printf 'Installing sanitized snapshot into staging volume %s...\n' "${STAGING_VOLUME}"
docker run --rm --user 0:0 \
  -v "${SNAPSHOT_PATH}:/in/snapshot.db:ro" \
  -v "${STAGING_VOLUME}:/data" \
  "${HELPER_IMAGE}" \
  python3 -B -c '
import os, shutil, sys
from pathlib import Path

os.umask(0o077)
db_name = sys.argv[1]
data_dir = Path("/data")
media_dir = data_dir / "media_cache"
target_db = data_dir / db_name
tmp_db = data_dir / f".{db_name}.tmp"

os.chown(data_dir, 10001, 10001)
os.chmod(data_dir, 0o700)

for suffix in ("", "-wal", "-shm", "-journal"):
    candidate = data_dir / f"{db_name}{suffix}"
    if candidate.exists() or candidate.is_symlink():
        candidate.unlink()

if media_dir.exists() or media_dir.is_symlink():
    if media_dir.is_dir() and not media_dir.is_symlink():
        shutil.rmtree(media_dir)
    else:
        media_dir.unlink()
media_dir.mkdir(parents=True, exist_ok=True)

with Path("/in/snapshot.db").open("rb") as src, tmp_db.open("wb") as dst:
    shutil.copyfileobj(src, dst, length=65536)
    dst.flush()
    os.fsync(dst.fileno())

os.chown(tmp_db, 10001, 10001)
os.chmod(tmp_db, 0o600)
os.replace(tmp_db, target_db)

for path in (data_dir, media_dir):
    os.chown(path, 10001, 10001)
    os.chmod(path, 0o700)
' "${DB_FILENAME}"

restart_staging_if_requested
printf 'Staging snapshot installed in volume %s (10001:10001, dir 0700, db 0600).\n' "${STAGING_VOLUME}"
