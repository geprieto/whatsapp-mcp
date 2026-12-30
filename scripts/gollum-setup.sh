#!/usr/bin/env bash
# Phase 0 host preparation script for Gollum (Ubuntu 24.04.5 LTS).
# Usage:
#   sudo bash /srv/whatsapp-mcp/scripts/gollum-setup.sh [--install-zram] [--install-backup-timer]
set -euo pipefail

REPO_DIR="/srv/whatsapp-mcp"
ADMIN_USER="geprieto"
ADMIN_UID=1000
RO_USER="wa-mcp-ro"
RO_UID=1002
RO_GID=1002

INSTALL_ZRAM=0
INSTALL_BACKUP=0

for arg in "$@"; do
  case "$arg" in
    --install-zram) INSTALL_ZRAM=1 ;;
    --install-backup-timer) INSTALL_BACKUP=1 ;;
    -h|--help)
      echo "Usage: sudo bash $0 [--install-zram] [--install-backup-timer]"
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

echo "==> Ensuring non-login system user/group ${RO_USER} (${RO_UID}:${RO_GID})"
if ! getent group "${RO_USER}" >/dev/null 2>&1; then
  groupadd --system --gid "${RO_GID}" "${RO_USER}"
fi
if ! id -u "${RO_USER}" >/dev/null 2>&1; then
  useradd --system --uid "${RO_UID}" --gid "${RO_GID}" \
    --home-dir /nonexistent --shell /usr/sbin/nologin "${RO_USER}"
fi

echo "==> Preparing directory layout & strict permissions under ${REPO_DIR}"
mkdir -p \
  "${REPO_DIR}/config" \
  "${REPO_DIR}/secrets/baileys_auth" \
  "${REPO_DIR}/data/db" \
  "${REPO_DIR}/backups"

# Root directory: geprieto:geprieto 0750 -> agyadmin (UID 1001) cannot traverse
chown "${ADMIN_USER}:${ADMIN_USER}" "${REPO_DIR}"
chmod 0750 "${REPO_DIR}"

if [[ -f "${REPO_DIR}/compose.yaml" ]]; then
  chown "${ADMIN_USER}:${ADMIN_USER}" "${REPO_DIR}/compose.yaml"
  chmod 0640 "${REPO_DIR}/compose.yaml"
fi

# .env (0600 geprieto:geprieto)
if [[ ! -f "${REPO_DIR}/.env" && -f "${REPO_DIR}/.env.example" ]]; then
  cp "${REPO_DIR}/.env.example" "${REPO_DIR}/.env"
  echo "    Created ${REPO_DIR}/.env from .env.example — edit GEMINI_API_KEY & WHATSAPP_MCP_TOKEN!"
fi
if [[ -f "${REPO_DIR}/.env" ]]; then
  chown "${ADMIN_USER}:${ADMIN_USER}" "${REPO_DIR}/.env"
  chmod 0600 "${REPO_DIR}/.env"
fi

# config/ (2750 geprieto:wa-mcp-ro, setgid so group stays 1002)
if [[ ! -f "${REPO_DIR}/config/allowlist.json" && -f "${REPO_DIR}/config/allowlist.example.json" ]]; then
  cp "${REPO_DIR}/config/allowlist.example.json" "${REPO_DIR}/config/allowlist.json"
  echo "    Initialized fail-closed ${REPO_DIR}/config/allowlist.json (0 allowed_jids)"
fi
chown -R "${ADMIN_USER}:${RO_USER}" "${REPO_DIR}/config"
chmod 2750 "${REPO_DIR}/config"
[[ -f "${REPO_DIR}/config/allowlist.json" ]] && chmod 0640 "${REPO_DIR}/config/allowlist.json"
[[ -f "${REPO_DIR}/config/vocab.txt" ]] && chmod 0644 "${REPO_DIR}/config/vocab.txt"

# secrets/baileys_auth/ (0700 geprieto:geprieto — mounted ONLY in wa-bridge)
chown -R "${ADMIN_USER}:${ADMIN_USER}" "${REPO_DIR}/secrets"
chmod 0700 "${REPO_DIR}/secrets" "${REPO_DIR}/secrets/baileys_auth"

# data/db/ (2750 geprieto:wa-mcp-ro, setgid so SQLite files inherit group 1002)
chown "${ADMIN_USER}:${RO_USER}" "${REPO_DIR}/data" "${REPO_DIR}/data/db"
chmod 0750 "${REPO_DIR}/data"
chmod 2750 "${REPO_DIR}/data/db"
if [[ -f "${REPO_DIR}/data/db/whatsapp.db" ]]; then
  chown "${ADMIN_USER}:${RO_USER}" "${REPO_DIR}/data/db/whatsapp.db"*
  chmod 0640 "${REPO_DIR}/data/db/whatsapp.db"
  [[ -f "${REPO_DIR}/data/db/whatsapp.db-wal" ]] && chmod 0640 "${REPO_DIR}/data/db/whatsapp.db-wal"
  [[ -f "${REPO_DIR}/data/db/whatsapp.db-shm" ]] && chmod 0660 "${REPO_DIR}/data/db/whatsapp.db-shm"
fi

# backups/ (0700 geprieto:geprieto)
chown "${ADMIN_USER}:${ADMIN_USER}" "${REPO_DIR}/backups"
chmod 0700 "${REPO_DIR}/backups"
chmod +x "${REPO_DIR}/scripts/backup-db.sh" "${REPO_DIR}/scripts/gollum-setup.sh"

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
  echo "==> Installing daily WAL-safe SQLite backup systemd timer (03:30 America/Santiago)"
  if ! command -v sqlite3 >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq sqlite3
  fi
  install -m 0644 "${REPO_DIR}/scripts/whatsapp-mcp-backup.service" /etc/systemd/system/whatsapp-mcp-backup.service
  install -m 0644 "${REPO_DIR}/scripts/whatsapp-mcp-backup.timer" /etc/systemd/system/whatsapp-mcp-backup.timer
  systemctl daemon-reload
  systemctl enable --now whatsapp-mcp-backup.timer
  systemctl list-timers whatsapp-mcp-backup.timer --no-pager
fi

echo "==> Done! Verify permissions and baseline RAM with:"
echo "    ls -ld ${REPO_DIR} ${REPO_DIR}/config ${REPO_DIR}/data/db ${REPO_DIR}/secrets/baileys_auth ${REPO_DIR}/backups"
echo "    free -h && docker stats --no-stream"
