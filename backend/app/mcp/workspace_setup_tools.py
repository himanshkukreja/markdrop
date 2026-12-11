"""MCP tools for setting up and ending workspaces, invitation links and custom domains
(routers/workspaces.py, routers/workspace_items.py, routers/invites.py, routers/domains.py).

WRITE: ``create_workspace`` (anyone, like Settings › Workspaces › New), ``delete_workspace`` (the owner, with
confirm and the name typed back), ``transfer_workspace`` (the owner hands it to a member; confirm),
``respond_to_invitation`` (preview, accept or decline an invitation link sent to the user),
``add_domain`` / ``verify_domain`` / ``set_primary_domain`` / ``remove_domain`` (admins; remove needs confirm).
READ: ``list_domains`` (members see hosts and state; admins also the DNS records to add).

The rules are the website's: the same services and the same checks (services/workspace.py,
services/invitation.py, services/domain.py); nothing here re-implements a permission.
"""

from __future__ import annotations

import re

from bson import ObjectId
from fastapi import HTTPException

from app.mcp.auth import READ, WRITE
from app.mcp.tools import _WORKSPACE_ARG, Context, Tool, ToolError, _ann, _out, http_message, resolve_workspace

_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_O = {"type": "object"}
_BOOL = {"type": "boolean"}
_CONFIRM = {"type": "boolean", "description": "Must be true: the user has confirmed this, after you told them what it does."}
_DOMAIN = {"type": "string", "minLength": 1, "maxLength": 253,
           "description": "The domain's host (docs.acme.com) or its id (list_domains)."}


def _limit(ctx: Context, rate: str, key: str) -> None:
    """The REST route's own limit (e.g. 10/hour to delete a workspace), per person, on top of the MCP write
    limit. Fails open, like the MCP limiter."""
    try:
        from limits import parse

        from app.limiter import limiter

        hit = limiter.limiter.hit(parse(rate), "mcp", key, ctx.user.id)
    except Exception:  # pragma: no cover - depends on the limiter backend
        return
    if not hit:
        raise ToolError(f"Too many of these right now (at most {rate.replace('/', ' a ')}). Try again later.")


def _need_confirm(args: dict, what: str) -> None:
    if args.get("confirm") is not True:
        raise ToolError(f"{what} Ask the user to confirm, then call again with confirm: true.")


# ── Workspaces ────────────────────────────────────────────────────────────────


async def create_workspace(ctx: Context, args: dict) -> tuple[str, dict]:
    """POST /workspaces: anyone signed in; at most MAX_WORKSPACES_PER_USER owned (the service's 429)."""
    from app.schemas.workspace import WorkspaceCreate
    from app.services import workspace as ws_service

    try:
        name = WorkspaceCreate(name=(args.get("name") or "").strip()).name
    except Exception:
        raise ToolError("Give the workspace a name (1 to 80 characters).")
    _limit(ctx, "10/minute", "ws_create")
    try:
        ws = await ws_service.create_workspace(ctx.db, name, ctx.user)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = {"workspace_id": ws.id, "name": ws.name, "your_role": "owner",
           "settings_url": f"https://markdrop.in/settings/workspaces/{ws.id}"}
    return (f"Created the workspace {ws.name} (id {ws.id}); you own it. Invite people with invite_to_workspace, "
            "change its settings with update_workspace, add a custom domain with add_domain."), out


async def delete_workspace(ctx: Context, args: dict) -> tuple[str, dict]:
    """DELETE /workspaces/{id}: the owner only, the name typed back (services/workspace.delete_workspace
    checks both). Members' documents are released to their owners, never deleted."""
    from app.services import workspace as ws_service

    ws_id, ws, _role = await resolve_workspace(ctx, args["workspace"])
    if ws.owner_id != ctx.user.id:
        raise ToolError("Only the workspace owner can delete it.")
    _need_confirm(args, f"Deleting {ws.name} can't be undone: its members, teams, folders, domains and settings "
                        "go; every document returns to its owner's own library.")
    _limit(ctx, "10/hour", "ws_delete")
    try:
        got = await ws_service.delete_workspace(ctx.db, ws_id, ctx.user.id, (args.get("confirm_name") or "").strip())
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = {"workspace_id": ws_id, "name": ws.name, "deleted": True,
           **{k: int(got.get(k) or 0) for k in ("documents_released", "domains_removed", "members_removed",
                                                 "docs_sites_deleted")}}
    return (f"Deleted the workspace {ws.name}. {out['documents_released']} documents went back to their owners; "
            f"{out['members_removed']} memberships and {out['domains_removed']} domains were removed."), out


