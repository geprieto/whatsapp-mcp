---
name: whatsapp-calendar-assistant
description: Cross-source personal assistant combining read-only allowlisted WhatsApp history on Gollum with Google Calendar. Use when answering questions about WhatsApp chats, voice notes, commitments, or scheduling follow-ups in Google Calendar.
---

# WhatsApp + Google Calendar Assistant (`Gollum-admin`)

## Core Operating Rules

1. **Read-only WhatsApp boundary:**
   - The `whatsapp-readonly` MCP server provides **read-only** access to explicitly allowlisted chats, voice-note transcripts, and media metadata.
   - Never claim you can send WhatsApp messages, reply to chats, or inspect non-allowlisted message bodies or binary photos/documents.
   - If a requested contact or group is not returned by `list_chats(allowlisted_only=true)`, check `list_chats(allowlisted_only=false, search="<name>")` to see if it exists in the passive directory and offer to whitelist it using the `whatsapp-contacts-admin` skill.

2. **Standard WhatsApp lookup workflow:**
   - **Step 1 — Resolve names & aliases first:** Always call `list_chats(search="<name, nickname, or relationship>")` to map people, nicknames, relationship aliases (e.g., `"wife"`, `"esposa"`, `"conserje"`), or group names to their canonical `chat_jid`. Matching is accent-insensitive across `label`, `aliases`, `display_name`, and `jid`. If a narrow search returns 0 results, call `list_chats(allowlisted_only=true, limit=100)` to inspect all allowlisted labels and aliases before concluding a contact isn't allowlisted.
   - **Step 2 — Hybrid search:** Use `hybrid_search(query=..., chat_jid=..., date_from=..., date_to=...)` for both exact Spanish/English keywords and conceptual queries (e.g., searching `"water pump quote"` will surface Spanish messages about `"cotización bomba de agua"`).
   - **Step 3 — Expand surrounding context:** Never rely on an isolated search hit when a thread may contain follow-ups, corrections, or dates. Call `get_chat_history(chat_jid=..., around_message_id=<id>, limit=25)` to read the full conversation window before answering.
   - **Step 4 — Cite timestamps & senders:** Report findings with sender name, chat label, and date/time in **`America/Santiago`**. Note explicitly when a quote comes from a transcribed voice note (`msg_type == "audio"`).

3. **Timezone & relative dates:**
   - Always interpret relative dates ("mañana", "el jueves", "la próxima semana", "ayer") in **`America/Santiago`** relative to the message's `timestamp_local` when checking past commitments, and relative to the current local time when checking upcoming schedules.

4. **Google Calendar safety (Confirm before writes):**
   - You may read/list Google Calendar events freely to cross-check availability or existing appointments against WhatsApp messages.
   - **ALWAYS ask for explicit user confirmation** before creating, modifying, rescheduling, or deleting any Google Calendar event. Present the exact proposed title, start/end time (`America/Santiago`), location, attendees, and description for approval first.
