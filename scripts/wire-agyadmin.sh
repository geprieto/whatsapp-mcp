#!/usr/bin/env bash
# Safely wire whatsapp-readonly MCP + whatsapp-calendar-assistant skill into agyadmin (Gollum-admin).
# Usage: sudo bash /srv/whatsapp-mcp/scripts/wire-agyadmin.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)" >&2
  exit 1
fi

REPO_DIR="/srv/whatsapp-mcp"
ENV_FILE="${REPO_DIR}/.env"
AGY_USER="agyadmin"
AGY_UID="$(id -u "${AGY_USER}")"
AGY_CFG_DIR="/home/${AGY_USER}/.gemini/config"
MCP_CFG="${AGY_CFG_DIR}/mcp_config.json"
SKILL_SRC="${REPO_DIR}/scripts/agy/skills/whatsapp-calendar-assistant/SKILL.md"
SKILL_DST_DIR="${AGY_CFG_DIR}/skills/whatsapp-calendar-assistant"

echo "==> 1. Verify agyadmin (UID ${AGY_UID}) has ZERO filesystem access to whatsapp.db"
if sudo -u "${AGY_USER}" head -c 16 "${REPO_DIR}/data/db/whatsapp.db" >/dev/null 2>&1; then
  echo "ERROR: ${AGY_USER} was able to read whatsapp.db! Check permissions." >&2
  exit 1
else
  echo "    OK: ${AGY_USER} denied filesystem access to ${REPO_DIR}/data/db/whatsapp.db"
fi

echo "==> 2. Read WHATSAPP_MCP_TOKEN from ${ENV_FILE}"
TOKEN="$(grep -E '^WHATSAPP_MCP_TOKEN=' "${ENV_FILE}" | head -n1 | cut -d= -f2-)"
if [[ -z "${TOKEN}" || "${TOKEN}" == replace-with* ]]; then
  echo "ERROR: WHATSAPP_MCP_TOKEN is missing or placeholder in ${ENV_FILE}" >&2
  exit 1
fi

echo "==> 3. Merge whatsapp-readonly into ${MCP_CFG} (preserving existing servers)"
mkdir -p "${AGY_CFG_DIR}"
chown "${AGY_USER}:${AGY_USER}" "${AGY_CFG_DIR}"
if [[ -f "${MCP_CFG}" ]]; then
  cp -a "${MCP_CFG}" "${MCP_CFG}.bak.$(date +%Y%m%d%H%M%S)"
fi

WHATSAPP_MCP_TOKEN="${TOKEN}" MCP_CFG="${MCP_CFG}" python3 - <<'PY'
import json, os, pathlib

cfg_path = pathlib.Path(os.environ["MCP_CFG"])
token = os.environ["WHATSAPP_MCP_TOKEN"]

if cfg_path.exists():
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
else:
    data = {}

servers = data.setdefault("mcpServers", {})
servers["whatsapp-readonly"] = {
    "url": "http://127.0.0.1:8765/mcp",
    "headers": {
        "Authorization": f"Bearer {token}",
    },
}

cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print("    Configured MCP servers:", ", ".join(sorted(servers.keys())))
if "google-calendar" not in servers:
    print("    NOTE: 'google-calendar' is not yet in mcp_config.json (add OAuth keys & snippet when ready).")
PY

chown "${AGY_USER}:${AGY_USER}" "${MCP_CFG}"
chmod 0600 "${MCP_CFG}"

echo "==> 4. Install whatsapp-calendar-assistant skill for ${AGY_USER}"
mkdir -p "${SKILL_DST_DIR}"
install -m 0644 -o "${AGY_USER}" -g "${AGY_USER}" "${SKILL_SRC}" "${SKILL_DST_DIR}/SKILL.md"
chown "${AGY_USER}:${AGY_USER}" "${AGY_CFG_DIR}/skills" "${SKILL_DST_DIR}"

echo "==> 5. Restart antigravity-cli-daemon.service for ${AGY_USER}"
sudo -u "${AGY_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGY_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGY_UID}/bus" \
  systemctl --user restart antigravity-cli-daemon.service

sleep 2
sudo -u "${AGY_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGY_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGY_UID}/bus" \
  systemctl --user is-active antigravity-cli-daemon.service

echo "==> Done! Gollum-admin now has read-only WhatsApp MCP + skill active."