async def transfer_workspace(ctx: Context, args: dict) -> tuple[str, dict]:
    """POST /workspaces/{id}/transfer: the owner hands it to an existing member; the old owner becomes admin."""
    from app.mcp.workspace_admin_tools import _member_rows
    from app.services import workspace as ws_service

    ws_id, ws, _role = await resolve_workspace(ctx, args["workspace"])
    if ws.owner_id != ctx.user.id:
        raise ToolError("Only the workspace owner can transfer it.")
    person = (args.get("person") or "").strip()
    members = await _member_rows(ctx, ws_id)
    hit = [m for m in members if m["id"] == person or m["email"] == person.lower()] or \
          [m for m in members if " ".join(m["name"].casefold().split()) == " ".join(person.casefold().split())]
    if len(hit) > 1:
        raise ToolError("More than one member is called that: " + ", ".join(f"{m['name']} (id {m['id']})" for m in hit)
                        + ". Pass the id or email.")
    if not hit:
        raise ToolError(f"No member of {ws.name} matches “{person}”. list_workspace_members shows who is in it.")
    m = hit[0]
    who = m["name"] or m["email"] or m["id"]
    _need_confirm(args, f"Transferring {ws.name} makes {who} its owner and you an admin; only they can give it back.")
    _limit(ctx, "10/hour", "ws_transfer")
    try:
        await ws_service.transfer_ownership(ctx.db, ws_id, ctx.user.id, m["id"])
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    return (f"{who} now owns {ws.name}; you are an admin.",
            {"workspace_id": ws_id, "owner": {"id": m["id"], "name": m["name"]}, "your_role": "admin"})


_TOKEN_RE = re.compile(r"/invite/([A-Za-z0-9_\-]{8,200})")


async def respond_to_invitation(ctx: Context, args: dict) -> tuple[str, dict]:
    """routers/invites.py: preview (what it is for), accept (only the invited address: the service's rule)
    or decline (the token is enough, like the website)."""
    from app.services import invitation as invite_service
    from app.services import workspace as ws_service

    raw = (args.get("invitation") or "").strip()
    m = _TOKEN_RE.search(raw)
    token = m.group(1) if m else raw.rstrip("/").rsplit("/", 1)[-1]
    if not token or not re.fullmatch(r"[A-Za-z0-9_\-]{8,200}", token):
        raise ToolError("That doesn't look like an invitation link (https://markdrop.in/invite/...).")
    action = args.get("action") or "preview"
    invite = await invite_service.find_by_token(ctx.db, token)
    if invite is None:
        raise ToolError("This invitation link isn't valid.")
    ws = await ws_service.get_workspace(ctx.db, invite.workspace_id)
    if ws is None:
        raise ToolError("That workspace no longer exists.")
    base = {"workspace_name": ws.name, "role": invite.role, "email": invite.email,
            "invited_by": invite.invited_by_name}
    _limit(ctx, "20/minute", "invite_respond")
    if action == "preview":
        member = (await ws_service.role_for(ctx.db, invite.workspace_id, ctx.user.id)) is not None
        out = {**base, "action": "preview", "status": invite.effective_status, "workspace_id": None,
               "email_matches": (ctx.user.email or "").strip().lower() == invite.email, "already_member": member}
        return (f"{invite.invited_by_name or 'Someone'} invited {invite.email} to {ws.name} as {invite.role} "
                f"({invite.effective_status})." + ("" if out["email_matches"] else
                                                   f" The user is signed in as {ctx.user.email}, so they can't accept it.")), out
    try:
        if action == "accept":
            ws_id, role = await invite_service.accept_invitation(ctx.db, token, ctx.user)
            return (f"Joined {ws.name} as {role}.",
                    {**base, "action": "accept", "status": "accepted", "role": role, "workspace_id": ws_id,
                     "email_matches": True, "already_member": True})
        await invite_service.decline_invitation(ctx.db, token)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    return (f"Declined the invitation to {ws.name}.",
            {**base, "action": "decline", "status": "declined", "workspace_id": None,
             "email_matches": (ctx.user.email or "").strip().lower() == invite.email, "already_member": False})


# ── Custom domains ────────────────────────────────────────────────────────────


