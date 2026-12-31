#!/usr/bin/env bash
# Safely wire whatsapp-readonly MCP + whatsapp-calendar-assistant skill into a dedicated AI agent user.
#
# Optional environment overrides:
#   REPO_DIR=/srv/whatsapp-mcp
#   AGENT_USER=agyadmin
#   AGENT_SERVICE=antigravity-cli-daemon.service
#
# Usage: sudo [AGENT_USER=agent] bash /srv/whatsapp-mcp/scripts/wire-agent.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)" >&2
  exit 1
fi

REPO_DIR="${REPO_DIR:-/srv/whatsapp-mcp}"
ENV_FILE="${REPO_DIR}/.env"
AGENT_USER="${AGENT_USER:-agyadmin}"
AGENT_SERVICE="${AGENT_SERVICE:-antigravity-cli-daemon.service}"
AGENT_UID="$(id -u "${AGENT_USER}")"
AGENT_HOME="$(getent passwd "${AGENT_USER}" | cut -d: -f6)"
AGENT_CFG_DIR="${AGENT_HOME}/.gemini/config"
MCP_CFG="${AGENT_CFG_DIR}/mcp_config.json"
SKILL_SRC="${REPO_DIR}/scripts/agy/skills/whatsapp-calendar-assistant/SKILL.md"
SKILL_DST_DIR="${AGENT_CFG_DIR}/skills/whatsapp-calendar-assistant"

echo "==> 1. Verify ${AGENT_USER} (UID ${AGENT_UID}) has ZERO filesystem access to whatsapp.db"
if sudo -u "${AGENT_USER}" head -c 16 "${REPO_DIR}/data/db/whatsapp.db" >/dev/null 2>&1; then
  echo "ERROR: ${AGENT_USER} was able to read whatsapp.db! Check permissions." >&2
  exit 1
else
  echo "    OK: ${AGENT_USER} denied filesystem access to ${REPO_DIR}/data/db/whatsapp.db"
fi

echo "==> 2. Read WHATSAPP_MCP_TOKEN from ${ENV_FILE}"
TOKEN="$(grep -E '^WHATSAPP_MCP_TOKEN=' "${ENV_FILE}" | head -n1 | cut -d= -f2-)"
if [[ -z "${TOKEN}" || "${TOKEN}" == replace-with* ]]; then
  echo "ERROR: WHATSAPP_MCP_TOKEN is missing or placeholder in ${ENV_FILE}" >&2
  exit 1
fi

echo "==> 3. Merge whatsapp-readonly into ${MCP_CFG} (preserving existing servers)"
mkdir -p "${AGENT_CFG_DIR}"
chown "${AGENT_USER}:${AGENT_USER}" "${AGENT_CFG_DIR}"
if [[ -f "${MCP_CFG}" ]]; then
  cp -a "${MCP_CFG}" "${MCP_CFG}.bak.$(date +%Y%m%d%H%M%S)"
fi

WHATSAPP_MCP_TOKEN="${TOKEN}" MCP_CFG="${MCP_CFG}" python3 - <<'PY'
import json, os, pathlib

cfg_path = pathlib.Path(os.environ["MCP_CFG"])
token = os.environ["WHATSAPP_MCP_TOKEN"]

data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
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
    print("    NOTE: 'google-calendar' is not yet in mcp_config.json (run scripts/wire-calendar.sh when ready).")
PY

chown "${AGENT_USER}:${AGENT_USER}" "${MCP_CFG}"
chmod 0600 "${MCP_CFG}"

echo "==> 4. Install whatsapp-calendar-assistant skill for ${AGENT_USER}"
mkdir -p "${SKILL_DST_DIR}"
install -m 0644 -o "${AGENT_USER}" -g "${AGENT_USER}" "${SKILL_SRC}" "${SKILL_DST_DIR}/SKILL.md"
chown "${AGENT_USER}:${AGENT_USER}" "${AGENT_CFG_DIR}/skills" "${SKILL_DST_DIR}"

echo "==> 5. Restart ${AGENT_SERVICE} for ${AGENT_USER}"
sudo -u "${AGENT_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGENT_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGENT_UID}/bus" \
  systemctl --user restart "${AGENT_SERVICE}"

sleep 2
sudo -u "${AGENT_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGENT_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGENT_UID}/bus" \
  systemctl --user is-active "${AGENT_SERVICE}"

echo "==> Done! ${AGENT_USER} now has read-only WhatsApp MCP + assistant skill active."
