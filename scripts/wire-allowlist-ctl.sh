#!/usr/bin/env bash
# Install the restricted whatsapp-allowlist-ctl wrapper, sudoers rule, agyadmin skills,
# and optional settings.json permission rule on Gollum.
# Usage: sudo bash /srv/whatsapp-mcp/scripts/wire-allowlist-ctl.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)" >&2
  exit 1
fi

REPO_DIR="/srv/whatsapp-mcp"
AGY_USER="agyadmin"
AGY_UID="$(id -u "${AGY_USER}")"
AGY_CFG_DIR="/home/${AGY_USER}/.gemini/config"
WRAPPER_DST="/usr/local/sbin/whatsapp-allowlist-ctl"
SUDOERS_DST="/etc/sudoers.d/agyadmin-whatsapp-allowlist"

echo "==> 1. Install root-owned wrapper ${WRAPPER_DST} (0755 root:root)"
install -m 0755 -o root -g root "${REPO_DIR}/scripts/whatsapp-allowlist-ctl" "${WRAPPER_DST}"

echo "==> 2. Install & validate least-privilege sudoers rule (${SUDOERS_DST})"
TMP_SUDOERS="$(mktemp)"
cat >"${TMP_SUDOERS}" <<'EOF'
# Allow agyadmin to manage ONLY /srv/whatsapp-mcp/config/allowlist.json via the validated wrapper
agyadmin ALL=(geprieto) NOPASSWD: /usr/local/sbin/whatsapp-allowlist-ctl
EOF
chmod 0440 "${TMP_SUDOERS}"
visudo -cf "${TMP_SUDOERS}"
mv -f "${TMP_SUDOERS}" "${SUDOERS_DST}"
chown root:root "${SUDOERS_DST}"
chmod 0440 "${SUDOERS_DST}"

echo "==> 3. Install/update agyadmin skills (whatsapp-calendar-assistant + whatsapp-contacts-admin)"
for skill in whatsapp-calendar-assistant whatsapp-contacts-admin; do
  mkdir -p "${AGY_CFG_DIR}/skills/${skill}"
  install -m 0644 -o "${AGY_USER}" -g "${AGY_USER}" \
    "${REPO_DIR}/scripts/agy/skills/${skill}/SKILL.md" \
    "${AGY_CFG_DIR}/skills/${skill}/SKILL.md"
  chown "${AGY_USER}:${AGY_USER}" "${AGY_CFG_DIR}/skills/${skill}"
done
chown "${AGY_USER}:${AGY_USER}" "${AGY_CFG_DIR}/skills"

echo "==> 4. Update agyadmin settings.json permission rules (if present)"
SETTINGS_FILE="${AGY_CFG_DIR}/settings.json"
if [[ -f "${SETTINGS_FILE}" ]]; then
  cp -a "${SETTINGS_FILE}" "${SETTINGS_FILE}.bak.$(date +%Y%m%d%H%M%S)"
  SETTINGS_FILE="${SETTINGS_FILE}" python3 - <<'PY'
import json, os, pathlib

p = pathlib.Path(os.environ["SETTINGS_FILE"])
data = json.loads(p.read_text(encoding="utf-8"))
perms = data.get("permissions")
if isinstance(perms, dict):
    allow = perms.setdefault("allow", [])
    ask = perms.setdefault("ask", [])
    # Allow read/label/alias commands seamlessly; gate add/remove with explicit confirmation
    want_allow = [
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl list*)",
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl label *)",
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-add *)",
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-set *)",
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-remove *)",
    ]
    want_ask = [
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl add *)",
        "Bash(sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl remove *)",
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
  chown "${AGY_USER}:${AGY_USER}" "${SETTINGS_FILE}"
  chmod 0600 "${SETTINGS_FILE}"
fi

echo "==> 5. Verify wrapper works as agyadmin AND whatsapp.db remains unreadable"
sudo -u "${AGY_USER}" sudo -n -u geprieto "${WRAPPER_DST}" list | head -n 6
if sudo -u "${AGY_USER}" head -c 16 "${REPO_DIR}/data/db/whatsapp.db" >/dev/null 2>&1; then
  echo "ERROR: ${AGY_USER} can read whatsapp.db!" >&2
  exit 1
else
  echo "    OK: ${AGY_USER} still denied direct access to whatsapp.db"
fi

echo "==> 6. Restart antigravity-cli-daemon.service for ${AGY_USER}"
sudo -u "${AGY_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGY_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGY_UID}/bus" \
  systemctl --user restart antigravity-cli-daemon.service

sleep 2
sudo -u "${AGY_USER}" \
  XDG_RUNTIME_DIR="/run/user/${AGY_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${AGY_UID}/bus" \
  systemctl --user is-active antigravity-cli-daemon.service

echo "==> Done! Gollum-admin can now manage contact aliases and allowlist safely via skills."