async def _admin_ws(ctx: Context, args: dict) -> tuple[str, object]:
    from app.services import workspace as ws_service

    ws_id, ws, _role = await resolve_workspace(ctx, args["workspace"])
    try:
        await ws_service.require_role(ctx.db, ws_id, ctx.user.id, "admin")
    except HTTPException:
        raise ToolError("Only the workspace's admins and owner manage its domains.")
    _limit(ctx, "20/minute", "ws_domains")
    return ws_id, ws


async def _domain_id(ctx: Context, ws_id: str, ref: str) -> str:
    from app.services import domain as domain_service

    ref = (ref or "").strip()
    if ObjectId.is_valid(ref):
        if await ctx.db["domains"].find_one({"_id": ObjectId(ref), "workspace_id": ws_id}, {"_id": 1}):
            return ref
    host = domain_service.clean_host(ref)
    row = await ctx.db["domains"].find_one({"host": host, "workspace_id": ws_id}, {"_id": 1}) if host else None
    if row is None:
        raise ToolError(f"This workspace has no domain “{ref}”. list_domains shows its domains.")
    return str(row["_id"])


def _shape(resp) -> dict:
    """A DomainResponse (routers/domains.py: full for admins, redacted for others) as the tool returns it."""
    d = resp.model_dump(mode="json")
    records = []
    if d.get("dns_record_value"):
        records.append({"type": "TXT", "name": d["dns_record_name"], "value": d["dns_record_value"],
                        "purpose": "verification"})
    for r in d.get("dns_routing_options") or []:
        records.append({"type": r["type"], "name": r["name"], "value": r["value"], "purpose": "routing"})
    for r in d.get("hosting_records") or []:
        records.append({"type": r.get("type"), "name": r.get("name"), "value": r.get("value"),
                        "purpose": r.get("purpose") or "hosting"})
    return {"id": d["id"], "host": d["host"], "kind": d.get("kind"), "status": d.get("status"),
            "live": bool(d.get("live")), "primary": bool(d.get("is_primary")), "attached": bool(d.get("attached")),
            "last_error": d.get("last_error"), "warning": d.get("warning"),
            "routing_choice_certain": d.get("apex_certain"), "dns_records": records if records else None}


def _domain_line(d: dict) -> str:
    bits = [d["status"] or "pending", "live" if d["live"] else "not serving"] + (["primary"] if d["primary"] else [])
    line = f"- {d['host']} ({', '.join(bits)}; id {d['id']})"
    if d.get("last_error"):
        line += f" — {d['last_error']}"
    for r in d.get("dns_records") or []:
        line += f"\n    {r['purpose']}: {r['type']} {r['name']} → {r['value']}"
    if d.get("dns_records") and d.get("routing_choice_certain") is False:
        line += "\n    (routing: use the first record that your DNS provider allows)"
    return line


