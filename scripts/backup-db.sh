#!/usr/bin/env bash
# Daily WAL-safe SQLite backup for whatsapp-mcp (DB ONLY — never backs up .env or baileys_auth).
set -euo pipefail

REPO_DIR="${REPO_DIR:-/srv/whatsapp-mcp}"
DB_PATH="${DB_PATH:-${REPO_DIR}/data/db/whatsapp.db}"
BACKUP_DIR="${BACKUP_DIR:-${REPO_DIR}/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
BACKUP_TZ="${TZ:-UTC}"
STAMP="$(TZ="${BACKUP_TZ}" date +%F)"
OUT_FILE="${BACKUP_DIR}/wa-${STAMP}.db"
TMP_FILE="${OUT_FILE}.tmp"

if [[ ! -f "${DB_PATH}" ]]; then
  echo "Database not found at ${DB_PATH}; skipping backup."
  exit 0
fi

mkdir -p "${BACKUP_DIR}"
chmod 0700 "${BACKUP_DIR}"

rm -f "${TMP_FILE}"
sqlite3 "${DB_PATH}" ".timeout 10000" ".backup '${TMP_FILE}'"

# Verify integrity before promoting snapshot
CHECK="$(sqlite3 "${TMP_FILE}" "PRAGMA integrity_check;")"
if [[ "${CHECK}" != "ok" ]]; then
  rm -f "${TMP_FILE}"
  echo "Backup integrity check failed: ${CHECK}" >&2
  exit 1
fi

chmod 0600 "${TMP_FILE}"
mv -f "${TMP_FILE}" "${OUT_FILE}"

# Retain last N days locally
find "${BACKUP_DIR}" -maxdepth 1 -type f -name 'wa-*.db' -mtime +"${RETENTION_DAYS}" -delete

echo "Backup OK: ${OUT_FILE} ($(du -h "${OUT_FILE}" | cut -f1))"
