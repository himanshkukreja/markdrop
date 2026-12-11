"""JSON-RPC dispatch for /mcp, in both protocol eras.

**Handshake era** (2024-11-05 … 2025-11-25; what Claude and ChatGPT speak
today): `initialize` negotiates a version, `notifications/initialized` follows,
then ordinary requests. The server keeps no session: it mints no
`Mcp-Session-Id` and ignores one if sent, because nothing about a request
depends on an earlier one.

**Envelope era** (2026-07-28): there is no handshake. Every request carries
`params._meta["io.modelcontextprotocol/protocolVersion"]` (plus the client's
capabilities) and repeats its version, method and tool name in the
`MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers so intermediaries
can route on them; the body and headers must agree. Results carry
`resultType`, and list results say how long they may be cached.

Errors that mean the request itself was malformed are JSON-RPC errors (with an
HTTP status in the envelope era); anything that went wrong *running* a tool is a
tool result with `isError: true`, so the model can read it and adapt.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi.responses import JSONResponse

from app.config import get_settings
from app.database import get_database
from app.mcp import schema, tools
from app.mcp.auth import Principal, insufficient_scope

settings = get_settings()
log = logging.getLogger(__name__)

HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MODERN_VERSIONS = ("2026-07-28",)
ALL_VERSIONS = (*HANDSHAKE_VERSIONS, *MODERN_VERSIONS)
LATEST_HANDSHAKE = "2025-11-25"

PROTOCOL_VERSION_META = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

SERVER_INFO = {"name": "markdrop", "title": "Markdrop", "version": "1.0.0"}
CAPABILITIES = {"tools": {"listChanged": False}}
INSTRUCTIONS = (
    "Markdrop turns markdown and files into links that open rendered in any browser. "
    "Use publish_document for markdown (notes, reports, docs, AI write-ups) and publish_page "
    "for a complete HTML page or a text file (csv, json, svg). Always give the user the returned "
    "link. Documents are public to anyone with the link unless access is set to private or "
    "password. Never publish secrets or personal data unless the user asked. list_shares and "
    "get_share_status report on peer-to-peer file shares (markdrop.in/share links); this server "
    "can't send or receive those files itself, which needs the markdrop CLI's local MCP server "
    "(markdrop mcp) on the user's computer. "
    "Binary files (video up to 2 GB, PDFs, images): never put file bytes in a tool argument. "
    "For a file on the user's computer, prefer the local server's upload_file / replace_file "
    "(markdrop mcp), which read it from disk. If you only have this server but can run shell "
    "commands where the file is, use create_upload (with target_slug to replace the file behind "
    "an existing link, keeping its URL, access and views), run the split + curl commands it "
    "returns, then complete_upload (poll get_upload_status if it says 'verifying'). Several "
    "files: create_uploads (up to 50), run its one shell block, then complete_uploads; several "
    "images for a page: create_page_image_uploads / complete_page_image_uploads. Replacing "
    "keeps the previous version: list_file_versions and restore_file_version undo a replace. "
    "get_file_info describes a file (size, duration, dimensions, version). "
    "Workspaces: when the user mentions a workspace, team space, folder or custom domain, call "
    "list_workspaces / list_folders and pass workspace (and folder) to publish_document, "
    "publish_page or create_upload, or file an existing document with add_to_workspace. A "
    "document has one access level for every address it has (markdrop.in and its workspace's "
    "domains); 'workspace' access means members only. Give the user the returned url, which is "
    "the workspace's own domain when it has a live one; markdrop_url opens the same item on "
    "markdrop.in (domain_url names the domain address, null without one): mention both when "
    "the user may want either. get_document and get_file_info accept "
    "links on a workspace's custom domain too. "
    "get_viewers says who has a document open right now and where they're reading, with the "
    "page's own rules (anonymous people stay anonymous); set_presence lets the owner turn that off. "
    "Pages: create_page makes a page for the block editor (from a template, see "
    "list_page_templates; in a workspace folder; or inside another page, whose access it then "
    "shares). Read one with get_page (its rev, sub-pages, embedded items and images; a long page: "
    "outline_only, then sections), then change only what changes: replace_section (one heading's "
    "section; heading null = the text before the first heading), replace_block / insert_after_block / "
    "delete_block (one block by its {#b-…} anchor), update_table_row (one row of a table) or "
    "append_blocks (adds at the end); update_page replaces the whole page (needs base_rev). While "
    "someone is editing the page, those partial edits still work and merge into their editor; only "
    "update_page is refused (say so and try later). insert_embed puts another "
    "Markdrop item in a page (embedded, or as a link); readers who can't open that item see a "
    "locked placeholder. upload_page_image adds an image (![alt](asset:<id>)). list_subpages and "
    "move_page manage sub-pages; when a move changes who can read a page, confirm with the user "
    "before passing confirm_access_change. duplicate_page copies a page with its images (a locked "
    "page gives an unlocked copy). list_workspace_members gives the account ids to mention people "
    "in a page (:person[Name]{id=\"<id>\"}). "
    "delete_document moves an item to the trash for 30 days (restore_document brings it back, list_trash "
    "lists what can be); pass permanent: true only when the user explicitly asks to delete forever. "
    "Access requests: request_edit_access asks a page's owner to let the user edit a page they can only "
    "read; list_access_requests shows requests to decide on (incoming) or the user's own (outgoing); "
    "decide_access_request approves or declines one, and approving gives that person access, so confirm "
    "with the user first. "
    "Running a workspace: get_workspace gives its settings, domains and every integration's state (Slack, Jira, "
    "Zoom, HubSpot, Google Meet) in one call; admins change settings with update_workspace, invite people with "
    "invite_to_workspace and change roles or remove people with update_workspace_member (confirm removals and "
    "sign-in or team-memory changes with the user first). get_document_access says who can open an item and "
    "why; share_with_people with remove: true takes people's access off. move_to_folder moves many items at "
    "once (documents). Meetings: update_meeting (type, series, restricted, regenerate, remove_recording) and "
    "delete_meeting; teams: update_team (leads), update_project, delete_team. "
    "create_workspace makes a new workspace; delete_workspace and transfer_workspace (the owner), remove_domain, "
    "revoke_api_token, disconnect_app, delete_file_version and delete_page_template refuse until called with "
    "confirm: true: say what it does, get the user's yes, then call again. respond_to_invitation previews, accepts "
    "or declines an invitation link. Custom domains: list_domains (with the DNS records for admins), add_domain, "
    "verify_domain, set_primary_domain. The account: list_api_tokens (never secrets), list_connected_apps, "
    "update_my_account, list_recent; set_workspace_home sets a workspace's default Home; list_backlinks."
)
# How long a client may reuse discovery and list results (envelope era).
LIST_TTL_MS = 5 * 60 * 1000
_B64_SENTINEL = re.compile(r"^=\?base64\?(?P<payload>.*)\?=$")


@dataclass
class Reply:
    status: int
    body: dict | None = None
    headers: dict[str, str] = field(default_factory=dict)
    raw_response: JSONResponse | None = None  # e.g. a 403 scope challenge

    def to_response(self):
        from fastapi import Response

        if self.raw_response is not None:
            return self.raw_response
        if self.body is None:
            return Response(status_code=self.status, headers=self.headers)
        return JSONResponse(self.body, status_code=self.status, headers=self.headers)


def _error(status: int, request_id: Any, code: int, message: str, data: Any = None) -> Reply:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return Reply(status, {"jsonrpc": "2.0", "id": request_id, "error": err})


def _result(request_id: Any, result: dict) -> Reply:
    return Reply(200, {"jsonrpc": "2.0", "id": request_id, "result": result})


def decode_header_value(value: str | None) -> str | None:
    """`Mcp-Name` and friends may arrive as =?base64?…?= when the value isn't
    a plain header token. A malformed wrapper decodes to None (never a match)."""
    if value is None:
        return None
    m = _B64_SENTINEL.fullmatch(value)
    if m is None:
        return value
    payload = m.group("payload")
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    if base64.b64encode(decoded).decode("ascii") != payload:
        return None
    try:
        return decoded.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _unsupported_version(request_id: Any, requested: Any) -> Reply:
    return _error(400, request_id, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version",
                  {"supported": list(ALL_VERSIONS), "requested": requested})


# ── Entry point ───────────────────────────────────────────────────────────────


async def handle(message: Any, headers, principal: Principal) -> Reply:
    """Answer one decoded JSON-RPC message. `headers` is the request's
    Starlette Headers (case-insensitive, duplicates preserved)."""
    if isinstance(message, list):
        return _error(400, None, INVALID_REQUEST, "Batch requests are not supported.")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(400, None, INVALID_REQUEST, "Expected a JSON-RPC 2.0 message.")

    if "method" not in message:
        # A client's response to a server request. This server never sends
        # requests, so there is nothing to match it with; accept and move on.
        if "id" in message and ("result" in message or "error" in message):
            return Reply(202)
        return _error(400, message.get("id"), INVALID_REQUEST, "Expected a request or notification.")

    method = message.get("method")
    if not isinstance(method, str):
        return _error(400, message.get("id"), INVALID_REQUEST, "method must be a string.")
    if "id" not in message:
        return Reply(202)  # notification: initialized, cancelled, progress …
    request_id = message["id"]
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        return _error(400, None, INVALID_REQUEST, "id must be a string or an integer.")
    params = message.get("params")
    if params is not None and not isinstance(params, dict):
        return _error(400, request_id, INVALID_PARAMS, "params must be an object.")
    params = params or {}

    meta = params.get("_meta")
    if isinstance(meta, dict) and PROTOCOL_VERSION_META in meta:
        return await _modern(request_id, method, params, meta, headers, principal)
    return await _handshake(request_id, method, params, headers, principal)


# ── Handshake era ─────────────────────────────────────────────────────────────


async def _handshake(request_id, method: str, params: dict, headers, principal: Principal) -> Reply:
    version_header = headers.get("mcp-protocol-version")
    if method != "initialize" and version_header is not None and version_header not in ALL_VERSIONS:
        return _unsupported_version(request_id, version_header)

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in HANDSHAKE_VERSIONS else LATEST_HANDSHAKE
        return _result(request_id, {
            "protocolVersion": version,
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": [t.listing() for t in tools.TOOLS]})
    if method == "tools/call":
        return await _call_tool(request_id, params, principal, modern=False)
    if method == "resources/list":
        return _result(request_id, {"resources": []})
    if method == "resources/templates/list":
        return _result(request_id, {"resourceTemplates": []})
    if method == "prompts/list":
        return _result(request_id, {"prompts": []})
    return _error(200, request_id, METHOD_NOT_FOUND, f"Method not found: {method[:80]}")


# ── Envelope era ──────────────────────────────────────────────────────────────


def _cacheable(result: dict) -> dict:
    return {**result, "resultType": "complete", "cacheScope": "public", "ttlMs": LIST_TTL_MS}


async def _modern(request_id, method: str, params: dict, meta: dict, headers, principal: Principal) -> Reply:
    if CLIENT_CAPABILITIES_META not in meta:
        return _error(400, request_id, INVALID_PARAMS,
                      f"params._meta is missing the required envelope key: {CLIENT_CAPABILITIES_META}")
    for name in ("mcp-protocol-version", "mcp-method", "mcp-name"):
        if len(headers.getlist(name)) > 1:
            return _error(400, request_id, HEADER_MISMATCH, f"The {name} header was sent more than once.")
    version = meta[PROTOCOL_VERSION_META]
    version_header = headers.get("mcp-protocol-version")
    if version_header is None or version_header != version:
        return _error(400, request_id, HEADER_MISMATCH,
                      "MCP-Protocol-Version header does not match the request envelope's protocol version")
    if headers.get("mcp-method") != method:
        return _error(400, request_id, HEADER_MISMATCH,
                      "Mcp-Method header does not match the request body's method")
    if method == "tools/call":
        name = params.get("name")
        if name is not None and decode_header_value(headers.get("mcp-name")) != name:
            return _error(400, request_id, HEADER_MISMATCH,
                          "Mcp-Name header does not match the request body's 'name' parameter")
    if not isinstance(version, str):
        return _error(400, request_id, INVALID_PARAMS, "The protocol-version envelope value must be a string.")
    if version not in MODERN_VERSIONS:
        return _unsupported_version(request_id, version)

    if method == "server/discover":
        return _result(request_id, _cacheable({
            "supportedVersions": list(ALL_VERSIONS),
            "capabilities": CAPABILITIES,
            "instructions": INSTRUCTIONS,
            "_meta": {SERVER_INFO_META: SERVER_INFO},
        }))
    if method == "tools/list":
        return _result(request_id, _cacheable({"tools": [t.listing() for t in tools.TOOLS]}))
    if method == "tools/call":
        return await _call_tool(request_id, params, principal, modern=True)
    if method == "resources/list":
        return _result(request_id, _cacheable({"resources": []}))
    if method == "prompts/list":
        return _result(request_id, _cacheable({"prompts": []}))
    if method == "ping":
        return _result(request_id, {"resultType": "complete"})
    return _error(404, request_id, METHOD_NOT_FOUND, f"Method not found: {method[:80]}")


# ── tools/call ────────────────────────────────────────────────────────────────


def _tool_result(text: str, structured: dict | None, is_error: bool, modern: bool) -> dict:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if structured is not None:
        result["structuredContent"] = tools.with_domain_url(structured)
    if modern:
        result["resultType"] = "complete"
    return result


def _rate_limited(principal: Principal, writes: bool) -> bool:
    """Per-user ceiling on tool calls (slowapi's storage, so Redis-backed and
    shared with the rest of the API's limits). Fails open: a limiter outage
    shouldn't take the whole server down with it."""
    try:
        from limits import parse

        from app.limiter import limiter

        item = parse(settings.mcp_write_rate_limit if writes else settings.mcp_read_rate_limit)
        return not limiter.limiter.hit(item, "mcp", "write" if writes else "read", principal.user.id)
    except Exception:  # pragma: no cover - depends on the limiter backend
        log.warning("MCP rate limiter unavailable", exc_info=True)
        return False


async def _call_tool(request_id, params: dict, principal: Principal, *, modern: bool) -> Reply:
    name = params.get("name")
    tool = tools.BY_NAME.get(name) if isinstance(name, str) else None
    if tool is None:
        return _error(200 if not modern else 400, request_id, INVALID_PARAMS,
                      f"Unknown tool: {str(name)[:80]}")
    if not principal.has(tool.scope):
        return Reply(403, raw_response=insufficient_scope(tool.scope, request_id))

    started = time.monotonic()
    args = params.get("arguments")
    if args is None:
        args = {}
    ok = False
    error: str | None = None
    rec: dict = {}
    token = tools.AUDIT.set(rec)
    try:
        if not isinstance(args, dict):
            raise tools.ToolError("arguments must be an object.")
        problem = schema.validate(tool.input_schema, args)
        if problem:
            raise tools.ToolError(problem)
        if _rate_limited(principal, tool.writes):
            raise tools.ToolError(
                "Too many requests in a short time. Wait a minute before trying again."
            )
        ctx = tools.Context(db=get_database(), user=principal.user,
                            client_id=principal.client_id, scopes=principal.scopes)
        # Version history labels an AI app's writes with its name (services/page_history.py).
        from app.services import page_history

        page_history.MCP_CLIENT.set(principal.client_id)
        # A write with take_over: true takes the page from whoever is editing it, when the caller
        # may (services/pages.check_write_lock).
        from app.services import pages as pages_service

        take = pages_service.TAKE_OVER.set(bool(args.get("take_over")) and "take_over" in (
            tool.input_schema.get("properties") or {}))
        # Teams (CONTRACT §3): a tool's ``space`` narrows every retrieval it makes (access.Ctx.space).
        from app.services import access as access_service

        sp = args.get("space") if "space" in (tool.input_schema.get("properties") or {}) else None
        if sp:
            from app.services import teams as teams_service

            try:
                teams_service.parse_space(sp)
            except ValueError as exc:
                raise tools.ToolError(str(exc))
        space_token = access_service.SPACE.set(sp if sp and sp != "all" else None)
        try:
            once = await _idempotent_start(ctx.db, principal, tool, args)
            if isinstance(once, tuple):
                text, structured = once
            else:
                try:
                    text, structured = await tool.handler(ctx, args)
                except BaseException:
                    await _idempotent_forget(ctx.db, once)
                    raise
                await _idempotent_done(ctx.db, once, text, structured)
        finally:
            pages_service.TAKE_OVER.reset(take)
            access_service.SPACE.reset(space_token)
        ok = True
        result = _tool_result(text, structured, False, modern)
        if isinstance(structured, dict) and isinstance(structured.get("slug"), str):
            tools.audit_result(slug=structured["slug"])
    except tools.ToolError as exc:
        error = str(exc)
        result = _tool_result(str(exc), getattr(exc, "data", None) or tools.error_fields(exc), True, modern)
    except Exception:
        log.exception("MCP tool %s failed", tool.name)
        error = "internal error"
        result = _tool_result("Something went wrong on Markdrop's side. Try again in a moment.",
                              None, True, modern)
    finally:
        tools.AUDIT.reset(token)
    await _audit(principal, tool.name, ok, int((time.monotonic() - started) * 1000),
                 writes=tool.writes, rec=rec, error=error)
    return _result(request_id, result)


# ── Idempotent retries ────────────────────────────────────────────────────────
# A write tool called with ``idempotency_key`` runs once per (user, tool, key) for a day: a retry
# (a timeout, a dropped connection, an agent that isn't sure) gets the first call's answer instead
# of a second page, a second appended block or a second upload. A failed call is forgotten, so
# its retry runs. fix/collab-audit.

IDEMPOTENCY_RESULT_CHARS = 64_000


async def _idempotent_start(db, principal: Principal, tool, args: dict):
    """None (no key), the stored ``(text, structured)`` (a retry), or the row id to finish."""
    key = args.get("idempotency_key")
    if not tool.writes or not isinstance(key, str) or not key:
        return None
    if len(key) > 200:
        raise tools.ToolError("idempotency_key is too long (at most 200 characters).")
    from pymongo.errors import DuplicateKeyError

    rid = hashlib.sha256(f"{principal.user.id}\x00{tool.name}\x00{key}".encode()).hexdigest()
    try:
        await db["mcp_idempotency"].insert_one({"_id": rid, "state": "running",
                                                "created_at": datetime.now(timezone.utc)})
        return rid
    except DuplicateKeyError:
        row = await db["mcp_idempotency"].find_one({"_id": rid}) or {}
    if row.get("state") == "done":
        return row.get("text") or "", row.get("structured")
    raise tools.ToolError("A call with this idempotency_key is still running. Wait a few seconds, then "
                          "retry with the same key to get its result.")


async def _idempotent_done(db, rid, text: str, structured) -> None:
    if rid is None:
        return
    try:
        if len(text) + len(json.dumps(structured, default=str)) > IDEMPOTENCY_RESULT_CHARS:
            await db["mcp_idempotency"].delete_one({"_id": rid})  # too big to keep: a retry runs again
            return
        await db["mcp_idempotency"].update_one({"_id": rid}, {"$set": {"state": "done", "text": text,
                                                                     "structured": structured}})
    except Exception:  # pragma: no cover - never fail the call that worked
        log.warning("MCP idempotency: couldn't store a result", exc_info=True)


async def _idempotent_forget(db, rid) -> None:
    if rid is not None:
        try:
            await db["mcp_idempotency"].delete_one({"_id": rid})
        except Exception:  # pragma: no cover
            pass


AUDIT_ERROR_CHARS = 200
# Tools whose refusals are fixed sentences about access, placement and links
# (slugs at most): their text is kept in the audit. Any other tool's could
# quote the content it was given (a heading, a section), so only "error".
AUDIT_ERROR_TEXT = frozenset({
    "delete_document", "restore_document", "set_access", "set_slug", "move_page", "move_to_folder",
    "add_to_workspace", "remove_from_workspace", "restore_file_version", "restore_page_version",
    "request_edit_access", "decide_access_request",
})


async def _audit(principal: Principal, tool_name: str, ok: bool, ms: int, *, writes: bool = False,
                 rec: dict | None = None, error: str | None = None) -> None:
    """One row per call: who, through which app, which tool, whether it
    worked and how long it took. A write tool's row also records what it acted
    on (``target``: the slug and id of the document it resolved first,
    ``targets`` when it resolved more than one) and what came of it
    (``result``: the slug after, the items a delete or restore moved as
    ``{slug, doc_id, kind}``, or the error the model was given). Never
    arguments, titles, content or secrets."""
    now = datetime.now(timezone.utc)
    db = get_database()
    row: dict = {
        "user_id": principal.user.id,
        "client_id": principal.client_id,
        "tool": tool_name,
        "ok": ok,
        "ms": ms,
        "ts": now,
    }
    if writes and rec is not None:
        targets = rec.get("targets") or []
        row["target"] = targets[0] if targets else None
        if len(targets) > 1:
            row["targets"] = targets
        result = dict(rec.get("result") or {})
        if error:
            result["error"] = error[:AUDIT_ERROR_CHARS] if tool_name in AUDIT_ERROR_TEXT else "error"
        row["result"] = result
    try:
        await db["mcp_events"].insert_one(row)
        # Adoption in the admin Analytics tab. A per-user pseudonymous visitor id
        # so "visitors" counts people, not calls; no slug or document anywhere.
        vid = "mcp-" + hashlib.sha256(f"{settings.ip_hash_salt}:{principal.user.id}".encode()).hexdigest()[:16]
        await db["traffic_events"].insert_one({
            "sid": None,
            "vid": vid,
            "name": "mcp_tool",
            "path": None,
            "props": {"tool": tool_name, "ok": ok},
            "ts": now,
            "channel": "AI assistants",
            "signed_in": True,
        })
    except Exception:  # pragma: no cover - auditing must never fail a call
        log.warning("MCP audit write failed", exc_info=True)
