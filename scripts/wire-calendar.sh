#!/usr/bin/env bash
# Install Node 22 + @cocal/google-calendar-mcp, place OAuth credentials for the agent user,
# wire google-calendar into mcp_config.json, run headless OAuth auth, and restart agent daemon.
#
# Optional environment overrides:
#   AGENT_USER=agyadmin
#   AGENT_SERVICE=antigravity-cli-daemon.service
#   TMP_KEYS=/tmp/gcp-oauth.keys.json
#
# Run over SSH with ports 3500-3501 forwarded for the loopback OAuth callback:
#   ssh -t -L 3500:127.0.0.1:3500 -L 3501:127.0.0.1:3501 user@your-host "sudo bash /srv/whatsapp-mcp/scripts/wire-calendar.sh"
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)" >&2
  exit 1
fi

AGENT_USER="${AGENT_USER:-agyadmin}"
AGENT_SERVICE="${AGENT_SERVICE:-antigravity-cli-daemon.service}"
AGENT_UID="$(id -u "${AGENT_USER}")"
AGENT_HOME="$(getent passwd "${AGENT_USER}" | cut -d: -f6)"
AGENT_CFG_DIR="${AGENT_HOME}/.gemini/config"
MCP_CFG="${AGENT_CFG_DIR}/mcp_config.json"
GCAL_CFG_DIR="${AGENT_HOME}/.config/google-calendar-mcp"
GCAL_KEYS="${GCAL_CFG_DIR}/gcp-oauth.keys.json"
TMP_KEYS="${TMP_KEYS:-/tmp/gcp-oauth.keys.json}"

echo "==> 1. Ensure Node.js 22 LTS is installed"
if ! command -v node >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq ca-certificates curl gnupg
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y -qq nodejs
fi
echo "    node $(node --version), npm $(npm --version)"

echo "==> 2. Install @cocal/google-calendar-mcp globally"
npm install -g --no-audit --no-fund @cocal/google-calendar-mcp
GCAL_BIN="$(command -v google-calendar-mcp || true)"
if [[ -z "${GCAL_BIN}" ]]; then
  echo "ERROR: google-calendar-mcp binary not found on PATH after npm install -g" >&2
  exit 1
fi
echo "    binary: ${GCAL_BIN}"

echo "==> 3. Install OAuth credentials for ${AGENT_USER} (0600)"
mkdir -p "${AGENT_HOME}/.config" "${GCAL_CFG_DIR}"
chown "${AGENT_USER}:${AGENT_USER}" "${AGENT_HOME}/.config" "${GCAL_CFG_DIR}"
chmod 0700 "${GCAL_CFG_DIR}"

if [[ -f "${TMP_KEYS}" ]]; then
  install -m 0600 -o "${AGENT_USER}" -g "${AGENT_USER}" "${TMP_KEYS}" "${GCAL_KEYS}"
  rm -f "${TMP_KEYS}"
  echo "    Moved ${TMP_KEYS} -> ${GCAL_KEYS} (0600 ${AGENT_USER}:${AGENT_USER})"
elif [[ -f "${GCAL_KEYS}" ]]; then
  chown "${AGENT_USER}:${AGENT_USER}" "${GCAL_KEYS}"
  chmod 0600 "${GCAL_KEYS}"
  echo "    Using existing ${GCAL_KEYS}"
else
  echo "ERROR: Neither ${TMP_KEYS} nor ${GCAL_KEYS} exists." >&2
  exit 1
fi

echo "==> 4. Merge google-calendar into ${MCP_CFG} (preserving existing servers)"
if [[ -f "${MCP_CFG}" ]]; then
  cp -a "${MCP_CFG}" "${MCP_CFG}.bak.$(date +%Y%m%d%H%M%S)"
fi

GCAL_BIN="${GCAL_BIN}" GCAL_KEYS="${GCAL_KEYS}" MCP_CFG="${MCP_CFG}" python3 - <<'PY'
import json, os, pathlib

cfg_path = pathlib.Path(os.environ["MCP_CFG"])
gcal_bin = os.environ["GCAL_BIN"]
gcal_keys = os.environ["GCAL_KEYS"]

data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
servers = data.setdefault("mcpServers", {})
servers["google-calendar"] = {
    "command": gcal_bin,
    "args": [],
    "env": {
        "GOOGLE_OAUTH_CREDENTIALS": gcal_keys,
    },
}
cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print("    Configured MCP servers:", ", ".join(sorted(servers.keys())))
PY

chown "${AGENT_USER}:${AGENT_USER}" "${MCP_CFG}"
chmod 0600 "${MCP_CFG}"

echo "==> 5. Run OAuth sign-in as ${AGENT_USER} (open the printed Google URL in your browser)"
echo "    (Make sure you connected with: ssh -t -L 3500:127.0.0.1:3500 -L 3501:127.0.0.1:3501 user@your-host ...)"
sudo -u "${AGENT_USER}" \
  HOME="${AGENT_HOME}" \
  XDG_CONFIG_HOME="${AGENT_HOME}/.config" \
  GOOGLE_OAUTH_CREDENTIALS="${GCAL_KEYS}" \
  "${GCAL_BIN}" auth

echo "==> 6. Restart ${AGENT_SERVICE} for ${AGENT_USER}"
sudo -u "${AGENT_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGENT_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGENT_UID}/bus" \
  systemctl --user restart "${AGENT_SERVICE}"

sleep 2
sudo -u "${AGENT_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGENT_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGENT_UID}/bus" \
  systemctl --user is-active "${AGENT_SERVICE}"

echo "==> Done! ${AGENT_USER} now has Google Calendar MCP active."
