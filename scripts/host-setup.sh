#!/usr/bin/env bash
# Host preparation script for whatsapp-mcp on Debian/Ubuntu.
#
# Optional environment overrides:
#   REPO_DIR=/srv/whatsapp-mcp
#   ADMIN_USER=<owner user, defaults to $SUDO_USER>
#   RO_USER=wa-mcp-ro  RO_UID=1002  RO_GID=1002
#   TZ=UTC
#
# Usage:
#   sudo bash /srv/whatsapp-mcp/scripts/host-setup.sh [--install-zram] [--install-backup-timer]
set -euo pipefail

REPO_DIR="${REPO_DIR:-/srv/whatsapp-mcp}"
ADMIN_USER="${ADMIN_USER:-${SUDO_USER:-}}"
RO_USER="${RO_USER:-wa-mcp-ro}"
RO_UID="${RO_UID:-1002}"
RO_GID="${RO_GID:-1002}"
BACKUP_TZ="${TZ:-UTC}"

INSTALL_ZRAM=0
INSTALL_BACKUP=0

for arg in "$@"; do
  case "$arg" in
    --install-zram) INSTALL_ZRAM=1 ;;
    --install-backup-timer) INSTALL_BACKUP=1 ;;
    -h|--help)
      echo "Usage: sudo [ADMIN_USER=user] [REPO_DIR=/srv/whatsapp-mcp] [TZ=UTC] bash $0 [--install-zram] [--install-backup-timer]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)" >&2
  exit 1
fi

if [[ -z "${ADMIN_USER}" || "${ADMIN_USER}" == "root" ]]; then
  echo "Set ADMIN_USER=<non-root-username> (or run via sudo from your non-root account)." >&2
  exit 1
fi

ADMIN_GROUP="$(id -gn "${ADMIN_USER}")"

echo "==> Ensuring non-login system user/group ${RO_USER} (${RO_UID}:${RO_GID})"
if ! getent group "${RO_USER}" >/dev/null 2>&1; then
  groupadd --system --gid "${RO_GID}" "${RO_USER}"
fi
if ! id -u "${RO_USER}" >/dev/null 2>&1; then
  useradd --system --uid "${RO_UID}" --gid "${RO_GID}" \
    --home-dir /nonexistent --shell /usr/sbin/nologin "${RO_USER}"
fi

echo "==> Preparing directory layout & strict permissions under ${REPO_DIR} (owner=${ADMIN_USER}:${ADMIN_GROUP})"
mkdir -p \
  "${REPO_DIR}/config" \
  "${REPO_DIR}/secrets/baileys_auth" \
  "${REPO_DIR}/data/db" \
  "${REPO_DIR}/backups"

# Root directory: 0750 -> other users (e.g. a dedicated AI agent user) cannot traverse
chown "${ADMIN_USER}:${ADMIN_GROUP}" "${REPO_DIR}"
chmod 0750 "${REPO_DIR}"

if [[ -f "${REPO_DIR}/compose.yaml" ]]; then
  chown "${ADMIN_USER}:${ADMIN_GROUP}" "${REPO_DIR}/compose.yaml"
  chmod 0640 "${REPO_DIR}/compose.yaml"
fi

# .env (0600)
if [[ ! -f "${REPO_DIR}/.env" && -f "${REPO_DIR}/.env.example" ]]; then
  cp "${REPO_DIR}/.env.example" "${REPO_DIR}/.env"
  echo "    Created ${REPO_DIR}/.env from .env.example — edit GEMINI_API_KEY & WHATSAPP_MCP_TOKEN!"
fi
if [[ -f "${REPO_DIR}/.env" ]]; then
  chown "${ADMIN_USER}:${ADMIN_GROUP}" "${REPO_DIR}/.env"
  chmod 0600 "${REPO_DIR}/.env"
fi

# config/ (2750 setgid so group stays RO_USER)
if [[ ! -f "${REPO_DIR}/config/allowlist.json" && -f "${REPO_DIR}/config/allowlist.example.json" ]]; then
  cp "${REPO_DIR}/config/allowlist.example.json" "${REPO_DIR}/config/allowlist.json"
  echo "    Initialized fail-closed ${REPO_DIR}/config/allowlist.json (0 allowed_jids)"