async def list_domains(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.models.workspace import role_allows
    from app.routers import domains as domains_router
    from app.services import domain as domain_service

    ws_id, ws, role = await resolve_workspace(ctx, args["workspace"])
    full = role_allows(role, "admin")
    rows = [_shape(domains_router._to_response(d) if full else domains_router._redacted(d))
            for d in await domain_service.list_domains(ctx.db, ws_id)]
    text = (f"Domains of {ws.name}:\n" + "\n".join(_domain_line(d) for d in rows)) if rows else \
        f"{ws.name} has no custom domain yet" + (" (add one with add_domain)." if full else ".")
    if rows and not full:
        text += "\nOnly its admins see the DNS records."
    return text, {"workspace_id": ws_id, "can_manage": full, "domains": rows}


async def add_domain(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.routers import domains as domains_router
    from app.services import domain as domain_service

    ws_id, ws = await _admin_ws(ctx, args)
    try:
        d = await domain_service.add_domain(ctx.db, ws_id, (args.get("host") or "").strip(), args.get("kind") or "app")
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = _shape(domains_router._to_response(d))
    return (f"Added {out['host']} to {ws.name}. Add these DNS records at the domain's DNS provider, then call "
            f"verify_domain:\n" + _domain_line(out)), {"workspace_id": ws_id, "domain": out}


async def verify_domain(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.routers import domains as domains_router
    from app.services import domain as domain_service

    ws_id, ws = await _admin_ws(ctx, args)
    did = await _domain_id(ctx, ws_id, args["domain"])
    try:
        d = await domain_service.verify_domain(ctx.db, ws_id, did)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = _shape(domains_router._to_response(d))
    head = (f"{out['host']} is verified" + (" and serving." if out["live"] else "; it starts serving once its routing "
                                            "record points at Markdrop and the certificate is issued (minutes).")) \
        if out["status"] == "verified" else f"{out['host']} isn't verified yet: DNS changes can take up to an hour."
    return head + "\n" + _domain_line(out), {"workspace_id": ws_id, "domain": out}


async def set_primary_domain(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import domain as domain_service

    ws_id, ws = await _admin_ws(ctx, args)
    did = await _domain_id(ctx, ws_id, args["domain"])
    try:
        await domain_service.set_primary(ctx.db, ws_id, did)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    row = await ctx.db["domains"].find_one({"_id": ObjectId(did)}, {"host": 1})
    host = (row or {}).get("host")
    return (f"{host} is now the address of {ws.name}: links and preview cards use it.",
            {"workspace_id": ws_id, "primary": host})


async def remove_domain(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import domain as domain_service

    ws_id, ws = await _admin_ws(ctx, args)
    did = await _domain_id(ctx, ws_id, args["domain"])
    row = await ctx.db["domains"].find_one({"_id": ObjectId(did)}, {"host": 1})
    host = (row or {}).get("host")
    _need_confirm(args, f"Removing {host} stops {ws.name} answering on it: its links there stop working "
                        "(the markdrop.in links keep working).")
    try:
        await domain_service.remove_domain(ctx.db, ws_id, did)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    return (f"Removed {host} from {ws.name}. Its markdrop.in links keep working; you can delete its DNS records.",
            {"workspace_id": ws_id, "removed": host})


_DOMAIN_OUT = {"type": "object", "properties": {
    "id": _STR, "host": _STR, "kind": _NSTR, "status": _NSTR, "live": _BOOL, "primary": _BOOL, "attached": _BOOL,
    "last_error": _NSTR, "warning": _NSTR, "routing_choice_certain": {"type": ["boolean", "null"]},
    "dns_records": {"type": ["array", "null"], "items": _O}}, "required": ["id", "host", "status", "live", "primary"]}
_WS_DOMAIN = {"type": "object", "properties": {"workspace": _WORKSPACE_ARG, "domain": _DOMAIN},
              "required": ["workspace", "domain"]}

WORKSPACE_SETUP_TOOLS: list[Tool] = [
    Tool(name="create_workspace", title="Create a workspace", writes=True, scope=WRITE,
         description=("Create a new workspace the user owns (like Settings › Workspaces › New): a shared space for "
                      "a team's pages, files, folders, teams and meetings, with its own members, settings and "
                      "optional custom domain. Afterwards: invite_to_workspace, update_workspace, add_domain. "
                      "A person can own a limited number of workspaces."),
         input_schema={"type": "object", "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 80}},
                       "required": ["name"]},
         output_schema=_out({"workspace_id": _STR, "name": _STR, "your_role": _STR, "settings_url": _STR}),
         annotations=_ann(False, False, False), handler=create_workspace),
    Tool(name="delete_workspace", title="Delete a workspace", writes=True, scope=WRITE,
         description=("Delete a workspace for good (its owner only; admins can't). Its members, teams, folders, "
                      "domains, settings and meeting connections go; documents and files are never deleted: each "
                      "returns to its owner's own library with its link. Can't be undone: tell the user exactly "
                      "this, get their confirmation, then pass confirm: true and confirm_name (the workspace's exact "
                      "name, as the website asks). To leave instead: update_workspace_member person \"me\" remove."),
         input_schema={"type": "object", "properties": {
             "workspace": _WORKSPACE_ARG, "confirm": _CONFIRM,
             "confirm_name": {"type": "string", "minLength": 1, "maxLength": 80,
                              "description": "The workspace's name, typed exactly."}},
             "required": ["workspace", "confirm", "confirm_name"]},
         output_schema=_out({"workspace_id": _STR, "name": _STR, "deleted": _BOOL, "documents_released": {"type": "integer"},
                             "domains_removed": {"type": "integer"}, "members_removed": {"type": "integer"},
                             "docs_sites_deleted": {"type": "integer"}}),
         annotations=_ann(False, True, False), handler=delete_workspace),
    Tool(name="transfer_workspace", title="Hand a workspace to another member", writes=True, scope=WRITE,
         description=("Make another member the owner of a workspace (its owner only). The user becomes an admin; "
                      "documents, access and domains don't change. Only the new owner can give it back: confirm "
                      "with the user, then pass confirm: true. person: a member's id, email or full name "
                      "(list_workspace_members)."),
         input_schema={"type": "object", "properties": {
             "workspace": _WORKSPACE_ARG, "person": {"type": "string", "minLength": 1, "maxLength": 254},
             "confirm": _CONFIRM}, "required": ["workspace", "person", "confirm"]},
         output_schema=_out({"workspace_id": _STR, "owner": _O, "your_role": _STR}),
         annotations=_ann(False, True, True), handler=transfer_workspace),
    Tool(name="respond_to_invitation", title="Open, accept or decline a workspace invitation", writes=True, scope=WRITE,
         description=("A workspace invitation link from an email (https://markdrop.in/invite/...): action preview "
                      "(default: which workspace, the role, who invited, whether the user's account is the invited "
                      "address), accept (joins the workspace; only the invited email address can) or decline. "
                      "Accept or decline only when the user asked to."),
         input_schema={"type": "object", "properties": {
             "invitation": {"type": "string", "minLength": 8, "maxLength": 2048,
                            "description": "The invitation link, or the token at its end."},
             "action": {"type": "string", "enum": ["preview", "accept", "decline"], "default": "preview"}},
             "required": ["invitation"]},
         output_schema=_out({"workspace_name": _STR, "role": _STR, "email": _STR, "invited_by": _NSTR, "action": _STR,
                             "status": _STR, "workspace_id": _NSTR, "email_matches": _BOOL, "already_member": _BOOL},
                            ["workspace_name", "role", "action", "status"]),
         annotations=_ann(False, False, True), handler=respond_to_invitation),
    Tool(name="list_domains", title="A workspace's custom domains", scope=READ,
         description=("A workspace's custom domains (docs.acme.com) and their state: pending, verified, live "
                      "(serving), primary, the last error. For its admins also the DNS records to add at the "
                      "domain's DNS provider: a TXT record (verification) and a CNAME or A record (routing). "
                      "Workspace members."),
         input_schema={"type": "object", "properties": {"workspace": _WORKSPACE_ARG}, "required": ["workspace"]},
         output_schema=_out({"workspace_id": _STR, "can_manage": _BOOL, "domains": {"type": "array", "items": _DOMAIN_OUT}}),
         annotations=_ann(True, False, True), handler=list_domains),
    Tool(name="add_domain", title="Add a custom domain to a workspace", writes=True, scope=WRITE,
         description=("Add a custom domain (a subdomain such as docs.acme.com is easiest) to a workspace, so its "
                      "pages and files open at that address (its admins and owner). Returns the DNS records the "
                      "user must add at their DNS provider; then call verify_domain. kind app (default) serves "
                      "pages; cdn serves only uploaded files."),
         input_schema={"type": "object", "properties": {
             "workspace": _WORKSPACE_ARG, "host": {"type": "string", "minLength": 3, "maxLength": 253},
             "kind": {"type": "string", "enum": ["app", "cdn"], "default": "app"}}, "required": ["workspace", "host"]},
         output_schema=_out({"workspace_id": _STR, "domain": _DOMAIN_OUT}),
         annotations=_ann(False, False, False), handler=add_domain),
    Tool(name="verify_domain", title="Check a custom domain's DNS now", writes=True, scope=WRITE,
         description=("Check a workspace domain's DNS records now (its admins and owner), like Verify in Settings › "
                      "Domains: once the TXT record matches it is verified and goes live when its routing record "
                      "points at Markdrop. Says what is still missing."),
         input_schema=_WS_DOMAIN,
         output_schema=_out({"workspace_id": _STR, "domain": _DOMAIN_OUT}),
         annotations=_ann(False, False, True), handler=verify_domain),
    Tool(name="set_primary_domain", title="Make a domain the workspace's address", writes=True, scope=WRITE,
         description=("Make a verified domain the workspace's primary address: the one its links and preview cards "
                      "use (its admins and owner)."),
         input_schema=_WS_DOMAIN, output_schema=_out({"workspace_id": _STR, "primary": _NSTR}),
         annotations=_ann(False, False, True), handler=set_primary_domain),
    Tool(name="remove_domain", title="Remove a custom domain", writes=True, scope=WRITE,
         description=("Remove a custom domain from a workspace (its admins and owner): its links on that domain stop "
                      "working; markdrop.in links keep working. Confirm with the user, then pass confirm: true."),
         input_schema={"type": "object", "properties": {"workspace": _WORKSPACE_ARG, "domain": _DOMAIN, "confirm": _CONFIRM},
                       "required": ["workspace", "domain", "confirm"]},
         output_schema=_out({"workspace_id": _STR, "removed": _NSTR}),
         annotations=_ann(False, True, True), handler=remove_domain),
]
