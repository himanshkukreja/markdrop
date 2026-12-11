"""MCP tools for the user's own account (routers/me.py, routers/oauth.py, routers/auth.py,
routers/creator_analytics.py PATCH /me/preferences, routers/personal.py GET /me/recent).

READ: ``list_api_tokens`` (names, prefixes, last use: never a secret), ``list_connected_apps``, ``list_recent``.
WRITE: ``revoke_api_token`` and ``disconnect_app`` (confirm), ``update_my_account`` (display name, weekly
analytics email, page-mention and sign-off emails).

No tool creates a token or returns a secret: a new API token is made in Settings › API tokens, where it is
shown once. The services are the website's (services/api_token.py, services/oauth_server.py,
services/user.py, services/analytics_digest.py, services/notifications.py, services/personal.py).
"""

from __future__ import annotations

from bson import ObjectId

from app.mcp.auth import READ, WRITE
from app.mcp.tools import Context, Tool, ToolError, _ann, _out, actor_of
from app.services.file_types import FILE_TYPES

_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_O = {"type": "object"}
_CONFIRM = {"type": "boolean", "description": "Must be true: the user has confirmed this, after you told them what it does."}


def _iso(v) -> str | None:
    return v.isoformat() if hasattr(v, "isoformat") else (v if isinstance(v, str) else None)


