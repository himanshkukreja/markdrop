"""MCP tools for what the website does with pages, files and templates that MCP couldn't yet
(routers/documents.py backlinks, routers/files.py DELETE a version, routers/pages.py templates).

READ: ``list_backlinks`` (pages that mention, embed or link to an item; only those the user can read).
WRITE: ``delete_file_version`` (frees an old version's space; confirm), ``update_page_template`` (rename,
describe, icon), ``delete_page_template`` (confirm).

Same services and checks as the website: services/page_links.py, services/file_uploads.py (the file's
delete_version permission), services/page_user_templates.py (its admins or whoever saved it).
"""

from __future__ import annotations

from fastapi import HTTPException

from app.mcp.auth import READ, WRITE
from app.mcp.tools import (
    _DOC_REF,
    Context,
    Tool,
    ToolError,
    _ann,
    _out,
    _require_files,
    actor_of,
    http_message,
    iso,
    load_for,
    public_url,
    resolve_doc,
    url_pair,
)
from app.services import access as access_service

_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_O = {"type": "object"}
_CONFIRM = {"type": "boolean", "description": "Must be true: the user has confirmed this, after you told them what it does."}
_TEMPLATE = {"type": "string", "minLength": 1, "maxLength": 200,
             "description": "The template's id (list_page_templates; not a built-in one)."}


async def list_backlinks(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import page_links

    raw = await load_for(ctx, args["document"], "read", "read")
    rows = await page_links.backlinks(ctx.db, raw, actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp"))
    items = [{"slug": r["slug"], "title": r.get("title"), "url": public_url(r["slug"]),
              "kinds": sorted(r.get("kinds") or []), "updated_at": r["updated_at"] if isinstance(r.get("updated_at"), str) else iso(r.get("updated_at"))} for r in rows]
    here = (await url_pair(ctx, raw))["url"]
    if not items:
        return f"No page the user can open links to {here}.", {"url": here, "backlinks": []}
    return (f"{len(items)} page(s) point at {here}:\n" + "\n".join(
        f"- {i['title']} ({', '.join(i['kinds'])}) {i['url']}" for i in items)), {"url": here, "backlinks": items}


async def delete_file_version(ctx: Context, args: dict) -> tuple[str, dict]:
    """DELETE /files/{slug}/versions/{n}: never the current one (the service's 409)."""
    from app.services import file_uploads

    _require_files()
    version = int(args["version"])
    if version < 1:
        raise ToolError("Versions start at 1.")
    ref = await resolve_doc(ctx, args["document"])
    try:
        raw = await file_uploads.owned_artifact(ctx.db, ctx.user, ref.slug, action="delete versions of")
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    if args.get("confirm") is not True:
        raise ToolError(f"Deleting version {version} of {raw['slug']} can't be undone (the current file and other "
                        "versions stay). Ask the user to confirm, then call again with confirm: true.")
    try:
        await file_uploads.delete_version(ctx.db, raw, version)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    url = (await url_pair(ctx, raw))["url"]
    return f"Deleted version {version} of {url}; its space is freed.", {"url": url, "deleted_version": version}


async def update_page_template(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import page_user_templates

    name, desc, icon = args.get("name"), args.get("description"), args.get("icon")
    if name is None and desc is None and icon is None:
        raise ToolError("Nothing to change: pass name, description or icon (\"\" clears the icon).")
    try:
        got = await page_user_templates.update_meta(
            ctx.db, ctx.user, args["template"].strip(), name=name, description=desc,
            icon=icon or None, clear_icon=icon is not None and not icon.strip())
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = {"id": str(got.get("id")), "name": got.get("name"), "description": got.get("description"),
           "icon": got.get("icon")}
    return f"Updated the template {out['name']}.", out


async def delete_page_template(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import page_user_templates

    tid = args["template"].strip()
    try:
        raw = await page_user_templates.load(ctx.db, tid, ctx.user, manage=True)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    name = raw.get("title") or tid
    if args.get("confirm") is not True:
        raise ToolError(f"Deleting the template {name} removes it and its sub-pages for everyone who uses it (pages "
                        "already made from it stay). Ask the user to confirm, then call again with confirm: true.")
    try:
        await page_user_templates.delete(ctx.db, ctx.user, tid)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    return f"Deleted the template {name}. Pages made from it are unchanged.", {"deleted": True, "id": str(raw["_id"]),
                                                                              "name": name}


CONTENT_EXTRA_TOOLS: list[Tool] = [
    Tool(name="list_backlinks", title="Pages that link to an item", scope=READ,
         description=("The pages that mention, embed or link to a page, document or file (its Backlinks), newest "
                      "first, only those the user can open; kinds says how each points at it (link, embed, "
                      "mention)."),
         input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
         output_schema=_out({"url": _STR, "backlinks": {"type": "array", "items": _out({
             "slug": _STR, "title": _NSTR, "url": _STR, "kinds": {"type": "array", "items": _STR}, "updated_at": _NSTR})}}),
         annotations=_ann(True, False, True), handler=list_backlinks),
    Tool(name="delete_file_version", title="Delete an old version of a file", writes=True, scope=WRITE,
         description=("Delete one old version of an uploaded file to free its space (list_file_versions shows them; "
                      "never the current one). The file's link and other versions stay. Can't be undone: confirm "
                      "with the user, then pass confirm: true."),
         input_schema={"type": "object", "properties": {"document": _DOC_REF, "version": {"type": "integer", "minimum": 1},
                                                        "confirm": _CONFIRM},
                       "required": ["document", "version", "confirm"]},
         output_schema=_out({"url": _STR, "deleted_version": {"type": "integer"}}),
         annotations=_ann(False, True, True), handler=delete_file_version),
    Tool(name="update_page_template", title="Rename or describe a page template", writes=True, scope=WRITE,
         description=("Rename a saved page template, or change its description or icon (an emoji; \"\" clears it). "
                      "A workspace template: its admins or whoever saved it; a personal one: its owner. To change "
                      "its content, edit its page like any other (get_page with its slug)."),
         input_schema={"type": "object", "properties": {
             "template": _TEMPLATE, "name": {"type": "string", "minLength": 1, "maxLength": 120},
             "description": {"type": "string", "maxLength": 300}, "icon": {"type": "string", "maxLength": 16}},
             "required": ["template"]},
         output_schema=_out({"id": _STR, "name": _NSTR, "description": _NSTR, "icon": _NSTR}, ["id", "name"]),
         annotations=_ann(False, False, True), handler=update_page_template),
    Tool(name="delete_page_template", title="Delete a page template", writes=True, scope=WRITE,
         description=("Delete a saved page template and its sub-pages (a workspace template: its admins or whoever "
                      "saved it). Pages already made from it don't change. Confirm with the user, then pass "
                      "confirm: true."),
         input_schema={"type": "object", "properties": {"template": _TEMPLATE, "confirm": _CONFIRM},
                       "required": ["template", "confirm"]},
         output_schema=_out({"deleted": {"type": "boolean"}, "id": _STR, "name": _NSTR}),
         annotations=_ann(False, True, True), handler=delete_page_template),
]