fi
chown -R "${ADMIN_USER}:${RO_USER}" "${REPO_DIR}/config"
chmod 2750 "${REPO_DIR}/config"
[[ -f "${REPO_DIR}/config/allowlist.json" ]] && chmod 0640 "${REPO_DIR}/config/allowlist.json"
[[ -f "${REPO_DIR}/config/vocab.txt" ]] && chmod 0644 "${REPO_DIR}/config/vocab.txt"

# secrets/baileys_auth/ (0700 — mounted ONLY in wa-bridge)
chown -R "${ADMIN_USER}:${ADMIN_GROUP}" "${REPO_DIR}/secrets"
chmod 0700 "${REPO_DIR}/secrets" "${REPO_DIR}/secrets/baileys_auth"

# data/db/ (2750 setgid so SQLite files inherit group RO_USER)
chown "${ADMIN_USER}:${RO_USER}" "${REPO_DIR}/data" "${REPO_DIR}/data/db"
chmod 0750 "${REPO_DIR}/data"
chmod 2750 "${REPO_DIR}/data/db"
if [[ -f "${REPO_DIR}/data/db/whatsapp.db" ]]; then
  chown "${ADMIN_USER}:${RO_USER}" "${REPO_DIR}/data/db/whatsapp.db"*
  chmod 0640 "${REPO_DIR}/data/db/whatsapp.db"
  [[ -f "${REPO_DIR}/data/db/whatsapp.db-wal" ]] && chmod 0640 "${REPO_DIR}/data/db/whatsapp.db-wal"
  [[ -f "${REPO_DIR}/data/db/whatsapp.db-shm" ]] && chmod 0660 "${REPO_DIR}/data/db/whatsapp.db-shm"
fi

# backups/ (0700)
chown "${ADMIN_USER}:${ADMIN_GROUP}" "${REPO_DIR}/backups"
chmod 0700 "${REPO_DIR}/backups"
chmod +x "${REPO_DIR}/scripts/backup-db.sh" "${REPO_DIR}/scripts/host-setup.sh"

if [[ "${INSTALL_ZRAM}" -eq 1 ]]; then
  echo "==> Installing and configuring 1.5 GiB zstd zram (priority 100)"
  apt-get update -qq
  apt-get install -y -qq systemd-zram-generator
  cat >/etc/systemd/zram-generator.conf <<'EOF'
[zram0]
zram-size = 1536
compression-algorithm = zstd
swap-priority = 100
EOF
  systemctl daemon-reload
  systemctl restart systemd-zram-setup@zram0.service || true
  swapon --show
fi

if [[ "${INSTALL_BACKUP}" -eq 1 ]]; then
  echo "==> Installing daily WAL-safe SQLite backup systemd timer (03:30 ${BACKUP_TZ})"
  if ! command -v sqlite3 >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq sqlite3
  fi
  sed \
    -e "s|__ADMIN_USER__|${ADMIN_USER}|g" \
    -e "s|__ADMIN_GROUP__|${ADMIN_GROUP}|g" \
    -e "s|__REPO_DIR__|${REPO_DIR}|g" \
    -e "s|__TZ__|${BACKUP_TZ}|g" \
    "${REPO_DIR}/scripts/whatsapp-mcp-backup.service" >/etc/systemd/system/whatsapp-mcp-backup.service
  sed \
    -e "s|__TZ__|${BACKUP_TZ}|g" \
    "${REPO_DIR}/scripts/whatsapp-mcp-backup.timer" >/etc/systemd/system/whatsapp-mcp-backup.timer
  chmod 0644 /etc/systemd/system/whatsapp-mcp-backup.service /etc/systemd/system/whatsapp-mcp-backup.timer
  systemctl daemon-reload
  systemctl enable --now whatsapp-mcp-backup.timer
  systemctl list-timers whatsapp-mcp-backup.timer --no-pager
fi

echo "==> Done! Verify permissions and baseline RAM with:"
echo "    ls -ld ${REPO_DIR} ${REPO_DIR}/config ${REPO_DIR}/data/db ${REPO_DIR}/secrets/baileys_auth ${REPO_DIR}/backups"
echo "    free -h && docker stats --no-stream"
