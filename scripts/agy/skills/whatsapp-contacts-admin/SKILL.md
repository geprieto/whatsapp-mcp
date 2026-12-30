---
name: whatsapp-contacts-admin
description: Manage WhatsApp contact/group labels, nicknames/aliases, and allowlist (whitelist) entries on Gollum from remote control using the restricted whatsapp-allowlist-ctl wrapper. Use when the user asks to add an alias/nickname for a contact, rename a chat label, check which chats are whitelisted, or whitelist/remove a WhatsApp contact or group.
---

# WhatsApp Contacts, Aliases & Allowlist Manager (`Gollum-admin`)

## Allowed Command Interface

You have least-privilege permission to manage `/srv/whatsapp-mcp/config/allowlist.json` **strictly** via:

```bash
sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl <subcommand> [args...]
```

Changes take effect automatically across `wa-bridge` (hot-reload in ~250 ms, zero reconnect), `ai-worker`, and `wa-mcp`.

Never attempt to read `/srv/whatsapp-mcp/data/db/whatsapp.db`, `.env`, or `secrets/` directly from disk. Always use `whatsapp-readonly` MCP tools for chat discovery and message reads.

## Workflows

### 1. Adding or Updating Contact Aliases & Labels
When the user says something like *"add alias 'esposa' and 'wife' for 👻"* or *"call 56995731510 'Portería' with alias 'conserje'"*:
1. Resolve the target chat's canonical `chat_jid` using `whatsapp-readonly` MCP tool `list_chats(search=..., allowlisted_only=true)` (if searching returns nothing, call `list_chats(allowlisted_only=true, limit=100)` to scan all allowlisted chats).
2. Run the wrapper command directly (no confirmation needed when the user explicitly asked to set a label/alias on an already-allowlisted chat, unless the match is ambiguous):
   - Add aliases (appends & deduplicates):
     ```bash
     sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-add <chat_jid> "alias1,alias2"
     ```
   - Replace all aliases:
     ```bash
     sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-set <chat_jid> "alias1,alias2"
     ```
   - Remove one alias:
     ```bash
     sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-remove <chat_jid> "alias"
     ```
   - Update display label:
     ```bash
     sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl label <chat_jid> "New Display Label"
     ```
3. Report the updated `chat_jid`, `label`, and `aliases` back to the user.

### 2. Whitelisting (Allowlisting) or Removing a Chat
When the user asks to whitelist/allowlist or remove a contact or group:
1. **Discover the JID first** using `whatsapp-readonly` MCP tool `list_chats(search="<name or keyword>", allowlisted_only=false, limit=20)` (or accept a phone number in international digits like `56912345678`).
2. **Always confirm before mutating the allowlist** if there is any ambiguity (e.g., multiple matching contacts/groups) OR before removing a chat. If the user explicitly named an unambiguous contact/phone number to whitelist, show the exact JID, display name, and proposed label/aliases and confirm before running `add` or `remove`:
   - Whitelist a chat (with optional label & aliases):
     ```bash
     sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl add <chat_jid_or_phone> --label "Label" --aliases "alias1,alias2"
     ```
   - Remove a chat from the allowlist:
     ```bash
     sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl remove <chat_jid>
     ```
3. Remind the user that whitelisting starts indexing **new** messages and voice notes immediately (existing older history requires an optional `.txt`/`.zip` export backfill).

### 3. Inspecting Current Allowlist & Aliases
```bash
sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl list
```
(Or call `list_chats(allowlisted_only=true, limit=100)` via `whatsapp-readonly` MCP.)