async def list_api_tokens(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import api_token

    rows = [{"id": str(r["_id"]), "name": r.get("name") or "", "prefix": r.get("prefix") or "",
             "created_at": _iso(r.get("created_at")), "last_used_at": _iso(r.get("last_used_at"))}
            for r in await api_token.list_tokens(ctx.db, ctx.user.id)]
    if not rows:
        return "The user has no API tokens.", {"tokens": []}
    lines = [f"- {t['name']} ({t['prefix']}…, id {t['id']}): made {t['created_at'] or '?'}, last used "
             f"{t['last_used_at'] or 'never'}" for t in rows]
    return "API tokens (the secrets are never shown again):\n" + "\n".join(lines), {"tokens": rows}


async def revoke_api_token(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import api_token

    ref = (args.get("token") or "").strip()
    rows = await api_token.list_tokens(ctx.db, ctx.user.id)
    hit = [r for r in rows if str(r["_id"]) == ref] or \
          [r for r in rows if ref and (r.get("name") or "").casefold() == ref.casefold()] or \
          [r for r in rows if ref and len(ref) >= 6 and (r.get("prefix") or "").startswith(ref)]
    if len(hit) > 1:
        raise ToolError("More than one token matches: " + ", ".join(f"{r.get('name')} (id {r['_id']})" for r in hit)
                        + ". Pass the id.")
    if not hit:
        raise ToolError(f"No API token matches “{ref}”. list_api_tokens shows them.")
    r = hit[0]
    if args.get("confirm") is not True:
        raise ToolError(f"Revoking {r.get('name')} stops everything that uses it at once (a script, the CLI, the VS "
                        "Code extension). Ask the user to confirm, then call again with confirm: true.")
    if not await api_token.revoke_token(ctx.db, ctx.user.id, str(r["_id"])):
        raise ToolError("Token not found.")
    return f"Revoked the API token {r.get('name')}.", {"revoked": True, "id": str(r["_id"]), "name": r.get("name")}


async def list_connected_apps(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import oauth_server

    rows = [{"client_id": r["client_id"], "name": r["name"], "scopes": list(r.get("scopes") or []),
             "connected_at": _iso(r.get("connected_at")), "last_used_at": _iso(r.get("last_used_at")),
             "this_app": r["client_id"] == ctx.client_id}
            for r in await oauth_server.list_connections(ctx.db, ctx.user.id)]
    if not rows:
        return "No AI apps are connected.", {"apps": []}
    lines = [f"- {a['name']}{' (this app)' if a['this_app'] else ''}: "
             f"{'read and write' if 'documents:write' in a['scopes'] else 'read only'}, connected "
             f"{a['connected_at'] or '?'}, last used {a['last_used_at'] or 'never'}" for a in rows]
    return "Connected apps:\n" + "\n".join(lines), {"apps": rows}


async def disconnect_app(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import oauth_server

    ref = (args.get("app") or "").strip()
    rows = await oauth_server.list_connections(ctx.db, ctx.user.id)
    hit = [r for r in rows if r["client_id"] == ref] or \
          [r for r in rows if ref and (r.get("name") or "").casefold() == ref.casefold()]
    ids = list(dict.fromkeys(r["client_id"] for r in hit))
    if len(ids) > 1:
        raise ToolError("More than one app is called that: " + ", ".join(f"{r['name']} ({r['client_id']})" for r in hit)
                        + ". Pass its client_id (list_connected_apps).")
    if not ids:
        raise ToolError(f"No connected app matches “{ref}”. list_connected_apps shows them.")
    name = hit[0]["name"]
    this = ids[0] == ctx.client_id
    if args.get("confirm") is not True:
        raise ToolError(f"Disconnecting {name} signs it out of Markdrop" + (" — that is this app, so this "
                        "conversation loses access" if this else "") + ". Ask the user to confirm, then call again "
                        "with confirm: true.")
    if not await oauth_server.disconnect(ctx.db, ctx.user.id, ids[0]):
        raise ToolError("That app isn't connected.")
    return (f"Disconnected {name}." + (" This app no longer has access." if this else ""),
            {"disconnected": True, "client_id": ids[0], "name": name, "this_app": this})


_MODES = ["instant", "hourly", "daily", "off"]


async def update_my_account(ctx: Context, args: dict) -> tuple[str, dict]:
    """PATCH /auth/me (display name) and PATCH /me/preferences (analytics digest, email modes)."""
    from app.services import analytics_digest as digest
    from app.services import notifications
    from app.services import user as user_service

    name = args.get("name")
    modes = {k: args[a] for a, k in (("page_mention_emails", "mention"), ("signoff_emails", "signoff_requested"))
             if args.get(a) is not None}
    dig = args.get("analytics_digest")
    if name is None and not modes and dig is None:
        raise ToolError("Nothing to change: pass name, analytics_digest, page_mention_emails or signoff_emails.")
    if name is not None and not (1 <= len(name.strip()) <= 80):
        raise ToolError("A name is 1 to 80 characters.")
    if any(v not in notifications.MODES for v in modes.values()):
        raise ToolError("Email settings are one of: " + ", ".join(notifications.MODES) + ".")
    if dig is not None and dig not in ("weekly", "off"):
        raise ToolError("analytics_digest is weekly or off.")
    if name is not None:
        await user_service.update_name(ctx.db, ctx.user.id, name.strip())
    if dig is not None:
        await digest.set_preference(ctx.db, ctx.user.id, dig)
    if modes:
        await notifications.set_modes(ctx.db, ctx.user.id, modes)
    row = await ctx.db["users"].find_one({"_id": ObjectId(ctx.user.id)},
                                         {"name": 1, "analytics_digest": 1, "email_notify": 1, "mention_emails": 1}) or {}
    em = notifications.email_modes(row)
    out = {"name": row.get("name"), "analytics_digest": "off" if row.get("analytics_digest") == "off" else "weekly",
           "page_mention_emails": em.get("mention"), "signoff_emails": em.get("signoff_requested")}
    return (f"Saved. Name: {out['name'] or '(none)'}; weekly analytics email: {out['analytics_digest']}; "
            f"page mention emails: {out['page_mention_emails']}; sign-off request emails: {out['signoff_emails']}. "
            "Comment emails: set_comment_notifications."), out


async def list_recent(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import access as access_service
    from app.services import file_types, personal

    t = args.get("type")
    if t and t not in file_types.FILE_TYPES:
        raise ToolError("type is one of: " + ", ".join(file_types.FILE_TYPES) + ".")
    got = await personal.recent(ctx.db, actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp"),
                                limit=int(args.get("limit") or 20), file_type=t)
    items = [{"slug": i.get("slug"), "title": i.get("title"), "url": i.get("url"), "kind": i.get("kind"),
              "type": i.get("type_label"), "workspace": (i.get("workspace") or {}).get("name"),
              "viewed_at": _iso(i.get("viewed_at"))} for i in got["items"]]
    if not items:
        return "Nothing opened recently.", {"items": []}
    return "Recently opened, newest first:\n" + "\n".join(
        f"- {i['title'] or i['slug']} ({i['type'] or i['kind']}) {i['url']}" for i in items), {"items": items}


ACCOUNT_TOOLS: list[Tool] = [
    Tool(name="list_api_tokens", title="The user's API tokens", scope=READ,
         description=("The user's personal API tokens (Settings › API tokens; used by scripts, the CLI and the VS "
                      "Code extension): name, the first characters, when made and last used. Never the secret. "
                      "Revoke one with revoke_api_token; new tokens are made only on the website."),
         input_schema={"type": "object", "properties": {}},
         output_schema=_out({"tokens": {"type": "array", "items": _out({"id": _STR, "name": _STR, "prefix": _STR,
                                                                          "created_at": _NSTR, "last_used_at": _NSTR})}}),
         annotations=_ann(True, False, True), handler=list_api_tokens),
    Tool(name="revoke_api_token", title="Revoke an API token", writes=True, scope=WRITE,
         description=("Revoke one of the user's API tokens (its id, name or first characters, from list_api_tokens): "
                      "everything using it stops at once. Confirm with the user, then pass confirm: true."),
         input_schema={"type": "object", "properties": {"token": {"type": "string", "minLength": 1, "maxLength": 100},
                                                        "confirm": _CONFIRM}, "required": ["token", "confirm"]},
         output_schema=_out({"revoked": {"type": "boolean"}, "id": _STR, "name": _NSTR}),
         annotations=_ann(False, True, True), handler=revoke_api_token),
    Tool(name="list_connected_apps", title="AI apps connected to the account", scope=READ,
         description=("The AI apps connected to the user's Markdrop account (Settings › Connected apps): name, "
                      "read-only or read-and-write, when connected and last used; this_app marks the one calling."),
         input_schema={"type": "object", "properties": {}},
         output_schema=_out({"apps": {"type": "array", "items": _out({
             "client_id": _STR, "name": _STR, "scopes": {"type": "array", "items": _STR}, "connected_at": _NSTR,
             "last_used_at": _NSTR, "this_app": {"type": "boolean"}})}}),
         annotations=_ann(True, False, True), handler=list_connected_apps),
    Tool(name="disconnect_app", title="Disconnect an AI app", writes=True, scope=WRITE,
         description=("Disconnect an AI app from the user's account (its name or client_id, from list_connected_apps): "
                      "its sign-in ends and it must be approved again to come back. Disconnecting this app ends this "
                      "conversation's access. Confirm with the user, then pass confirm: true."),
         input_schema={"type": "object", "properties": {"app": {"type": "string", "minLength": 1, "maxLength": 300},
                                                        "confirm": _CONFIRM}, "required": ["app", "confirm"]},
         output_schema=_out({"disconnected": {"type": "boolean"}, "client_id": _STR, "name": _STR,
                             "this_app": {"type": "boolean"}}),
         annotations=_ann(False, True, True), handler=disconnect_app),
    Tool(name="update_my_account", title="Change the user's name and email preferences", writes=True, scope=WRITE,
         description=("Change the user's own account settings: name (the display name others see), "
                      "analytics_digest (the weekly analytics email: weekly or off), page_mention_emails and "
                      "signoff_emails (instant, hourly, daily or off). Only what is sent changes. Comment "
                      "notifications: set_comment_notifications."),
         input_schema={"type": "object", "properties": {
             "name": {"type": "string", "minLength": 1, "maxLength": 80},
             "analytics_digest": {"type": "string", "enum": ["weekly", "off"]},
             "page_mention_emails": {"type": "string", "enum": _MODES},
             "signoff_emails": {"type": "string", "enum": _MODES}}},
         output_schema=_out({"name": _NSTR, "analytics_digest": _STR, "page_mention_emails": _NSTR, "signoff_emails": _NSTR}),
         annotations=_ann(False, False, True), handler=update_my_account),
    Tool(name="list_recent", title="What the user opened recently", scope=READ,
         description=("The pages, documents and files the user opened most recently, newest first (the Recent "
                      "page), only those they can still open. type narrows to one kind (pdf, video, page…)."),
         input_schema={"type": "object", "properties": {
             "type": {"type": "string", "enum": list(FILE_TYPES), "description": "Only this kind of item."},
             "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}}},
         output_schema=_out({"items": {"type": "array", "items": _O}}),
         annotations=_ann(True, False, True), handler=list_recent),
]
