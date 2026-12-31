#!/usr/bin/env bash
# Install the restricted whatsapp-allowlist-ctl wrapper, sudoers rule, agent skills,
# and optional settings.json permission rules.
#
# Optional environment overrides:
#   REPO_DIR=/srv/whatsapp-mcp
#   ADMIN_USER=<stack owner user, defaults to $SUDO_USER>
#   AGENT_USER=agyadmin
#   AGENT_SERVICE=antigravity-cli-daemon.service
#
# Usage: sudo [ADMIN_USER=owner] [AGENT_USER=agent] bash /srv/whatsapp-mcp/scripts/wire-allowlist-ctl.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)" >&2
  exit 1
fi

REPO_DIR="${REPO_DIR:-/srv/whatsapp-mcp}"
ADMIN_USER="${ADMIN_USER:-${SUDO_USER:-}}"
AGENT_USER="${AGENT_USER:-agyadmin}"
AGENT_SERVICE="${AGENT_SERVICE:-antigravity-cli-daemon.service}"

if [[ -z "${ADMIN_USER}" || "${ADMIN_USER}" == "root" ]]; then
  echo "Set ADMIN_USER=<stack-owner-username> (or run via sudo from your non-root account)." >&2
  exit 1
fi

AGENT_UID="$(id -u "${AGENT_USER}")"
AGENT_HOME="$(getent passwd "${AGENT_USER}" | cut -d: -f6)"
AGENT_CFG_DIR="${AGENT_HOME}/.gemini/config"
WRAPPER_DST="/usr/local/sbin/whatsapp-allowlist-ctl"
SUDOERS_DST="/etc/sudoers.d/${AGENT_USER}-whatsapp-allowlist"

echo "==> 1. Install root-owned wrapper ${WRAPPER_DST} (0755 root:root)"
install -m 0755 -o root -g root "${REPO_DIR}/scripts/whatsapp-allowlist-ctl" "${WRAPPER_DST}"

echo "==> 2. Install & validate least-privilege sudoers rule (${SUDOERS_DST})"
TMP_SUDOERS="$(mktemp)"
cat >"${TMP_SUDOERS}" <<EOF
# Allow ${AGENT_USER} to manage ONLY ${REPO_DIR}/config/allowlist.json via the validated wrapper
${AGENT_USER} ALL=(${ADMIN_USER}) NOPASSWD: ${WRAPPER_DST}
EOF
chmod 0440 "${TMP_SUDOERS}"
visudo -cf "${TMP_SUDOERS}"
mv -f "${TMP_SUDOERS}" "${SUDOERS_DST}"
chown root:root "${SUDOERS_DST}"
chmod 0440 "${SUDOERS_DST}"

echo "==> 3. Install/update agent skills (whatsapp-calendar-assistant + whatsapp-contacts-admin)"
for skill in whatsapp-calendar-assistant whatsapp-contacts-admin; do
  mkdir -p "${AGENT_CFG_DIR}/skills/${skill}"
  sed "s|__ADMIN_USER__|${ADMIN_USER}|g" \
    "${REPO_DIR}/scripts/agy/skills/${skill}/SKILL.md" \
    >"${AGENT_CFG_DIR}/skills/${skill}/SKILL.md"
  chown "${AGENT_USER}:${AGENT_USER}" "${AGENT_CFG_DIR}/skills/${skill}" "${AGENT_CFG_DIR}/skills/${skill}/SKILL.md"
  chmod 0644 "${AGENT_CFG_DIR}/skills/${skill}/SKILL.md"
done
chown "${AGENT_USER}:${AGENT_USER}" "${AGENT_CFG_DIR}/skills"

echo "==> 4. Update ${AGENT_USER} settings.json permission rules (if present)"
SETTINGS_FILE="${AGENT_CFG_DIR}/settings.json"
if [[ -f "${SETTINGS_FILE}" ]]; then
  cp -a "${SETTINGS_FILE}" "${SETTINGS_FILE}.bak.$(date +%Y%m%d%H%M%S)"
  SETTINGS_FILE="${SETTINGS_FILE}" ADMIN_USER="${ADMIN_USER}" WRAPPER_DST="${WRAPPER_DST}" python3 - <<'PY'
import json, os, pathlib

p = pathlib.Path(os.environ["SETTINGS_FILE"])
admin_user = os.environ["ADMIN_USER"]
wrapper = os.environ["WRAPPER_DST"]
data = json.loads(p.read_text(encoding="utf-8"))
perms = data.get("permissions")
if isinstance(perms, dict):
    allow = perms.setdefault("allow", [])
    ask = perms.setdefault("ask", [])
    prefix = f"sudo -u {admin_user} {wrapper}"
    want_allow = [
        f"Bash({prefix} list*)",
        f"Bash({prefix} label *)",
        f"Bash({prefix} alias-add *)",
        f"Bash({prefix} alias-set *)",
        f"Bash({prefix} alias-remove *)",
    ]
    want_ask = [
        f"Bash({prefix} add *)",
        f"Bash({prefix} remove *)",
    ]
    changed = False
    for rule in want_allow:
        if rule not in allow:
            allow.append(rule)
            changed = True
    for rule in want_ask:
        if rule not in ask:
            ask.append(rule)
            changed = True
    if changed:
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print("    Updated settings.json permissions (allow: list/label/alias-*; ask: add/remove)")
    else:
        print("    settings.json permissions already up to date")
else:
    print("    settings.json has no top-level 'permissions' dict; leaving unchanged (sudoers handles enforcement)")
PY
  chown "${AGENT_USER}:${AGENT_USER}" "${SETTINGS_FILE}"
  chmod 0600 "${SETTINGS_FILE}"
fi

echo "==> 5. Verify wrapper works as ${AGENT_USER} AND whatsapp.db remains unreadable"
sudo -u "${AGENT_USER}" sudo -n -u "${ADMIN_USER}" "${WRAPPER_DST}" list | head -n 6
if sudo -u "${AGENT_USER}" head -c 16 "${REPO_DIR}/data/db/whatsapp.db" >/dev/null 2>&1; then
  echo "ERROR: ${AGENT_USER} can read whatsapp.db!" >&2
  exit 1
else
  echo "    OK: ${AGENT_USER} still denied direct access to whatsapp.db"
fi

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

echo "==> Done! ${AGENT_USER} can now manage contact aliases and allowlist safely via skills."
