"""Read-only FastMCP Streamable HTTP server on 127.0.0.1:8765/mcp with Bearer token auth."""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer

from .config import MCPConfig
from .db import ReadOnlyWhatsAppStore

logger = logging.getLogger("wa-mcp")


def create_app(cfg: MCPConfig):
    store = ReadOnlyWhatsAppStore(cfg)

    mcp = MCPServer(
        name="whatsapp-readonly",
        instructions=(
            "Strictly read-only access to allowlisted WhatsApp messages, voice-note transcripts, "
            "and media metadata indexed on Gollum. Always resolve contact/group names via list_chats "
            "first, use hybrid_search for Spanish/English conceptual lookups, and expand context with "
            "get_chat_history(around_message_id=...)."
        ),
    )

    @mcp.tool()
    def list_chats(search: str = "", allowlisted_only: bool = True, limit: int = 50) -> dict[str, Any]:
        """List WhatsApp chats and resolve names/labels to canonical chat_jid values.

        Args:
            search: Optional substring filter matched against label, display_name, or JID.
            allowlisted_only: If True (default), return only allowlisted chats.
            limit: Maximum chats to return (1..200).
        """
        return store.list_chats(search=search, allowlisted_only=allowlisted_only, limit=limit)

    @mcp.tool()
    def hybrid_search(
        query: str,
        chat_jid: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        msg_type: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        """Search allowlisted WhatsApp messages & voice-note transcripts using FTS5 BM25 + semantic vector RRF.

        Supports Spanish (accent-insensitive) and English conceptual queries. Degrades cleanly to FTS5-only if offline.

        Args:
            query: Search keywords or natural-language question.
            chat_jid: Optional canonical chat JID to restrict search to a single chat.
            date_from: Optional start date/time in America/Santiago (YYYY-MM-DD or ISO-8601).
            date_to: Optional end date/time in America/Santiago (YYYY-MM-DD or ISO-8601).
            msg_type: Optional message type filter (text, audio, image, video, document, location).
            limit: Maximum results to return (1..50, default 15).
        """
        return store.hybrid_search(
            query=query,
            chat_jid=chat_jid,
            date_from=date_from,
            date_to=date_to,
            msg_type=msg_type,
            limit=limit,
        )

    @mcp.tool()
    def get_chat_history(
        chat_jid: str,
        around_message_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """Retrieve chronological message context from an allowlisted chat.

        Args:
            chat_jid: Canonical chat JID (from list_chats or hybrid_search).
            around_message_id: Center window around a specific message ID from hybrid_search.
            before_id: Fetch messages strictly older than this message ID.
            after_id: Fetch messages strictly newer than this message ID.
            date_from: Optional start date/time in America/Santiago (YYYY-MM-DD or ISO-8601).
            date_to: Optional end date/time in America/Santiago (YYYY-MM-DD or ISO-8601).
            limit: Maximum messages to return (1..100, default 30).
        """
        return store.get_chat_history(
            chat_jid=chat_jid,
            around_message_id=around_message_id,
            before_id=before_id,
            after_id=after_id,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
        )

    @mcp.tool()
    def get_message(message_id: int) -> dict[str, Any]:
        """Fetch full details and metadata for a single message ID."""
        return store.get_message(message_id=message_id)

    @mcp.tool()
    def list_detected_events(status: str | None = None, limit: int = 20) -> dict[str, Any]:
        """List calendar-worthy events recently detected by the periodic WhatsApp event digest.

        Args:
            status: Optional status filter ('pending_email', 'emailed', 'skipped_low_conf').
            limit: Maximum events to return (1..100, default 20).
        """
        return store.list_detected_events(status=status, limit=limit)

    @mcp.tool()
    def get_stats() -> dict[str, Any]:
        """Return read-only index health, message counts, embedding coverage, and pending audio jobs."""
        return store.get_stats()

    mcp_asgi_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host="127.0.0.1",
    )
    expected_auth = f"Bearer {cfg.mcp_token}".encode("utf-8")

    async def asgi_app(scope, receive, send):
        # Forward lifespan events unchanged so FastMCP's session manager starts/stops properly
        if scope["type"] == "lifespan":
            await mcp_asgi_app(scope, receive, send)
            return

        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == "/healthz":
                try:
                    payload = store.check_health()
                    status = 200 if payload.get("ok") else 503
                except Exception as exc:
                    payload = {"ok": False, "error": str(exc)}
                    status = 503
                body = json.dumps(payload).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": status,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return

            # Constant-time Bearer token authentication for /mcp and all other endpoints
            headers = dict(scope.get("headers") or [])
            provided = headers.get(b"authorization", b"")
            if not hmac.compare_digest(provided, expected_auth):
                body = b'{"error":"Unauthorized"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return

        await mcp_asgi_app(scope, receive, send)

    return asgi_app


def main() -> None:
    cfg = MCPConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    app = create_app(cfg)
    logger.info("Starting wa-mcp read-only server on %s:%d/mcp", cfg.mcp_host, cfg.mcp_port)
    uvicorn.run(
        app,
        host=cfg.mcp_host,
        port=cfg.mcp_port,
        log_level=cfg.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    main()
