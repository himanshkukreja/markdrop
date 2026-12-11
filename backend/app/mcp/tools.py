"""The MCP tool catalogue and what each tool does.

Every tool is a thin layer over the services the website already uses, so the
access rules live in one place: `document.get_document` decides who may read
(password, private, workspace and grant gates included), `access.set_level`
who may change visibility, `document.update_document` / `artifact.*` how
content, passwords and expiry change. Nothing here re-implements a rule; the
only additions are narrower ones (assistants act on the user's *own* documents
for writes and stats) and refusals the API already makes elsewhere
(end-to-end encrypted content is never read or written).

Failures a model can act on are returned as tool errors (`ToolError`), in
plain language, rather than protocol errors.
"""

from __future__ import annotations

import base64
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from bson import ObjectId
from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import ValidationError

from app.config import get_settings
from app.mcp.auth import READ, WRITE
from app.models.user import User
from app.routers import share as share_room
from app.schemas.document import DocumentCreate, DocumentUpdate
from app.services import access as access_service
from app.services import analytics
from app.services import artifact as art_service
from app.services import document as doc_service
from app.services import file_uploads
from app.services import live, r2, viewers
from app.services.doc_ref import heading_title
from app.services.file_types import FILE_TYPES

settings = get_settings()

PUBLIC_BASE = "https://markdrop.in"
NOT_FOUND = "I couldn't find a document at that link, or you don't have access to it."
ENCRYPTED_READ = (
    "That document is end-to-end encrypted, so its contents can't be read here. "
    "Only a browser holding the key from its link can open it."
)
ENCRYPTED_WRITE = (
    "That document is end-to-end encrypted, so it can't be changed here: "
    "its key never leaves the browser that created it."
)
PASSWORD_GATED = (
    "That document is password-protected. Assistants can't unlock passwords; "
    "open the link in a browser instead."
)
NOT_OWNER = "You can only {action} documents you own."

PAGE_TYPES = {
    "html": "text/html",
    "htm": "text/html",
    "txt": "text/plain",
    "csv": "text/csv",
    "json": "application/json",
    "svg": "image/svg+xml",
}
EXPIRY_CHOICES = ["never", "1h", "1d", "7d", "30d"]
ACCESS_CHOICES = ["link", "private", "password"]
# Publishing / set_access also take "workspace" (members of its workspace).
ACCESS_WITH_WORKSPACE = ["link", "private", "password", "workspace"]
SCOPE_CHOICES = ["mine", "workspaces", "shared", "all"]
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# A share link is markdrop.in/share/<room id>.
SHARE_HOSTS = ("markdrop.in", "www.markdrop.in")
BAD_SHARE_LINK = (
    "That doesn't look like a Markdrop share link (https://markdrop.in/share/...) or a share id."
)
# list_shares reads at most this many of the user's newest share events before
# folding them into one row per share, so a heavy sharer can't make it scan
# their whole history.
SHARE_SCAN_ROWS = 2000
# get_document returns at most this much text, so one huge file can't flood a
# model's context; the result says when it was cut.
MAX_RETURNED_CHARS = 200_000


class ToolError(Exception):
    """A failure to report to the model as `isError: true`. ``data``, when
    given, goes out as the result's ``structuredContent`` (it must fit the
    tool's output schema): a refusal the model can act on field by field,
    like delete_folder's listing of what is inside."""

    def __init__(self, message: str = "", data: dict | None = None):
        super().__init__(message)
        self.data = data


# The fields of a refusal worth giving an AI app as structuredContent (the edit lock: who holds the
# page, how long they've been idle, unsaved changes, when it releases, whether it may take over).
_ERROR_FIELDS = ("code", "holder", "idle_s", "idle_text", "dirty", "hidden", "releases_in_s", "releases_at",
                 "releases_text", "can_take_over", "retryable")


def error_fields(exc: BaseException) -> dict | None:
    """``{"error": code, ...}`` from the API error a ToolError was raised over (its
    ``__cause__``/``__context__``) when that error carries a lock refusal; else None."""
    seen = 0
    cur: BaseException | None = exc
    while cur is not None and seen < 5:
        body = getattr(cur, "body", None)
        if isinstance(body, dict) and body.get("code") in ("locked", "take_over_forbidden"):
            out = {k: body[k] for k in _ERROR_FIELDS if k in body}
            return {"error": body["code"], "message": str(exc), **out}
        cur = cur.__cause__ or cur.__context__
        seen += 1
    return None


@dataclass
class Context:
    db: AsyncIOMotorDatabase
    user: User
    client_id: str
    scopes: list[str]


# ── Audit (protocol._audit) ──────────────────────────────────────────────────
# What a call acted on, for the mcp_events row: the documents it resolved (slug
# and id, never a title or content) and what it changed. Set per call by
# protocol._call_tool; tools add to it through audit_target / audit_result.
AUDIT: ContextVar[dict | None] = ContextVar("mcp_audit", default=None)
MAX_AUDIT_TARGETS = 10


def audit_target(raw: dict | None) -> None:
    rec = AUDIT.get()
    if rec is None or not raw or raw.get("_id") is None:
        return
    item = {"slug": raw.get("slug"), "doc_id": str(raw["_id"])}
    targets = rec.setdefault("targets", [])
    if item not in targets and len(targets) < MAX_AUDIT_TARGETS:
        targets.append(item)


def audit_result(**fields: Any) -> None:
    rec = AUDIT.get()
    if rec is not None:
        rec.setdefault("result", {}).update(fields)


def audit_items(raws: list[dict]) -> list[dict]:
    """``[{slug, doc_id, kind}]`` of the items a call removed or brought back."""
    from app.services import pages

    return [{"slug": r.get("slug"), "doc_id": str(r["_id"]) if r.get("_id") is not None else None,
             "kind": pages.deleted_item(r)["kind"]} for r in raws][:50]


@dataclass
class Tool:
    name: str
    title: str
    description: str
    scope: str
    input_schema: dict
    output_schema: dict
    annotations: dict
    handler: Callable[[Context, dict], Awaitable[tuple[str, dict]]]
    writes: bool = False

    def listing(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
            "annotations": {"title": self.title, **self.annotations},
        }


# ── Helpers ───────────────────────────────────────────────────────────────────


def public_url(slug: str) -> str:
    """markdrop.in/<slug>; a local sandbox links to its own frontend instead."""
    front = urlsplit(settings.frontend_url)
    if (front.hostname or "") in ("localhost", "127.0.0.1"):
        return f"{settings.frontend_url.rstrip('/')}/{slug}"
    return f"{PUBLIC_BASE}/{slug}"


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def resolve_ref(value: str) -> str:
    """A slug from a slug, '/slug', 'markdrop.in/slug' or a full link.

    A link's last path segment is the slug, which also covers workspace
    addresses such as docs.acme.com/reports/<slug>. Query strings and
    fragments (an encrypted document's key) are dropped.
    """
    text = (value or "").strip()
    if not text:
        raise ToolError("Give a document slug or its Markdrop link.")
    candidate = text
    if "/" in text or "." in text:
        if "://" in text:
            url = text
        elif text.startswith("/"):
            url = f"{PUBLIC_BASE}{text}"
        else:
            url = f"https://{text}"
        try:
            path = urlsplit(url).path
        except ValueError:
            raise ToolError("That doesn't look like a Markdrop link or slug.")
        segments = [s for s in path.split("/") if s]
        candidate = segments[-1] if segments else ""
    if not _SLUG_RE.match(candidate):
        raise ToolError("That doesn't look like a Markdrop link or slug.")
    return candidate


def access_of(level: str | None, has_password: bool) -> str:
    level = level or "link"
    if level != "link":
        return level
    return "password" if has_password else "link"


def kind_of(kind: str | None) -> str:
    return "artifact" if kind == "artifact" else "document"


def expiry(choice: str | None) -> tuple[str, datetime | None]:
    """DocumentCreate/Update's (expires_in, custom_expires_at) for a choice."""
    if choice == "1h":
        return "custom", datetime.now(timezone.utc) + timedelta(hours=1)
    return (choice or "never"), None


def access_choice(args: dict) -> tuple[str, str | None]:
    """(access, password) from publish arguments. A password alone implies
    password access; password access without one is refused. ("workspace"
    also needs a workspace argument; the publish tools check that.)"""
    password = args.get("password") or None
    access = args.get("access") or ("password" if password else "link")
    if access == "password" and not password:
        raise ToolError('Access "password" needs a password.')
    if password and access != "password":
        raise ToolError('A password only applies when access is "password".')
    return access, password


def http_message(exc: HTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, str) and detail:
        return detail
    return "That didn't work. Try again."


async def load_raw(db: AsyncIOMotorDatabase, slug: str) -> dict:
    raw = await db["documents"].find_one({"slug": slug})
    if not raw:
        raise ToolError(NOT_FOUND)
    return raw


def actor_of(ctx: Context) -> access_service.Actor:
    """The MCP caller as access.can sees them: the user, through their token's
    scopes (writes need documents:write), never with a password."""
    return access_service.Actor(user=ctx.user, cred="mcp", scopes=frozenset(ctx.scopes or []))


def _markdrop_hosts() -> set[str]:
    hosts = {"markdrop.in", "www.markdrop.in"}
    front = (urlsplit(settings.frontend_url).hostname or "").lower()
    if front:
        hosts.add(front)
    if front in ("localhost", "127.0.0.1"):
        hosts.update(("localhost", "127.0.0.1"))
    return hosts


@dataclass
class Ref:
    slug: str
    scope: str | None = None     # workspace id when the link named a custom domain


async def resolve_doc(ctx: Context, value: str) -> Ref:
    """A document reference: slug, markdrop.in link, or a link on one of a
    workspace's own domains. A custom domain must be a *live* app host, and the
    document must belong to that host's workspace — otherwise "not found"
    (unknown hosts never resolve, §4.1 #34)."""
    slug = resolve_ref(value)
    text = (value or "").strip()
    host = ""
    if "/" in text or "." in text:
        url = text if "://" in text else (f"{PUBLIC_BASE}{text}" if text.startswith("/") else f"https://{text}")
        try:
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
    if host and host not in _markdrop_hosts():
        from app.services import urls as urls_service

        row = await urls_service.live_host(ctx.db, host)
        if row is None:
            raise ToolError(NOT_FOUND)
        return Ref(slug, row["workspace_id"])
    return Ref(slug)


def deny(d: access_service.Decision, action: str) -> ToolError:
    """An access.can refusal in the words the tools use."""
    if d.code == "password":
        return ToolError(PASSWORD_GATED)
    if d.code == "scope":
        return ToolError("This needs the documents:write permission, which this app wasn't given.")
    if d.status in (401, 404) and d.code != "account":
        return ToolError(NOT_FOUND)
    if d.code == "wrong_password":
        return ToolError(PASSWORD_GATED)
    if action in _EDITOR_ACTIONS:
        return ToolError(NOT_OWNER.format(action=action).rstrip(".") + " or can edit.")
    return ToolError(NOT_OWNER.format(action=action))


_EDITOR_ACTIONS = {"update", "replace", "see the versions of", "restore versions of", "move",
                   "add pages to", "add images to"}


async def load_for(ctx: Context, value: str, perm: str, action: str) -> dict:
    """The document at ``value`` (following a rename, Q4) if access.can lets
    this caller ``perm`` it."""
    from app.services import document as _doc

    ref = await resolve_doc(ctx, value)
    raw, _moved = await _doc.find_for_read(ctx.db, ref.slug)
    d = await access_service.can(actor_of(ctx), raw, perm, access_service.Ctx(ctx.db, surface="mcp",
                                                                                workspace_scope=ref.scope))
    if not d.allowed:
        # A reader who may not change it is told so; anyone else learns nothing.
        if perm != "read" and d.status == 403:
            raise deny(d, action)
        rd = await access_service.can(actor_of(ctx), raw, "read",
                                      access_service.Ctx(ctx.db, workspace_scope=ref.scope))
        raise deny(rd if not rd.allowed else d, action)
    audit_target(raw)
    return raw


async def read_doc(ctx: Context, value: str):
    """The document through the one read rule (access.can): every gate applies,
    and a custom-domain link is scoped to its workspace."""
    from app.services.document import _doc_from_mongo

    raw = await load_for(ctx, value, "read", "read")
    return _doc_from_mongo(raw)


async def url_pair(ctx: Context, raw_or_doc) -> dict:
    """{url: canonical, markdrop_url, workspace_url, domain_url} for tool output: url is the
    workspace domain's address when it is live, else markdrop.in; markdrop_url always markdrop.in;
    domain_url (= workspace_url) the workspace domain's address, or None."""
    from app.services import urls as urls_service

    slug = raw_or_doc["slug"] if isinstance(raw_or_doc, dict) else raw_or_doc.slug
    ws_url = await urls_service.workspace_url(ctx.db, raw_or_doc)
    return {"url": ws_url or public_url(slug), "markdrop_url": public_url(slug), "workspace_url": ws_url,
            "domain_url": ws_url}


def with_domain_url(value):
    """Every result object that names a ``workspace_url`` also names it ``domain_url`` (2026-11-10:
    both addresses by name), recursively. Applied to every tool's structuredContent."""
    if isinstance(value, dict):
        out = {k: with_domain_url(v) for k, v in value.items()}
        if "workspace_url" in out and "domain_url" not in out:
            out["domain_url"] = out["workspace_url"]
        return out
    if isinstance(value, list):
        return [with_domain_url(v) for v in value]
    return value


_HOSTLIKE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
# Common cross-script lookalikes (after NFKC + casefold + accent stripping).
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j",
    "ѕ": "s", "ԁ": "d", "ӏ": "l", "һ": "h", "ԛ": "q", "ԝ": "w", "в": "b", "к": "k", "м": "m",
    "н": "h", "т": "t", "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v",
    "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x", "γ": "y", "ω": "w", "0": "o", "1": "l",
    "|": "l", "ı": "i", "ℓ": "l",
})


def name_skeleton(name: str) -> str:
    """What a workspace name *looks* like: NFKC, casefolded, invisible and
    combining characters dropped, cross-script lookalikes folded, separators
    collapsed — "Acme", "ACME ", "Αcme" (Greek) and "Acme​" all give "acme"."""
    import unicodedata

    text = unicodedata.normalize("NFKC", name or "").casefold()
    text = "".join(ch for ch in unicodedata.normalize("NFD", text)
                   if unicodedata.category(ch) not in ("Mn", "Cf", "Cc"))
    text = text.translate(_CONFUSABLES).replace("i", "l")  # l / I / i look alike in many fonts
    return " ".join(re.sub(r"[\s_\-.·・]+", " ", text).split())


def _host_of(text: str) -> str | None:
    """The hostname when the reference looks like a domain or URL, else None."""
    host = text.strip().lower()
    if "://" in host:
        host = (urlsplit(host).hostname or "").lower()
    host = host.split("/")[0].split(":")[0].rstrip(".")
    try:
        host = host.encode("idna").decode("ascii") if host else host
    except UnicodeError:
        return host or None
    return host if host and _HOSTLIKE.match(host) else None


async def resolve_workspace(ctx: Context, value: str) -> tuple[str, Any, str]:
    """A workspace the user belongs to: by exact id; or, for anything shaped
    like a domain, by a domain row of one of *their* workspaces (any status —
    a pending domain is still theirs) and never by name; or by a name that
    matches exactly ONE of their workspaces and is not confusable with another
    of them.

    Anyone can create a workspace, name it after yours (or after your domain,
    or with a lookalike letter) and invite you; "publish to Acme" must not
    land in theirs (C4, C-N3). Ambiguous or confusable references are refused
    with the candidates (id and domains) so the caller can pick by id."""
    from app.services import urls as urls_service
    from app.services import workspace as ws_service

    text = (value or "").strip()
    pairs = await ws_service.list_for_user(ctx.db, ctx.user.id)
    if not pairs:
        raise ToolError("The user isn't in any workspace yet.")
    for ws, role in pairs:
        if ws.id == text:
            return ws.id, ws, role

    async def describe(ws) -> str:
        hosts = [r["host"] for r in await ctx.db["domains"].find(
            {"workspace_id": ws.id}).to_list(length=20) if urls_service.is_live(r)]
        return f"{ws.name} (id {ws.id}" + (f", {', '.join(hosts)}" if hosts else "") + ")"

    mine = {ws.id: (ws, role) for ws, role in pairs}
    host = _host_of(text)
    if host is not None:
        rows = await ctx.db["domains"].find({"host": host}, {"workspace_id": 1}).to_list(length=50)
        owners = list(dict.fromkeys(r["workspace_id"] for r in rows if r.get("workspace_id") in mine))
        if len(owners) == 1:
            ws, role = mine[owners[0]]
            return ws.id, ws, role
        if len(owners) > 1:
            listing = "; ".join([await describe(mine[w][0]) for w in owners])
            raise ToolError(f"More than one of the user's workspaces lists the domain {host}: {listing}. "
                            "Name the workspace by its id instead.")
        names = "; ".join([await describe(ws) for ws, _ in pairs])
        raise ToolError(f"None of the user's workspaces has the domain {host}. A domain names a "
                        f"workspace only through its own domain settings, never by a workspace's "
                        f"name. Their workspaces: {names}.")

    wanted = name_skeleton(text)
    lookalikes = [(ws, role) for ws, role in pairs if name_skeleton(ws.name) == wanted]
    exact = [(ws, role) for ws, role in lookalikes
             if " ".join(ws.name.casefold().split()) == " ".join(text.casefold().split())]
    if len(lookalikes) == 1 and len(exact) == 1:
        return exact[0][0].id, exact[0][0], exact[0][1]
    if len(lookalikes) > 1:
        listing = "; ".join([await describe(ws) for ws, _ in lookalikes])
        raise ToolError(f"More than one of the user's workspaces is called '{text}' or something that "
                        f"looks like it: {listing}. Name the workspace by its id or its domain instead.")
    names = "; ".join([await describe(ws) for ws, _ in pairs])
    raise ToolError(f"The user isn't in a workspace matching '{text}'. Their workspaces: {names}.")


async def resolve_folder(ctx: Context, workspace_id: str, folder: str | None) -> str | None:
    from app.services import folder as folder_service

    if not folder or folder.strip() in ("", "/"):
        return None
    try:
        return await folder_service.resolve_ref(ctx.db, workspace_id, folder)
    except HTTPException as exc:
        raise ToolError(http_message(exc))


async def place(ctx: Context, raw: dict, workspace: str | None, folder: str | None,
                access: str | None, password: str | None) -> dict:
    """File a just-created document (born private) into a workspace, then give
    it the asked-for access; on failure it stays private and the error says so."""
    from app.services import library as lib_service

    ws_id, _ws, _role = await resolve_workspace(ctx, workspace)
    folder_id = await resolve_folder(ctx, ws_id, folder)
    actor = access_service.Actor.of(ctx.user)
    actx = access_service.Ctx(ctx.db)
    try:
        await lib_service.add_document(ctx.db, ws_id, str(raw["_id"]), ctx.user, folder_id)
        fresh = await ctx.db["documents"].find_one({"_id": raw["_id"]})
        if access == "password" and password:
            import bcrypt as _bcrypt

            await ctx.db["documents"].update_one(
                {"_id": raw["_id"]},
                {"$set": {"read_password_hash": _bcrypt.hashpw(password.encode(), _bcrypt.gensalt()).decode()}})
            fresh = await ctx.db["documents"].find_one({"_id": raw["_id"]})
            await access_service.set_level(ctx.db, fresh, "link", actor, actx)
        elif access in ("link", "workspace"):
            await access_service.set_level(ctx.db, fresh, access, actor, actx)
    except HTTPException as exc:
        raise ToolError(f"Created {raw['slug']} but couldn't add it to the workspace "
                        f"({http_message(exc)}); it is private to the user.")
    return await ctx.db["documents"].find_one({"_id": raw["_id"]})


async def precheck_workspace(ctx: Context, args: dict) -> tuple[str | None, str | None]:
    """Validate workspace + folder before anything is created (nothing is
    created when either is wrong). Returns (workspace id, folder id)."""
    from app.models.workspace import role_allows

    if not args.get("workspace"):
        if args.get("folder"):
            raise ToolError("A folder needs a workspace: pass workspace too.")
        return None, None
    ws_id, _ws, role = await resolve_workspace(ctx, args["workspace"])
    if not role_allows(role, "member"):
        raise ToolError("The user is a viewer of that workspace, so they can't add documents to it.")
    folder_id = await resolve_folder(ctx, ws_id, args.get("folder"))
    return ws_id, folder_id


async def workspace_default_access(ctx: Context, ws_id: str | None, args: dict,
                                   folder_id: str | None = None) -> str:
    """Not said ⇒ what new items start as in that folder (its default_access,
    else the workspace's)."""
    from app.services import folder as _folder

    if args.get("access") or args.get("password") or not ws_id:
        return access_choice(args)[0]
    return await _folder.effective_default_access(ctx.db, ws_id, folder_id)


async def text_of(doc) -> tuple[str | None, str | None]:
    """(content, note): the readable text of a document or text artifact."""
    if doc.kind != "artifact":
        return doc.content, None
    label = art_service.label_for(doc.mime or "")
    if not art_service.is_syncable(doc.mime) or doc.bundle_prefix:
        return None, f"This is a {label}, not a text file, so only its link is available."
    if not r2.is_configured():
        return None, "File storage isn't available on this server, so the file can't be read."
    content = await art_service.read_content(doc)
    if content is None:
        return None, f"This {label} couldn't be read as text."
    return content, None


def _clip(content: str | None) -> tuple[str | None, bool]:
    if content is not None and len(content) > MAX_RETURNED_CHARS:
        return content[:MAX_RETURNED_CHARS], True
    return content, False


def display_title(doc) -> str | None:
    if doc.encrypted:
        return None
    if doc.title:
        return doc.title
    if doc.kind != "artifact":
        return heading_title(doc.content[:400])
    return doc.original_filename


def share_url(room_id: str) -> str:
    return public_url(f"share/{room_id}")


def resolve_share(value: str) -> str:
    """A share's room id from its link (markdrop.in/share/<id>, with or without
    www or a scheme; a local sandbox's own frontend too) or from the bare id."""
    text = (value or "").strip()
    if not text:
        raise ToolError("Give a Markdrop share link or share id.")
    if share_room._ROOM_ID.match(text):
        return text
    url = text if "://" in text else f"https://{text}"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        raise ToolError(BAD_SHARE_LINK)
    hosts = set(SHARE_HOSTS)
    front = (urlsplit(settings.frontend_url).hostname or "").lower()
    if front in ("localhost", "127.0.0.1"):
        hosts.update(("localhost", "127.0.0.1"))
    elif front:
        hosts.add(front)
    segments = [s for s in parts.path.split("/") if s]
    if (host not in hosts or len(segments) != 2 or segments[0] != "share"
            or not share_room._ROOM_ID.match(segments[1])):
        raise ToolError(BAD_SHARE_LINK)
    return segments[1]


def human_bytes(n: int | None) -> str | None:
    if n is None:
        return None
    if n < 1024:
        return f"{n} bytes"
    size = n / 1024
    for unit in ("KB", "MB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


async def downloads_by_room(db: AsyncIOMotorDatabase, room_ids: list[str]) -> dict[str, int]:
    """Finished downloads per share, as reported by recipients' browsers."""
    if not room_ids:
        return {}
    rows = await db["share_transfers"].aggregate([
        {"$match": {"room_id": {"$in": room_ids}}},
        {"$group": {"_id": "$room_id", "n": {"$sum": 1}}},
    ]).to_list(length=len(room_ids))
    return {r["_id"]: int(r["n"]) for r in rows}


def share_fields(row: dict) -> dict:
    """The owner-only fields of a share, from its folded share_events row."""
    size = row.get("file_size")
    return {
        "file_name": row.get("file_name"),
        "file_count": int(row.get("file_count") or 1),
        "total_bytes": int(size) if isinstance(size, (int, float)) and not isinstance(size, bool) else None,
        "started_at": iso(row.get("started_at")),
    }


def share_label(fields: dict) -> str:
    name = fields["file_name"] or "a file"
    if fields["file_count"] > 1:
        name = f"{name} and {fields['file_count'] - 1} more"
    size = human_bytes(fields["total_bytes"])
    return f"{name} ({size})" if size else name


def _fold_shares(match: dict) -> list[dict]:
    """share_events → one row per share, newest first. A sender that reconnects
    logs the same room again: the newest row describes it, the oldest says when
    it started."""
    return [
        {"$match": match},
        {"$sort": {"ts": -1}},
        {"$limit": SHARE_SCAN_ROWS},
        {"$group": {
            "_id": "$room_id",
            "last": {"$first": "$ts"},
            "started_at": {"$min": "$ts"},
            "file_name": {"$first": "$file_name"},
            "file_size": {"$first": "$file_size"},
            "file_count": {"$first": "$file_count"},
        }},
        {"$sort": {"last": -1, "_id": 1}},
    ]


# ── Tools ─────────────────────────────────────────────────────────────────────


async def publish_document(ctx: Context, args: dict) -> tuple[str, dict]:
    markdown = args["markdown"]
    if len(markdown) > settings.max_content_chars:
        raise ToolError(
            f"Markdown documents are limited to {settings.max_content_chars:,} characters; "
            f"this one has {len(markdown):,}."
        )
    ws_id, folder_id = await precheck_workspace(ctx, args)
    access = await workspace_default_access(ctx, ws_id, args, folder_id)
    password = args.get("password") or None
    if access == "workspace" and not ws_id:
        raise ToolError('Access "workspace" needs a workspace: pass workspace too.')
    expires_in, custom_at = expiry(args.get("expires"))
    title = (args.get("title") or "").strip() or None
    editor = args.get("editor") or "classic"
    if editor not in ("blocks", "classic"):
        raise ToolError('editor is "blocks" (a page, opened in the block editor) or "classic".')
    try:
        data = DocumentCreate(
            title=title,
            content=markdown,
            custom_slug=args.get("slug") or None,
            expires_in=expires_in,  # type: ignore[arg-type]
            custom_expires_at=custom_at,
            read_password=password if not ws_id else None,
            # Born private when it is to be filed; opened once it is (A11).
            access_level="private" if (ws_id or access == "private") else "link",
        )
    except ValidationError:
        raise ToolError("Those publish settings aren't valid. Check the slug, title and password.")
    if ws_id and args.get("slug"):
        # A custom slug beside a folder of that slug is refused before anything exists (B5).
        from app.services import folder as _folder

        try:
            await _folder.assert_doc_fits(ctx.db, ws_id, folder_id, args["slug"])
        except HTTPException as exc:
            raise ToolError(http_message(exc))
    try:
        doc, _secret = await doc_service.create_document(
            ctx.db, data, owner_id=ctx.user.id, extra={"editor": "blocks"} if editor == "blocks" else None)
    except HTTPException as exc:
        raise ToolError(slug_error(args.get("slug"), exc))
    raw = await ctx.db["documents"].find_one({"slug": doc.slug})
    if ws_id:
        raw = await place(ctx, raw, args["workspace"], args.get("folder"), access, password)
    out = {
        **await url_pair(ctx, raw),
        "slug": doc.slug,
        "title": doc.title,
        "access": access,
        "expires_at": iso(doc.expires_at),
        "editor": editor,
    }
    what = "page" if editor == "blocks" else "document"
    return f"Published the {what}: {out['url']} (visible to {await audience(ctx, raw)}).", out


def who_text(access: str, raw: dict | None = None, *, require_auth: bool = False) -> str:
    """Who can open it, in words. In a workspace that requires sign-in a link
    is not public: only its members and the people it is shared with get in
    (with the link), whatever the level says (C13)."""
    if require_auth and access in ("link", "password"):
        return ("members of its workspace and people it is shared with (the workspace requires "
                "sign-in, so the link alone opens nothing)")
    return {"link": "anyone with the link", "private": "only you",
            "password": "anyone with the link and the password",
            "workspace": "members of its workspace (and people it is shared with)"}.get(access, access)


async def audience(ctx: Context, raw: dict | None) -> str:
    """who_text for a stored row (level, password, its workspace's sign-in rule)."""
    from app.services import publicity

    raw = raw or {}
    ra = await publicity.workspace_requires_auth(ctx.db, raw.get("workspace_id"))
    return who_text(access_of(raw.get("access_level"), bool(raw.get("read_password_hash"))), raw,
                    require_auth=ra)


async def publish_page(ctx: Context, args: dict) -> tuple[str, dict]:
    filename = args["filename"].strip().replace("\\", "/").rsplit("/", 1)[-1][:200]
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    mime = PAGE_TYPES.get(ext)
    if mime is None:
        raise ToolError(
            "publish_page takes .html, .htm, .txt, .csv, .json or .svg files. "
            "Use publish_document for markdown."
        )
    payload = args["content"].encode("utf-8")
    if len(payload) > art_service.MAX_SYNC_BYTES:
        mb = art_service.MAX_SYNC_BYTES // (1024 * 1024)
        raise ToolError(f"Files published here can be up to {mb} MB; this one is "
                        f"{len(payload) / (1024 * 1024):.1f} MB.")
    if not r2.is_configured() or not settings.artifact_origin_is_isolated:
        raise ToolError(
            "Publishing files isn't available on this server right now (file storage "
            "isn't configured). publish_document still works for markdown."
        )
    ws_id, folder_id = await precheck_workspace(ctx, args)
    access = await workspace_default_access(ctx, ws_id, args, folder_id)
    password = args.get("password") or None
    if access == "workspace" and not ws_id:
        raise ToolError('Access "workspace" needs a workspace: pass workspace too.')
    level = "private" if (ws_id or access == "private") else "link"
    expires_in, custom_at = expiry(args.get("expires"))
    allowed, _used = await art_service.check_quota(ctx.db, ctx.user.id, len(payload))
    if not allowed:
        raise ToolError("Your Markdrop file storage is full. Delete some files and try again.")

    blob_key = art_service.make_blob_key(ctx.user.id, mime)
    public = not ws_id and not art_service.is_guarded(
        has_password=bool(password), access_level=level)
    # `live`: the bytes may later be replaced in place by update_document, so
    # the edge must revalidate rather than cache them.
    if not await run_in_threadpool(r2.put_bytes, blob_key, payload, mime, public, True):
        raise ToolError("The file couldn't be stored. Try again.")
    title = (args.get("title") or "").strip() or None
    try:
        doc, _secret = await art_service.create_artifact(
            ctx.db,
            user_id=ctx.user.id,
            blob_key=blob_key,
            mime=mime,
            size_bytes=len(payload),
            title=title,
            filename=filename,
            custom_slug=args.get("slug") or None,
            preferred_slug=filename,
            expires_in=expires_in,
            custom_expires_at=custom_at,
            read_password=password if not ws_id else None,
            access_level=level,
        )
    except HTTPException as exc:
        await run_in_threadpool(r2.delete, blob_key)
        raise ToolError(http_message(exc))
    except Exception:
        await run_in_threadpool(r2.delete, blob_key)
        raise
    raw = await ctx.db["documents"].find_one({"slug": doc.slug})
    if ws_id:
        raw = await place(ctx, raw, args["workspace"], args.get("folder"), access, password)
    out = {
        **await url_pair(ctx, raw),
        "slug": doc.slug,
        "title": doc.title,
        "kind": "artifact",
        "access": access,
        "expires_at": iso(doc.expires_at),
    }
    return f"Published {filename}: {out['url']}", out


def _stale(base_rev: int, now) -> str:
    return (f"The document changed since revision {base_rev} (it is at revision {now}). Nothing was "
            "written. Read it again with get_document and redo the change on the newer text.")


async def update_document(ctx: Context, args: dict) -> tuple[str, dict]:
    raw = await load_for(ctx, args["document"], "edit_content", "update")
    slug = raw["slug"]
    if raw.get("encrypted"):
        raise ToolError(ENCRYPTED_WRITE)
    content = args["content"]
    title = args.get("title")
    actor = actor_of(ctx)
    actx = access_service.Ctx(ctx.db, surface="mcp")
    # base_rev (get_document's rev): never write over a version this caller hasn't read — someone
    # (or another AI app) may have changed it since (fix/collab-audit).
    base_rev = args.get("base_rev")
    if base_rev is not None:
        base_rev = int(base_rev)
        if base_rev != int(raw.get("rev") or 1):
            raise ToolError(_stale(base_rev, int(raw.get("rev") or 1)))
    if raw.get("kind") == "artifact":
        if not art_service.is_syncable(raw.get("mime")) or raw.get("bundle_prefix"):
            label = art_service.label_for(raw.get("mime") or "")
            raise ToolError(
                f"That file ({label}) isn't a text file, so it can't be updated here. To replace "
                "its bytes and keep the link, use replace_file in the local Markdrop server "
                "(markdrop mcp) for a file on the user's computer, or create_upload then "
                "complete_upload here when you have a shell."
            )
        if not r2.is_configured():
            raise ToolError("File storage isn't available on this server, so files can't be updated.")
        status, doc = await art_service.sync_push_content(
            ctx.db, str(raw["_id"]), ctx.user.id, content, raw.get("rev", 1), authorized=True
        )
        if status == "conflict":
            raise ToolError("The file changed while it was being updated. Try again.")
        if status == "too_large":
            raise ToolError(art_service.sync_size_error(len(content.encode("utf-8"))))
        if status != "ok" or doc is None:
            raise ToolError("The file couldn't be updated. Try again.")
        if title is not None:
            try:
                after = await art_service.update_settings(
                    ctx.db, slug, actor, actx, title=title, read_password=None,
                    remove_password=False, expires_in=None, custom_expires_at=None,
                )
                from app.services.document import _doc_from_mongo

                doc = _doc_from_mongo(after)
            except HTTPException as exc:
                raise ToolError(http_message(exc))
        live.publish(doc.slug, doc.rev)
        from app.services import revalidate

        await revalidate.purge_doc(ctx.db, raw)
    else:
        if len(content) > settings.max_content_chars:
            raise ToolError(
                f"Markdown documents are limited to {settings.max_content_chars:,} characters."
            )
        try:
            data = DocumentUpdate(
                title=title if title is not None else raw.get("title"),
                content=content,
                base_rev=base_rev,
            )
        except ValidationError:
            raise ToolError("That title or content isn't valid.")
        try:
            after = await doc_service.update_document(ctx.db, slug, data, actor, actx)
        except HTTPException as exc:
            if exc.status_code == 409 and base_rev is not None:
                raise ToolError(_stale(base_rev, (exc.headers or {}).get("X-Markdrop-Rev", "newer")))
            raise ToolError(http_message(exc))
        from app.services.document import _doc_from_mongo

        doc = _doc_from_mongo(after)
    out = {**await url_pair(ctx, await ctx.db["documents"].find_one({"slug": doc.slug}) or raw),
           "slug": doc.slug, "rev": doc.rev, "updated_at": iso(doc.updated_at)}
    return f"Updated {out['url']} (revision {doc.rev}).", out


_WHY_OUT = {"type": ["object", "null"], "description": (
    "Why the user can open it: {role, source (owner | edit_link | shared | folder_person | folder_team | "
    "workspace | workspace_admin | link), text (e.g. \"Inherited from sales/ · Sales team\"), folder: "
    "{id, path, restricted, restricted_by, override, capped} | null}.")}


async def access_why(ctx: Context, raw: dict) -> dict | None:
    """services/folder_access.explain for the MCP user (get_document, get_file_info, get_page)."""
    from app.services import folder_access

    try:
        return await folder_access.explain(actor_of(ctx), raw, access_service.Ctx(ctx.db, surface="mcp"))
    except Exception:  # pragma: no cover - an explanation never fails the read
        return None


async def _doc_meta(ctx: Context, raw: dict) -> dict:
    """workspace_id / folder / workspace_url for get_document (P6)."""
    folder = None
    if raw.get("workspace_id") and raw.get("folder_id"):
        f = await ctx.db["folders"].find_one({"_id": ObjectId(raw["folder_id"])}, {"name": 1}) \
            if ObjectId.is_valid(raw["folder_id"]) else None
        if f:
            folder = {"id": raw["folder_id"], "name": f.get("name"),
                      "path": "/".join(raw.get("folder_path") or [])}
    return {"workspace_id": raw.get("workspace_id"), "folder": folder, "access_why": await access_why(ctx, raw)}


def _page_args(args: dict) -> tuple[int | None, int | None, int | None]:
    """page_from / page_to / part, 1-based; ToolError for a bad one."""
    out = []
    for k in ("page_from", "page_to", "part"):
        v = args.get(k)
        if v is None or v == "":
            out.append(None)
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ToolError(f"{k} must be a whole number (1 is the first).")
        if n < 1:
            raise ToolError(f"{k} must be 1 or more.")
        out.append(n)
    if out[0] and out[1] and out[1] < out[0]:
        raise ToolError("page_to must be at least page_from.")
    return out[0], out[1], out[2]


_PAGED_KEYS = ("unit", "total_pages", "page_from", "page_to", "next_page_from", "scanned",
               "part", "total_parts", "next_part")


async def file_text_paged(raw: dict, doc, args: dict, source: str | None = None,
                          *, html_mode: bool = False, db=None) -> dict | None:
    """A PDF's / deck's / Word or Excel file's text by page, or an HTML file's visible text by part
    (services/doc_text.py); None for other files. {content?, note, unit/total_pages/… or part/…}."""
    from app.services import doc_text

    page_from, page_to, part = _page_args(args)
    try:
        if html_mode:
            return await doc_text.html_paged(raw, part, source)
        if doc.bundle_prefix or not doc_text.pages_for(doc.mime):
            return None
        return await doc_text.paged(raw, page_from, page_to, db=db)
    except doc_text.Unreadable as exc:
        return {"note": str(exc)}
    except ValueError as exc:
        raise ToolError(str(exc))


async def get_document(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import doc_text

    raw = await load_for(ctx, args["document"], "read", "read")
    from app.services.document import _doc_from_mongo

    doc = _doc_from_mongo(raw)
    if doc.encrypted:
        raise ToolError(ENCRYPTED_READ)
    fmt = args.get("format") or "source"
    if fmt not in ("source", "text"):
        raise ToolError("format must be source or text.")
    urls_out = await url_pair(ctx, raw)
    meta = await _doc_meta(ctx, raw)
    if doc.kind == "artifact" and (not art_service.is_syncable(doc.mime) or doc.bundle_prefix):
        # A video, PDF or image: describe the file, plus a PDF's / deck's text by page.
        info = jsonable(await file_uploads.file_info_for(ctx.db, raw))
        out = {
            **urls_out,
            "slug": doc.slug,
            "title": display_title(doc),
            "kind": "artifact",
            "access": access_of(doc.access_level, bool(doc.read_password_hash)),
            "created_at": iso(doc.created_at),
            "updated_at": iso(doc.updated_at),
            "views": doc.views,
            "owner": "you" if doc.owner_id == ctx.user.id else "someone else",
            **meta,
            "file": info,
        }
        head = f"{out['title'] or doc.slug} ({out['url']}): {describe_file(info)}"
        pg = await file_text_paged(raw, doc, args, db=ctx.db)
        if pg is None:
            return head, out
        out.update({k: pg[k] for k in (*_PAGED_KEYS, "content", "note") if pg.get(k) not in (None, "")
                    or (k in _PAGED_KEYS and k in pg)})
        body = pg.get("content")
        return head + (f"\n{pg['note']}" if pg.get("note") else "") + (f"\n\n{body}" if body else ""), out
    content, note = await text_of(doc)
    paged = None
    if doc.kind == "artifact" and doc_text.is_html(doc.mime) and (
            fmt == "text" or args.get("part") or content is None or len(content) > MAX_RETURNED_CHARS):
        # A large HTML file (or one asked for as text): its visible text, a part at a time.
        paged = await file_text_paged(raw, doc, args, content, html_mode=True)
        content, note = paged.get("content"), paged.get("note")
    if doc.kind != "artifact":
        # Person mentions name people only inside the page's circle (services/pages.py).
        from app.services import pages

        content = await pages.content_for(actor_of(ctx), raw, access_service.Ctx(ctx.db))
    content, clipped = _clip(content)
    if clipped:
        note = f"Only the first {MAX_RETURNED_CHARS:,} characters are included."
        if doc.kind == "artifact" and not doc_text.is_html(doc.mime):
            note += " (Only HTML files can be read in parts.)"
    out: dict[str, Any] = {
        **urls_out,
        "slug": doc.slug,
        "title": display_title(doc),
        "kind": kind_of(doc.kind),
        "access": access_of(doc.access_level, bool(doc.read_password_hash)),
        "created_at": iso(doc.created_at),
        "updated_at": iso(doc.updated_at),
        "views": doc.views,
        "owner": "you" if doc.owner_id == ctx.user.id else "someone else",
        # What update_document takes as base_rev (it refuses to write over a newer version).
        "rev": int(doc.rev or 1),
        **meta,
    }
    src = await notion_source_of(ctx, raw)
    if src is not None:
        out["source"] = src
    if paged is not None:
        out.update({k: paged[k] for k in _PAGED_KEYS if k in paged})
        out["format"] = "text"
    elif doc.kind == "artifact" and doc_text.is_html(doc.mime):
        out["format"] = "source"
    if content is not None:
        out["content"] = content
    if note:
        out["note"] = note
    name = out["title"] or doc.slug
    if content is None:
        return f"{name} ({out['url']}): {note}", out
    head = f"{name} ({out['url']})" + (f"\n{note}" if note else "")
    return f"{head}\n\n{content}", out


async def notion_source_of(ctx: Context, raw: dict) -> dict | None:
    """Imported from Notion: where it came from (and, for someone who can edit it, its sync status)."""
    if not raw.get("source"):
        return None
    from app.services.notion_import import source as notion_source

    actor = actor_of(ctx)
    can_edit = bool(await access_service.can(actor, raw, "edit_content", access_service.Ctx(ctx.db)))
    return await notion_source.for_read(ctx.db, raw, ctx.user.id, can_edit=can_edit)


async def scoped_documents(ctx: Context, scope: str, *, query: str | None, kind: str | None,
                           page: int, limit: int, file_type: str | None = None) -> tuple[list, int]:
    """mine: the user's own; workspaces: readable rows of the workspaces they
    belong to (A1 filter); shared: only what others shared with them by email
    (Shared with me); all: mine + workspaces + shared.
    ``file_type``: one of services.file_types.FILE_TYPES (pdf, video, …)."""
    from app.services import file_types
    from app.services import library as lib_service
    from app.services import workspace as ws_service
    from app.services.document import _doc_from_mongo

    if scope == "mine":
        return await doc_service.list_user_documents(ctx.db, ctx.user.id, page, limit, query, kind,
                                                     file_type)
    actor = access_service.Actor.of(ctx.user)
    actx = access_service.Ctx(ctx.db)
    ors: list[dict] = []
    if scope == "shared":
        granted = await access_service.granted_ids(actor, actx)
        if granted:
            ors.append({"_id": {"$in": granted}, "owner_id": {"$ne": ctx.user.id}})
    for ws, _role in (await ws_service.list_for_user(ctx.db, ctx.user.id)) if scope != "shared" else []:
        rf = await access_service.readable_filter(actor, ws.id, actx)
        ors.append({"$and": [*rf.base, rf.readable]})
    if scope == "all":
        ors.append({"owner_id": ctx.user.id})
        granted = await access_service.granted_ids(actor, actx)
        if granted:
            ors.append({"_id": {"$in": granted}})
    if not ors:
        return [], 0
    clauses = [{"$or": ors}, access_service.not_expired_clause(actx.now), access_service.NOT_TEMPLATE]
    kc = lib_service.kind_clause(kind)
    tc = file_types.type_clause(file_type)
    sf = lib_service.search_filter(query)
    clauses += [c for c in (kc, tc, sf) if c]
    q = {"$and": clauses}
    total = await ctx.db["documents"].count_documents(q)
    rows = await ctx.db["documents"].find(q).sort("updated_at", -1).skip((page - 1) * limit).limit(limit).to_list(length=limit)
    out = []
    for r in rows:
        # Belt and braces: every row passes the single read rule (A1).
        if (await access_service.can(actor, r, "read", actx)).allowed:
            out.append(_doc_from_mongo(r))
    return out, total


async def list_documents(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import file_types
    from app.services import urls as urls_service

    limit = int(args.get("limit") or 20)
    kind = {"all": None, "document": "document", "file": "artifact",
            "artifact": "artifact"}[args.get("kind") or "all"]
    file_type = args.get("type") or "all"
    if file_type != "all" and file_type not in file_types.FILE_TYPES:
        raise ToolError(f"type must be one of: all, {', '.join(file_types.FILE_TYPES)}.")
    page = _decode_cursor(args.get("cursor"))
    scope = args.get("scope") or "mine"
    docs, total = await scoped_documents(ctx, scope, query=args.get("query"), kind=kind,
                                         page=page, limit=limit, file_type=file_type)
    hosts = urls_service.HostCache(ctx.db)
    items = []
    for d in docs:
        ws_url = await urls_service.workspace_url(ctx.db, d, hosts)
        items.append({
            "url": ws_url or public_url(d.slug),
            "markdrop_url": public_url(d.slug),
            "domain_url": ws_url,
            "slug": d.slug,
            "title": display_title(d),
            "kind": kind_of(d.kind),
            "type": file_types.type_of(d.kind, d.mime),
            "access": access_of(d.access_level, bool(d.read_password_hash)),
            "views": d.views,
            "updated_at": iso(d.updated_at),
            "encrypted": d.encrypted,
            "owner": "you" if d.owner_id == ctx.user.id else "someone else",
            "workspace_id": d.workspace_id,
        })
    more = page * limit < total
    out = {"items": items, "next_cursor": _encode_cursor(page + 1) if more else None}
    if not items:
        return "No documents found.", out
    lines = [f"- {i['title'] or i['slug']}: {i['url']}" for i in items]
    tail = "\n(More available: pass next_cursor.)" if more else ""
    return f"{len(items)} of {total} document(s):\n" + "\n".join(lines) + tail, out


def _encode_cursor(page: int) -> str:
    return base64.urlsafe_b64encode(f"p:{page}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 1
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        page = int(raw.removeprefix("p:"))
    except (ValueError, UnicodeDecodeError):
        raise ToolError("That cursor isn't valid; start again without one.")
    if page < 1 or page > 10_000:
        raise ToolError("That cursor isn't valid; start again without one.")
    return page


async def set_access(ctx: Context, args: dict) -> tuple[str, dict]:
    reshare = args.get("allow_resharing")
    if reshare is not None and not isinstance(reshare, bool):
        raise ToolError("allow_resharing is true or false.")
    if not args.get("access") and reshare is None:
        raise ToolError("Give access, allow_resharing, or both.")
    raw = await load_for(ctx, args["document"], "change_access" if args.get("access") else "set_resharing",
                         "change access to")
    slug = raw["slug"]
    if reshare is not None:
        try:
            await access_service.set_resharing(ctx.db, raw, reshare, actor_of(ctx),
                                               access_service.Ctx(ctx.db, surface="mcp"))
        except HTTPException as exc:
            raise ToolError(http_message(exc))
    if not args.get("access"):
        final = await load_raw(ctx.db, slug)
        f = await access_service.facts(actor_of(ctx), final, access_service.Ctx(ctx.db, surface="mcp"))
        out = {
            **await url_pair(ctx, final),
            "access": access_of(final.get("access_level"), bool(final.get("read_password_hash"))),
            "expires_at": iso(final.get("expires_at")),
            "allow_resharing": access_service.resharing_allowed(final, f.ws if f.ws_id else None),
        }
        return (f"People {out['url']} is shared with can {'now' if reshare else 'no longer'} add others"
                + (" (never with more access than they have)." if reshare else "; only you can share it.")), out
    access = args["access"]
    password = args.get("password") or None
    if access == "password" and not password:
        raise ToolError('Access "password" needs a password.')
    if access != "password" and password:
        raise ToolError('A password only applies when access is "password".')
    remove_password = bool(args.get("remove_password"))
    if remove_password and access != "link":
        raise ToolError('remove_password only applies when access is "link".')
    if access == "workspace" and not raw.get("workspace_id"):
        raise ToolError("That document isn't in a workspace. Add it to one first "
                        "(add_to_workspace), then it can be workspace-only.")
    expires_in, custom_at = expiry(args["expires"]) if args.get("expires") else (None, None)
    actor = actor_of(ctx)
    actx = access_service.Ctx(ctx.db, surface="mcp")

    # One access level per document (D1). Close before opening: narrowing
    # steps (level down, password added) go first. A stored password is never
    # dropped implicitly: going private or workspace-only leaves it inert, and
    # "link" makes it apply again (policy §1.2, C5) — the REST level change
    # does the same. Only an explicit remove_password removes it.
    try:
        update = DocumentUpdate(
            title=raw.get("title"),
            content=raw["content"],
            read_password=password if access == "password" else None,
            remove_password=remove_password and bool(raw.get("read_password_hash")),
            expires_in=expires_in,  # type: ignore[arg-type]
            custom_expires_at=custom_at,
        )
    except ValidationError:
        raise ToolError("Those access settings aren't valid.")
    try:
        if access in ("private", "workspace"):
            await access_service.set_level(ctx.db, raw, access, actor, actx)
            raw = await load_raw(ctx.db, slug)
        if (update.read_password is not None or update.remove_password or update.expires_in is not None):
            await doc_service.update_document(ctx.db, slug, update, actor, actx)
            raw = await load_raw(ctx.db, slug)
        if access in ("link", "password") and (raw.get("access_level") or "link") != "link":
            await access_service.set_level(ctx.db, raw, "link", actor, actx)
    except HTTPException as exc:
        raise ToolError(http_message(exc))

    final = await load_raw(ctx.db, slug)
    f = await access_service.facts(actor_of(ctx), final, access_service.Ctx(ctx.db, surface="mcp"))
    out = {
        **await url_pair(ctx, final),
        "access": access_of(final.get("access_level"), bool(final.get("read_password_hash"))),
        "expires_at": iso(final.get("expires_at")),
        "allow_resharing": access_service.resharing_allowed(final, f.ws if f.ws_id else None),
    }
    text = f"{out['url']} is now visible to {await audience(ctx, final)}."
    from app.services import publicity

    if (final.get("workspace_id") and out["access"] in ("link", "password")
            and not await publicity.workspace_requires_auth(ctx.db, final.get("workspace_id"))):
        text += (" One access level applies to every address of the document, so it is now "
                 "public on markdrop.in and on its workspace's domains"
                 + (" (with the password)." if out["access"] == "password" else "."))
    elif final.get("read_password_hash") and out["access"] in ("private", "workspace"):
        text += " Its password is kept (inactive) and applies again if it is made a link."
    if access == "link" and final.get("read_password_hash"):
        text += (" It kept its password, so the link alone doesn't open it; set access 'link' with "
                 "remove_password: true to drop the password.")
    return text, out


def _item_name(i: dict) -> str:
    return f"{i['title']!r} ({i['slug']}, {i['kind']})" if i.get("title") else f"{i['slug']} ({i['kind']})"


def _day(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%-d %B %Y") if dt else "?"


async def _trashed_ref(ctx: Context, value: str) -> dict | None:
    """The trash item a reference names (a document's slug or link, or a
    folder's id) when the caller may restore or delete it — else None, which
    reads as "not found" for anything they couldn't delete."""
    from app.services import trash

    ref = await resolve_doc(ctx, value)
    try:
        root, rows, _scope = await trash._scope(ctx.db, actor_of(ctx), ref.slug, access_service.Ctx(ctx.db))
    except HTTPException:
        return None
    for r in rows[:1]:
        if trash.is_folder(r):
            rec = AUDIT.get()
            if rec is not None:
                rec.setdefault("targets", []).append({"folder_id": str(r["_id"])})
        else:
            audit_target(r.get("doc"))
    return {**root, "_rows": rows, "_key": trash.key_of(root)}


async def delete_document(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import trash

    permanent = bool(args.get("permanent"))
    ref = await resolve_doc(ctx, args["document"])
    live_row, _moved = await doc_service.find_for_read(ctx.db, ref.slug)
    if live_row is None:
        row = await _trashed_ref(ctx, args["document"])
        if row is None:
            raise ToolError(NOT_FOUND)
        until = trash.restore_until(row)
        if not permanent:
            audit_result(already_in_trash=True)
            raise ToolError(f"{row['_key']} is already in the trash (until {_day(until)}). Restore it with "
                            "restore_document, or pass permanent: true to delete it forever.")
        rows = row["_rows"]
        try:
            items = await trash.delete_forever(ctx.db, actor_of(ctx), ref.slug)
        except HTTPException as exc:
            raise ToolError(http_message(exc))
        audit_result(permanent=True, from_trash=True,
                     items=audit_items([r["doc"] for r in rows if not trash.is_folder(r)]))
        text = (f"Deleted forever from the trash: {len(items)} item{'s' if len(items) != 1 else ''}"
                + (": " + "; ".join(_item_name(i) for i in items) if items else "") + ". This can't be undone.")
        return text, {"deleted": True, "trashed": False, "slug": row.get("slug") or row["_key"],
                      "restore_until": None, "deleted_items": items, "lifted_items": []}
    raw = await load_for(ctx, args["document"], "delete", "delete")
    slug = raw["slug"]
    kids = None
    if args.get("children") == "delete":
        from app.services import pages

        kids = await pages.descendants(ctx.db, raw, projection={"slug": 1, "kind": 1, "editor": 1})
    try:
        res = await doc_service.delete_document(ctx.db, slug, actor_of(ctx), access_service.Ctx(ctx.db),
                                                children=args.get("children"), expected_id=raw["_id"],
                                                permanent=permanent)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    items, lifted = res["deleted"], res["lifted"]
    gone = {i["slug"] for i in items}
    audit_result(trashed=res["trashed"], permanent=permanent,
                 items=audit_items([r for r in [*(kids or []), raw] if r.get("slug") in gone]),
                 lifted=[i["slug"] for i in lifted])
    n = f"{len(items)} item{'s' if len(items) != 1 else ''}"
    if res["trashed"]:
        text = (f"Moved {n} to the trash: " + "; ".join(_item_name(i) for i in items)
                + f". It can be restored until {_day(res['restore_until'])} with restore_document "
                  f"(or from Trash in Markdrop); after that it is deleted for good.")
    else:
        text = f"Deleted {n} forever: " + "; ".join(_item_name(i) for i in items) + ". This can't be undone."
    if lifted:
        text += " Moved up a level (not deleted): " + "; ".join(_item_name(i) for i in lifted) + "."
    return text, {"deleted": True, "trashed": res["trashed"], "slug": slug,
                  "restore_until": iso(res["restore_until"]), "deleted_items": items, "lifted_items": lifted}


async def restore_document(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import trash

    row = await _trashed_ref(ctx, args["document"])
    if row is None:
        ref = await resolve_doc(ctx, args["document"])
        live_row, _moved = await doc_service.find_for_read(ctx.db, ref.slug)
        if live_row is not None and (await access_service.can(actor_of(ctx), live_row, "read",
                                                              access_service.Ctx(ctx.db))).allowed:
            raise ToolError(f"{live_row['slug']} isn't in the trash: it is live at {public_url(live_row['slug'])}.")
        raise ToolError("I couldn't find that in the trash (it may have been deleted forever after 30 days), "
                        "or it isn't one you can restore. list_trash shows what can be.")
    ref = await resolve_doc(ctx, args["document"])
    try:
        out = await trash.restore(ctx.db, actor_of(ctx), ref.slug)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    after = out.pop("row")
    items = out["restored"]
    audit_result(restored=[i["slug"] for i in items], kind=out["kind"])
    if after:
        urls = await url_pair(ctx, after)
    elif out["slug"]:
        urls = {"url": public_url(out["slug"]), "markdrop_url": public_url(out["slug"]), "workspace_url": None}
    else:
        urls = {"url": None, "markdrop_url": None, "workspace_url": None}
    if out["kind"] == "folder":
        text = (f"Restored the folder {out['title']!r} with {len(items)} item{'s' if len(items) != 1 else ''}"
                + (f" and {out['folders'] - 1} folder(s) inside it" if out["folders"] > 1 else "") + ".")
    else:
        text = (f"Restored {len(items)} item{'s' if len(items) != 1 else ''}: "
                + "; ".join(_item_name(i) for i in items) + f". Link: {urls['url']}.")
    if out["notes"]:
        text += " " + " ".join(out["notes"])
    return text, {"restored": True, "slug": out["slug"] or out["key"], "kind": out["kind"], **urls,
                  "restored_items": items, "notes": out["notes"]}


async def list_trash(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import trash

    ws_id = None
    if args.get("workspace"):
        ws_id, _ws, _role = await resolve_workspace(ctx, args["workspace"])
    try:
        rows = await trash.list_for(ctx.db, actor_of(ctx), workspace_id=ws_id)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    items = []
    for r in rows:
        w = r["where"]
        items.append({
            "slug": r["slug"] or r["key"], "title": r["title"], "kind": r["kind"], "url": r["url"],
            "workspace": (w["workspace"] or {}).get("name") if w["workspace"] else None,
            "folder": (w["folder"] or {}).get("path") or (w["folder"] or {}).get("name") if w["folder"] else None,
            "parent": (w["parent"] or {}).get("slug") if w["parent"] else None,
            "deleted_at": r["deleted_at"], "deleted_by": (r["deleted_by"] or {}).get("name") if r["deleted_by"] else None,
            "restore_until": r["restore_until"], "days_left": r["days_left"], "sub_pages": r["sub_pages"],
            "items_inside": (r.get("contents") or {}).get("items"),
        })
    if not items:
        return "The trash is empty.", {"items": [], "days": trash.DAYS}
    lines = [f"- {_item_name(i)}" + (f" with {i['sub_pages']} sub-page(s)" if i["sub_pages"] else "")
             + (f" with {i['items_inside']} item(s) inside" if i["items_inside"] else "")
             + f", deleted {i['deleted_at'][:10]}, {i['days_left']} day(s) left" for i in items]
    return (f"{len(items)} item(s) in the trash (restore with restore_document; each is deleted for good "
            f"{trash.DAYS} days after it was deleted):\n" + "\n".join(lines)), {"items": items, "days": trash.DAYS}


async def get_document_stats(ctx: Context, args: dict) -> tuple[str, dict]:
    raw = await load_for(ctx, args["document"], "view_stats", "see stats for")
    doc_id = str(raw["_id"])
    data = await analytics.get_analytics(ctx.db, doc_id, "all")
    # Same filter as analytics.reading_stats: a read under two seconds is a bounce.
    depth_rows = await ctx.db["events"].aggregate([
        {"$match": {"doc_id": doc_id, "type": "read", "seconds": {"$gte": 2}}},
        {"$group": {"_id": None, "avg": {"$avg": "$depth"}}},
    ]).to_list(length=1)
    last = await ctx.db["events"].find(
        {"doc_id": doc_id, "type": "view"}, {"ts": 1}
    ).sort("ts", -1).limit(1).to_list(length=1)
    out = {
        "views": int(raw.get("views", 0)),
        "unique_readers": int(data["totals"]["unique_visitors"]),
        "reads": int(data["reading"]["reads"]),
        "avg_read_depth": round(depth_rows[0]["avg"], 1) if depth_rows and depth_rows[0].get("avg") is not None else None,
        "top_referrers": [
            {"referrer": r["referrer"], "views": int(r["views"])} for r in data["referrers"][:5]
        ],
        "last_viewed_at": iso(last[0]["ts"]) if last else None,
    }
    summary = f"{out['views']} view(s), {out['unique_readers']} unique reader(s)"
    if out["avg_read_depth"] is not None:
        summary += f", read {out['avg_read_depth']:.0f}% of the way on average"
    return summary + ".", out


def _viewer_out(v: dict) -> dict:
    """One entry of the page's who's-viewing list, as get_viewers returns it:
    the name or "Anonymous <Animal>" the page shows, never an email, user id or picture."""
    named = "name" in v
    sec = v.get("sec") if isinstance(v.get("sec"), dict) else None
    return {
        "name": v["name"] if named else f"Anonymous {v.get('animal') or 'viewer'}",
        "anonymous": not named,
        "owner": bool(v.get("owner")),
        "state": v.get("state") if v.get("state") in ("active", "away") else "active",
        "section": sec.get("label") if sec else None,
        "you": bool(v.get("you")),
        # Holds the page's edit lock (services/pages.py).
        "editing": bool(v.get("editing")),
    }


def _people_are(n: int) -> str:
    return "1 person is" if n == 1 else f"{n} people are"


async def get_viewers(ctx: Context, args: dict) -> tuple[str, dict]:
    """Who has the document open right now: the snapshot its page shows, under
    the page's rules (services/viewers.py decides who is named). The caller is
    only looking, so they are not added to the list."""
    from app.services.document import _doc_from_mongo

    raw = await load_for(ctx, args["document"], "read", "read")
    # Who is editing is named only for people with a relationship (as on the page).
    related = await viewers.relationship(ctx.db, raw, ctx.user.id) is not None
    snap = viewers.observe(raw["slug"], str(raw["_id"]), enabled=raw.get("show_presence") is not False,
                           encrypted=bool(raw.get("encrypted")), user_id=ctx.user.id, related=related)
    urls_out = await url_pair(ctx, raw)
    name = display_title(_doc_from_mongo(raw))
    where = f"{name} ({urls_out['url']})" if name else urls_out["url"]
    out: dict[str, Any] = {**urls_out, "slug": raw["slug"]}
    if not snap["on"]:
        out.update(presence="off", total=None, viewers=[])
        return (f"Presence is off for this document: the owner of {where} turned off "
                "\"Show who's viewing\", so nobody on it is shown, not even a count."), out
    total = int(snap["total"])
    if snap.get("count_only"):
        out.update(presence="count_only", total=total, viewers=[])
        if not total:
            return f"Nobody is viewing {where} right now.", out
        return (f"{_people_are(total)} viewing {where} right now. It is end-to-end encrypted, so only "
                "the count is shown, never names or sections."), out
    listed = [_viewer_out(v) for v in snap["viewers"]]
    out.update(presence="on", total=total, viewers=listed)
    if not total:
        return f"Nobody is viewing {where} right now.", out
    lines = []
    for v in listed:
        notes = [n for n in ("editing" if v["editing"] else None, "owner" if v["owner"] else None,
                             "you" if v["you"] else None, "away" if v["state"] == "away" else None) if n]
        line = f"- {v['name']}" + (f" ({', '.join(notes)})" if notes else "")
        if v["section"]:
            line += f": {v['section']}"
        lines.append(line)
    if total > len(listed):
        lines.append(f"- and {total - len(listed)} more")
    return f"{_people_are(total)} viewing {where} right now:\n" + "\n".join(lines), out


async def set_presence(ctx: Context, args: dict) -> tuple[str, dict]:
    """The owner's "Show who's viewing" switch (PUT /documents/{slug}/access/presence)."""
    raw = await load_for(ctx, args["document"], "set_resharing", "turn who's viewing on or off for")
    show = bool(args["show"])
    await ctx.db["documents"].update_one({"_id": raw["_id"]}, {"$set": {"show_presence": show}})
    viewers.set_enabled(raw.get("slug"), show)
    out = {**await url_pair(ctx, raw), "slug": raw["slug"], "show_presence": show}
    if show:
        text = (f"Who's viewing is on for {out['url']}: people on it see each other "
                "(names for you, workspace members and people you shared it with; everyone else "
                "as Anonymous <Animal>).")
        if raw.get("encrypted"):
            text += " It is end-to-end encrypted, so only the count is shown."
    else:
        text = (f"Who's viewing is off for {out['url']}: nobody on it is shown, not even a count, "
                "and pages stop reporting where readers are.")
    return text, out


_RANGE_WORDS = {"7d": "the last 7 days", "30d": "the last 30 days", "90d": "the last 90 days", "all": "all time"}
_PREV_WORDS = {"7d": "the 7 days before", "30d": "the 30 days before", "90d": "the 90 days before"}


def _n(value: float) -> str:
    return f"{value:,.0f}"


def _change(now_v: float, prev_v: float | None) -> str | None:
    if not prev_v:
        return None
    d = round(100 * (now_v - prev_v) / prev_v)
    if d == 0:
        return "about the same as"
    return f"{'up' if d > 0 else 'down'} {abs(d)}% on"


async def get_document_analytics(ctx: Context, args: dict) -> tuple[str, dict]:
    """Creator analytics for one of the caller's documents, in the words the
    dashboard uses (services/creator_analytics.py does the arithmetic)."""
    from app.services import creator_analytics as ca
    from app.services import insights as insight_rules
    from app.services import md_outline

    raw = await load_for(ctx, args["document"], "view_stats", "see analytics for")
    rng = args.get("range") or "30d"
    if rng not in ca.RANGES:
        raise ToolError("range must be one of 7d, 30d, 90d or all.")
    w = ca.window(rng)
    db = ctx.db
    ov = await ca.overview(db, raw, w, False)
    kind = ov["doc"]["kind"]
    titles = md_outline.doc_heading_titles(raw)
    title = md_outline.display_title(raw)
    kpis = [{"key": k["key"], "label": k["label"], "value": k["value"], "unit": k["unit"],
             "prev": k.get("prev")} for k in ov["kpis"]]
    by_key = {k["key"]: k for k in ov["kpis"]}
    views, people = by_key["views"]["value"], by_key["people"]["value"]
    out: dict[str, Any] = {
        "slug": raw["slug"],
        "title": title,
        "kind": kind,
        "range": rng,
        "views": views,
        "people": people,
        "kpis": kpis,
        "top_sources": [{"channel": s["channel"], "views": s["views"]} for s in ov["sources"][:5]],
        "insights": [md_outline.plain_insight(i, titles) for i in ov["insights"][:4]],
        "media": None,
        "content": None,
        "pages": None,
    }

    when = _RANGE_WORDS.get(rng, rng)
    lines: list[str] = []
    first = f"“{title}” had {_n(views)} view{'s' if views != 1 else ''} from {_n(people)} " \
            f"{'person' if people == 1 else 'people'} in {when}"
    ch = _change(views, by_key["views"].get("prev"))
    lines.append(f"{first}, {ch} {_PREV_WORDS[rng]}." if ch else f"{first}.")
    if not views:
        lines.append("Nobody has opened it in that time, so there is nothing more to report yet.")
    elif not ov["has_engagement"]:
        lines.append("There is no reading or watching data for it yet, only views.")

    if kind in ca.MEDIA_KINDS:
        rep = await ca.media_report(db, raw, w, False, None)
        dur, pts = rep["dur"] or 0, rep["retention"]
        at: dict[str, float | None] = {}
        if pts and dur:
            at["0:30"] = ca.retention_at(pts, 30) if dur > 30 else None
            for q in (25, 50, 75):
                at[f"{q}%"] = ca.retention_at(pts, dur * q / 100)
            at["end"] = pts[-1]["pct"]
        drop = insight_rules.biggest_drop(pts, dur=dur) if pts and dur else None
        q = rep["qoe"]
        avg = by_key.get("avg_watched", {}).get("value")
        out["media"] = {
            "duration_s": dur or None,
            "sessions": rep["sessions"],
            "retention_at": at,
            "biggest_drop": ({"t": drop["t"], "at": insight_rules.fmt_t(drop["t"]), "delta": drop["delta"]}
                             if drop and drop["delta"] > 0 else None),
            "avg_watched_pct": avg,
            "qoe": {"startup_p50_ms": q["startup_p50_ms"], "stalled_pct": q["stalled_pct"],
                    "failed_pct": q["failed_pct"]},
        }
        noun, verb = ("listeners", "listened to") if kind == "audio" else ("viewers", "watched")
        if avg is not None and rep["sessions"]:
            s = f"On average {noun} {verb} {avg:.0f}% of it"
            if at.get("0:30") is not None:
                s += f", and {at['0:30']:.0f}% were still {'listening' if kind == 'audio' else 'watching'} at 0:30"
            lines.append(s + ".")
        if out["media"]["biggest_drop"]:
            d = out["media"]["biggest_drop"]
            lines.append(f"Most {noun} leave at {d['at']}: {d['delta']:.0f}% stop within 10 seconds of it.")
        if q["startup_p50_ms"] is not None:
            lines.append(f"Playback starts in {q['startup_p50_ms'] / 1000:.1f} s (median); "
                         f"{q['stalled_pct']:.0f}% of plays stalled and {q['failed_pct']:.0f}% failed.")
    elif kind == "doc":
        rep = await ca.content_report(db, raw, w, False)
        blocks = md_outline.fenced_blocks(raw.get("content")) if titles else []
        sections = [{"id": s["id"], "title": md_outline.section_title(s["id"], titles),
                     "reached_pct": s["reached_pct"], "median_s": s["median_s"]}
                    for s in rep["sections"][:15]]
        out["content"] = {
            "read_all_pct": rep["read_all_pct"],
            "median_read_s": rep["median_active_s"],
            "sections": sections,
            "top_copies": [{"section": md_outline.section_title(c["section"], titles),
                            "preview": md_outline.block_preview(blocks, c["hash"]), "n": c["n"]}
                           for c in rep["copies"][:5]],
            "top_links": [{"href": lk["href"], "section": md_outline.section_title(lk["section"], titles),
                           "n": lk["n"]} for lk in rep["links"][:5]],
        }
        if rep["sessions"]:
            lines.append(f"{rep['read_all_pct']:.0f}% of readers read to the end; the median read lasted "
                         f"{ca.fmt_duration(rep['median_active_s'])}.")
        worst = None
        for a, b in zip(sections, sections[1:]):
            d = a["reached_pct"] - b["reached_pct"]
            if d > 0 and (worst is None or d > worst[0]):
                worst = (d, a)
        if worst and worst[0] >= 5:
            lines.append(f"Readers drop off most after “{worst[1]['title']}”: {worst[0]:.0f}% of readers "
                         "don't reach the next section.")
        if out["content"]["top_links"]:
            lk = out["content"]["top_links"][0]
            lines.append(f"The most clicked link is {lk['href']} ({lk['n']} click{'s' if lk['n'] != 1 else ''}).")
    elif kind == "pdf":
        rep = await ca.pages_report(db, raw, w, False)
        bd = rep.get("biggest_drop")
        out["pages"] = {
            "npages": rep["npages"] or None,
            "reach": rep["reach"],
            "biggest_drop": {"after_page": bd["after_page"], "delta": bd["pct"]} if bd else None,
        }
        reached = by_key.get("reached_end", {}).get("value")
        if rep["sessions"] and rep["npages"]:
            lines.append(f"{reached:.0f}% of readers reached the last page (of {rep['npages']}).")
        if bd:
            lines.append(f"The biggest drop comes after page {bd['after_page']}: {bd['pct']:.0f} points fewer "
                         "readers go on.")

    if out["top_sources"] and views:
        top = out["top_sources"][0]
        lines.append(f"Most views came from {top['channel']} ({_n(top['views'])}).")
    # The kind-specific sentences above already say where people leave.
    said = {"media_drop", "section_drop", "page_drop"}
    # Comments (services/comments/analytics.py): counts for an item that can have them, else None.
    from app.services.comments import analytics as comment_analytics

    out["comments"] = await comment_analytics.mcp_summary(db, raw)
    if out["comments"] and (out["comments"]["open"] or out["comments"]["resolved"]):
        c = out["comments"]
        lines.append(f"Comments: {c['open']} open and {c['resolved']} resolved thread"
                     f"{'s' if c['open'] + c['resolved'] != 1 else ''}.")
    for i, plain in zip(ov["insights"][:4], out["insights"]):
        if len(lines) >= 6:
            break
        if i.get("key") not in said:
            lines.append(f"{plain['title'].rstrip('.')}: {plain['body']}")
    return " ".join(lines[:6]), out


async def analyze_document_engagement(ctx: Context, args: dict) -> tuple[str, dict]:
    """Analytics AI for one of the user's documents (services/analytics_ai_doc.py): Claude Haiku 5.5
    reads its numbers (and the owner's own content) and says what to change. Same access as the
    analytics (view_stats), same AI limits (feature analytics_ai), same cache as the dashboard."""
    from app.services import analytics_ai_doc as aid
    from app.services import creator_analytics as ca
    from app.services import pages_ai

    raw = await load_for(ctx, args["document"], "view_stats", "analyse the analytics of")
    rng = args.get("range") or "30d"
    if rng not in ca.RANGES:
        raise ToolError("range must be one of 7d, 30d, 90d or all.")
    kind = args.get("kind") or aid.default_kind(raw)
    if kind is None:
        raise ToolError("AI analysis is available for Markdown documents and pages, PDFs, video and audio "
                        "files, and files with several versions. This one is none of those.")
    if kind not in aid.KINDS:
        raise ToolError("kind must be one of content, media, pages or versions.")
    try:
        res = await aid.analysis(ctx.db, raw, kind, range_key=rng, internal=False, ver=None, user=ctx.user,
                                 actor=actor_of(ctx), run=True, refresh=bool(args.get("refresh")), via="mcp")
    except pages_ai.AIError as exc:
        raise ToolError(exc.detail)
    state = res["state"]
    title = md_outline_title(raw)
    out = {"slug": raw["slug"], "title": title, "kind": kind, "range": rng, "state": state,
           "available_kinds": res["kinds"], "generated_at": res["generated_at"], "stale": res["stale"],
           "note": res["note"], "sample": res["sample"], "result": res["result"]}
    if state != "ready":
        return res["note"] or "There is nothing to analyse yet.", out
    r = res["result"]
    lines = [f"“{title}” ({kind}): {r['summary']}".strip()]
    if r.get("verdict"):
        v = r["verdict"]
        lines.append(f"Verdict: {v['headline']} ({v['confidence']['level']} confidence. {v['confidence']['note']})")
    for i, f in enumerate(r["findings"], 1):
        where = ""
        if f.get("section"):
            where = f" [section: {f['section']['title']}]"
        elif f.get("t") is not None:
            where = f" [at {aid.fmt_t(f['t'])}]"
        elif f.get("page"):
            where = f" [page {f['page']}]"
        lines.append(f"{i}. ({f['severity']}) {f['title']}{where}: {f['why']} Suggestion: {f['suggestion']}")
    if r.get("chapters"):
        lines.append("Suggested chapters: " + "; ".join(f"{aid.fmt_t(c['t'])} {c['title']}" for c in r["chapters"]))
    if res["stale"]:
        lines.append("(The document changed since this analysis; pass refresh to re-analyse.)")
    return "\n".join(lines), out


def md_outline_title(raw: dict) -> str:
    from app.services import md_outline

    return md_outline.display_title(raw)


_FETCHABLE = {"page", "doc", "file"}


def _absolute(url: str) -> str:
    """An app path (/w/…, /guides/…) as a full markdrop.in link; full links as they are."""
    return url if url.startswith("http") else public_url(url.lstrip("/"))


def _search_scope(scope: str | None) -> tuple[str | None, str]:
    """(workspace id or None, owner) from the tool's scope: mine | workspaces | all | workspace:<id>."""
    from app.services import search as search_service

    s = (scope or "all").strip()
    if s == "mine":
        return None, "me"
    if s in ("all", "workspaces"):
        return None, "anyone"
    try:
        return search_service.parse_scope(s), "anyone"
    except ValueError:
        raise ToolError("scope must be mine, workspaces, all or workspace:<workspace id>.")


# Pages Markdrop keeps for people (a team's backlog, to-do pages): owned by the lead / the person,
# but nobody "created" them, so an owner filter leaves them out.
NOT_SYSTEM_PAGE = {"backlog_team_id": None, "todo_team_id": None, "todo_user_id": None}


def system_page(raw: dict) -> str | None:
    """'team_backlog' / 'to_dos' for a page Markdrop keeps, else None."""
    if raw.get("backlog_team_id"):
        return "team_backlog"
    if raw.get("todo_team_id") or raw.get("todo_user_id"):
        return "to_dos"
    return None


async def resolve_member(ctx: Context, ws_ids: list[str], value: str) -> str:
    """A member of one of ``ws_ids`` (workspaces the caller is in): "me", an account id, an
    email or a name (a unique first name, a full name, or part of one name). Ambiguous → an error
    naming the candidates, so the caller can pass an id."""
    from app.services import workspace_memory as wm

    v = (value or "").strip()
    if v.casefold() in ("me", "myself", "i"):
        return ctx.user.id
    people: dict[str, dict] = {}
    for w in ws_ids:
        for m in await wm.members_of(ctx.db, w):
            people.setdefault(m["id"], m)
    members = list(people.values())
    for m in members:
        if m["id"] == v or (m.get("email") or "").casefold() == v.casefold():
            return m["id"]
    hit = wm.match_people(v, members, None) or []
    if not hit and len(v) >= 2:
        cf = v.casefold()
        hit = [m for m in members if cf in (m.get("name") or "").casefold()]
    if len(hit) == 1:
        return hit[0]["id"]
    if len(hit) > 1:
        raise ToolError("More than one person matches “" + v + "”: "
                        + ", ".join(f"{m.get('name')} (id {m['id']})" for m in hit) + ". Pass the id.")
    raise ToolError(f"No member of your workspaces matches “{v}” (list_workspace_members shows who is in one).")


def _search_row(it: dict) -> dict:
    fetchable = it["kind"] in _FETCHABLE
    sn = it.get("snippet") or {}
    return {
        "id": it["slug"] if fetchable else it["url"],
        "title": it.get("title") or it.get("slug") or "Untitled",
        "url": it.get("web_url") or _absolute(it["url"]),
        "kind": it["kind"],
        "snippet": sn.get("text") or "",
        "workspace": (it.get("workspace") or {}).get("name"),
        "folder": " / ".join((it.get("folder") or {}).get("path") or []) or None,
        "owner": (it.get("owner") or {}).get("name"),
        "updated_at": str(it.get("updated_at") or ""),
        "fetchable": fetchable,
    }


async def _search_listing(ctx: Context, q, owner_id: str | None) -> list[dict]:
    """search without words, or by one person: documents, pages and files only, through the same two
    walls as services/search.run (wall 1: doc_filter, what the caller may read; wall 2: allowed, each
    shown row re-decided now). With an owner, the pages Markdrop keeps (backlogs, to-dos) are left out
    and so are rows whose owner the caller may not see (the presence rule: no name shown)."""
    from app.services import search as search_service

    actor, actx = actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp")
    if not actor.user_id:
        return []
    w = await search_service.world_of(ctx.db, actor, actx)
    filt = await search_service.doc_filter(ctx.db, actor, actx, w.member_ws, q)
    if filt is None:
        return []
    clauses = [filt, {"hidden_in_listings": {"$ne": True}}]
    if owner_id:
        clauses += [{"owner_id": owner_id}, NOT_SYSTEM_PAGE]
    proj = {**search_service._DOC_PROJECTION, "team_ids": 1, "project_ids": 1,
            "backlog_team_id": 1, "todo_team_id": 1, "todo_user_id": 1}
    rows = await ctx.db["documents"].find({"$and": clauses}, proj).sort([("updated_at", -1), ("_id", -1)]).limit(
        search_service.MAX_SCAN).to_list(length=search_service.MAX_SCAN)
    cands = [search_service._doc_cand(r, actor.user_id) for r in rows]
    terms = search_service.terms_of(q.text)
    if terms.tokens:
        cands = await search_service.rank_text(ctx.db, cands, q.text, q, actx.now)
        cands.sort(key=lambda c: (-c.score, -(c.updated.timestamp() if c.updated else 0)))
    shown = []
    for c in cands:
        if len(shown) >= q.limit:
            break
        if await search_service.allowed(ctx.db, w, c):
            shown.append(c)
    shaped = await search_service.Shaper(ctx.db, w).shape(shown, terms, snippets=bool(terms.tokens))
    out = []
    for c in shown:
        it = shaped.get(c.key)
        if it is None:
            continue
        if owner_id and not (it.get("owner") or {}).get("name") and not (it.get("owner") or {}).get("is_you"):
            continue
        out.append(it)
    return out


async def search(ctx: Context, args: dict) -> tuple[str, dict]:
    """Global search (services/search.py): fuzzy over titles, headings, text and file contents of
    everything the user can open; ids are slugs for fetch. Without a query (when owner, updated or
    space narrows it), or with a person as owner, documents, pages and files newest first (or best
    match first) through the same access checks (_search_listing)."""
    from app.services import search as search_service

    query = (args.get("query") or "").replace("\x00", "").strip()[: search_service.MAX_Q]
    ws, owner = _search_scope(args.get("scope"))
    try:
        kinds = search_service.parse_kinds(args.get("kind")) or frozenset(_FETCHABLE)
    except ValueError as exc:
        raise ToolError(str(exc))
    limit = max(1, min(search_service.MAX_LIMIT, int(args.get("limit") or 20)))
    updated = args.get("updated") or "any"
    who = (args.get("owner") or "").strip()
    person = None                      # another member: their documents only
    if who.casefold() == "me":
        owner = "me"
    elif who and who.casefold() != "anyone":
        w = await search_service.world_of(ctx.db, actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp"))
        uid = await resolve_member(ctx, [ws] if ws else list(w.member_ws), who)
        if uid == ctx.user.id:
            owner = "me"
        else:
            person = uid
    q = search_service.Query(q=query, scope=ws, kinds=kinds, owner=owner, updated=updated, limit=limit, trash=False)
    if query and person is None:
        res = await search_service.run(ctx.db, actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp"), q)
        items = res["items"]
    else:
        if not query and owner != "me" and person is None and updated == "any" and not access_service.SPACE.get():
            raise ToolError("Give a query, or leave it out and filter instead: owner (a person's name, email or "
                            "id, or me), updated (week, month) or space.")
        if not kinds & search_service.DOC_KINDS:
            raise ToolError("Without a query, or with a person as owner, search lists documents, pages and files "
                            "only (kind page, doc or file).")
        items = await _search_listing(ctx, q, person or (ctx.user.id if owner == "me" else None))
    out = {"results": [_search_row(it) for it in items]}
    # ChatGPT's search/fetch contract: the text block is the JSON result itself.
    return json.dumps(out), out


async def ask_documents(ctx: Context, args: dict) -> tuple[str, dict]:
    """Ask, the in-app assistant (services/ask_markdrop.py): Claude Haiku 5.5 answers from the user's own readable
    meetings, documents, pages, files and Guides, citing them (a meeting's transcript moment as
    [n-sK]); thread_id continues a conversation; intent catch_up / my_actions. Counts towards the
    user's AI limits (feature search_ai)."""
    from app.services import ask_markdrop, pages_ai

    ws, owner = _search_scope(args.get("scope"))
    mine = owner == "me"            # "Ask my files": the user's own items outside any workspace
    q = args.get("question") or ""
    # The assistant's narrower scopes (services/assistant.py): a doc first, or one folder.
    page = None
    if args.get("page"):
        page = str(args["page"]).strip().rstrip("/").rsplit("/", 1)[-1].split("#", 1)[0].split("?", 1)[0] or None
    folder = str(args.get("folder") or "").strip() or None
    if folder and not ws:
        raise ToolError("folder needs scope workspace:<workspace id> (the folder's workspace).")
    try:
        done = await ask_markdrop.answer(ctx.db, actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp"), q,
                                         thread_id=args.get("thread_id"), intent=None if page else args.get("intent"),
                                         scope=ws, via="mcp", save=True, page=page, folder=None if page else folder,
                                         mine=mine and not page)
    except pages_ai.AIError as exc:
        raise ToolError(exc.detail)

    def ref(c: dict) -> dict:
        url = c.get("web_url") or c.get("url") or ""
        slug = c.get("slug") if c.get("kind") in _FETCHABLE else None
        out = {"n": c.get("n"), "title": c.get("title") or "Untitled", "url": url, "kind": c.get("kind"),
               "id": slug or url}
        if c.get("label"):
            out["label"] = c["label"]
        if c.get("moment"):
            out["moment"] = c["moment"]
        if c.get("task") or c.get("text"):
            out["task"] = c.get("task") or c.get("text")
        return out

    out = {"answer": done.get("answer") or "", "citations": [ref(c) for c in done.get("citations") or []],
           "results": [ref(c) for c in done.get("ranked") or []], "thread_id": done.get("thread_id"),
           "intent": done.get("intent")}
    if done.get("people"):
        # A question about a person: their card(s) too (services/person_cards.py).
        out["people"] = done["people"]
    text = out["answer"]
    if out["citations"]:
        text += "\n\nSources:\n" + "\n".join(
            f"[{c.get('label') or c['n']}] {c['title']}{' · ' + c['moment'] if c.get('moment') else ''} — {c['url']}"
            for c in out["citations"])
    if out["thread_id"]:
        text += f"\n\n(thread_id {out['thread_id']}: pass it to ask a follow-up)"
    return text, out


async def ask_suggestions(ctx: Context, args: dict) -> tuple[str, dict]:
    """Ask's suggested questions (services/ask_suggestions.py): a workspace's live team questions (built
    only from what every member can read, refreshed as meetings and pages change) and the user's own."""
    from app.services import ask_suggestions as sug

    ws = str(args.get("workspace") or "").strip() or None
    team = str(args.get("team") or "").strip() or None
    if team and not ws:
        raise ToolError("team needs workspace (use list_workspaces, then list_teams).")
    try:
        out = await sug.for_viewer(ctx.db, actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp"), ws, team)
    except sug.TeamNotFound:
        raise ToolError("Team not found (use list_teams for the teams you can read).")
    except LookupError:
        raise ToolError("Workspace not found (use list_workspaces for the ids of yours).")
    body = {"workspace": out["workspace"], "team_scope": out.get("team_scope"), "quiet": bool(out.get("quiet")),
            "updated_at": out["updated_at"], "refreshing": bool(out["refreshing"]),
            "team": [{"topic": t.get("topic"), "question": t["question"]} for t in out["team"]],
            "personal": [{"label": p["label"], "question": p["question"], "intent": p["intent"]} for p in out["personal"]]}
    lines = [f"- {t['topic']}: {t['question']}" if t.get("topic") else f"- {t['question']}" for t in body["team"]]
    lines += [f"- {p['question']}" for p in body["personal"]]
    head = (f"Suggested questions for {out['team_scope']['name']} ({out['workspace']['name']})" if out.get("team_scope")
            else f"Suggested questions for {out['workspace']['name']}" if out["workspace"] else "Suggested questions")
    if body["quiet"] and not body["team"]:
        head += " (nothing new there in the last 7 days)"
    elif body["refreshing"] and not body["team"]:
        head += " (the team's are being prepared; ask again in a minute)"
    text = head + ":\n" + "\n".join(lines) + "\n\nAsk one with ask_documents (scope workspace:<id> for a workspace's)."
    return text, body


async def fetch(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import doc_text

    doc = await read_doc(ctx, args["id"])
    if doc.encrypted:
        raise ToolError(ENCRYPTED_READ)
    extra: dict[str, Any] = {}
    if doc.kind == "artifact" and (doc_text.pages_for(doc.mime) or doc_text.is_html(doc.mime)) \
            and not doc.bundle_prefix:
        # A PDF / deck by page, an HTML file's visible text by part (services/doc_text.py).
        raw = await load_raw(ctx.db, doc.slug)
        pg = await file_text_paged(raw, doc, args, html_mode=doc_text.is_html(doc.mime), db=ctx.db)
        content, note = pg.get("content"), pg.get("note")
        extra = {k: pg[k] for k in (*_PAGED_KEYS, "note") if k in pg}
        if not content:
            content = None
    else:
        content, note = await text_of(doc)
    if doc.kind != "artifact" and content and (":person[" in content or "markdrop" in content):
        from app.services import pages

        # Person names and locked items' labels, as content_for shows them to this reader.
        content = await pages.content_for(actor_of(ctx), await load_raw(ctx.db, doc.slug),
                                          access_service.Ctx(ctx.db))
    content, _clipped = _clip(content)
    out = {
        "id": doc.slug,
        "title": display_title(doc) or doc.slug,
        "text": content if content is not None else (note or ""),
        "url": (await url_pair(ctx, doc))["url"],
        "metadata": {"kind": kind_of(doc.kind), "updated_at": iso(doc.updated_at), **extra},
    }
    return json.dumps(out), out


# ── Workspaces and folders (P6) ───────────────────────────────────────────────


async def list_workspaces(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import urls as urls_service
    from app.services import workspace as ws_service

    out = []
    for ws, role in await ws_service.list_for_user(ctx.db, ctx.user.id):
        rows = await ctx.db["domains"].find({"workspace_id": ws.id}).to_list(length=50)
        primary = await urls_service.live_primary_host(ctx.db, ws.id)
        out.append({
            "workspace_id": ws.id, "name": ws.name, "role": role,
            "custom_domains": [{"domain": r["host"], "verified": r.get("status") == "verified",
                                "live": urls_service.is_live(r), "default": r["host"] == primary}
                               for r in rows if r.get("kind") == "app"],
            "default_access": ws.settings.default_access,
            "allow_resharing": ws.settings.allow_resharing,
        })
    if not out:
        return "The user isn't in any workspace.", {"workspaces": []}
    lines = [f"- {w['name']} ({w['workspace_id']}, {w['role']})"
             + (f": {', '.join(d['domain'] for d in w['custom_domains'] if d['live'])}"
                if any(d["live"] for d in w["custom_domains"]) else "")
             for w in out]
    return f"{len(out)} workspace(s):\n" + "\n".join(lines), {"workspaces": out}


async def list_folders(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import workspace_items

    ws_id, _ws, role = await resolve_workspace(ctx, args["workspace"])
    tree = await workspace_items.tree(ctx.db, access_service.Actor.of(ctx.user),
                                      access_service.Ctx(ctx.db), ws_id, role)
    folders = [{"id": f["id"], "name": f["name"], "slug": f["slug"], "parent_id": f["parent_id"],
                "path": f["path"], "depth": f["depth"],
                "items": f["total_count"], "updated_at": iso(f.get("updated_at")),
                "people": ["you" if p["is_you"] else p["name"] for p in f.get("people") or [] if p.get("name") or p["is_you"]]}
               for f in tree["folders"]]
    out = {"workspace_id": ws_id, "folders": folders, "root_items": tree["unfiled_count"]}
    if not folders:
        return "No folders yet (create one with create_folder).", out
    return "Folders:\n" + "\n".join(f"- {f['path']} ({f['items']} item(s))" for f in folders), out


async def list_workspace_members(ctx: Context, args: dict) -> tuple[str, dict]:
    """The members of a workspace the user belongs to. Addresses only for its
    admins and owner (the app's member list shows them to every member; an AI
    app gets less). Pending invitations are not members and aren't listed."""
    from bson import ObjectId as _Oid

    from app.models.workspace import role_allows
    from app.services import viewers
    from app.services import workspace as ws_service

    ws_id, ws, role = await resolve_workspace(ctx, args["workspace"])
    admin = role_allows(role, "admin")
    rows = await ws_service.list_members(ctx.db, ws_id)
    oids = [_Oid(m.user_id) for m in rows if _Oid.is_valid(m.user_id)]
    users = {str(u["_id"]): u for u in await ctx.db["users"].find(
        {"_id": {"$in": oids}}, {"name": 1, "email": 1}).to_list(length=len(oids) or 1)}
    members = []
    for m in rows:
        u = users.get(m.user_id)
        if u is None:
            continue  # the account is gone
        row = {"name": viewers.display_name(type("U", (), {"name": u.get("name"), "email": u.get("email")})),
               "id": m.user_id, "role": m.role}
        if admin:
            row["email"] = u.get("email") or m.email
        members.append(row)
    rank = {"owner": 0, "admin": 1, "member": 2, "viewer": 3}
    members.sort(key=lambda r: (rank.get(r["role"], 9), r["name"].casefold()))
    out = {"workspace_id": ws_id, "members": members}
    lines = [f"- {r['name']} ({r['role']}, id {r['id']}" + (f", {r['email']}" if r.get("email") else "") + ")"
             for r in members]
    if args.get("include_invitations"):
        if not admin:
            raise ToolError("Only the workspace's admins and owner see its invitations.")
        from app.services import invitation as invite_service

        invs = [i for i in await invite_service.list_invitations(ctx.db, ws_id) if i.effective_status == "pending"]
        out["invitations"] = [{"id": i.id, "email": i.email, "role": i.role, "invited_by": i.invited_by_name,
                               "created_at": iso(i.created_at), "expires_at": iso(i.expires_at)} for i in invs]
        lines += [f"- invited: {i['email']} ({i['role']}, expires {i['expires_at']})" for i in out["invitations"]]
    return (f"{len(members)} member(s) of {ws.name}:\n" + "\n".join(lines)
            + "\nMention one in a page as :person[Name]{id=\"<id>\"}."), out


def _date_clause(field: str, after: str | None, before: str | None) -> dict | None:
    """Mongo bounds on ``field`` from ISO dates (YYYY-MM-DD, or a date-time; UTC unless it says):
    on or after ``after``, on or before ``before`` (a date covers that whole day)."""
    rng: dict = {}
    for arg, value in (("after", after), ("before", before)):
        v = (value or "").strip()
        if not v:
            continue
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                day = datetime.fromisoformat(v)
                if arg == "after":
                    rng["$gte"] = day
                else:
                    rng["$lt"] = day + timedelta(days=1)
                continue
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise ToolError(f"{field.split('_')[0]}_{arg} must be an ISO date (YYYY-MM-DD) or date-time.")
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        rng["$gte" if arg == "after" else "$lte"] = dt
    return {field: rng} if rng else None


async def _readable_team(ctx: Context, ws_id: str, ref: str) -> str:
    """A team of the workspace the caller can read, by id, slug or name; a private team they aren't in
    is the same "no such team" as one that doesn't exist."""
    from app.services import teams as teams_service

    row = await teams_service.get_team(ctx.db, ws_id, (ref or "").strip())
    view = await access_service.Ctx(ctx.db).team_view(ws_id, ctx.user.id)
    if row is None or str(row["_id"]) not in view.readable_teams:
        raise ToolError(f"No team “{ref}” you can open in that workspace (list_teams shows them).")
    return str(row["_id"])


async def _filtered_items(ctx: Context, ws_id: str, *, folder: str, q: str | None, cursor: str | None,
                          limit: int, access_level: str | None, extra: list[dict]) -> dict:
    """services/workspace_items.items with more filters (``extra``): the same readable filter
    (access.readable_filter) and the same per-row discoverable check, newest first, the same cursor.
    Only rows the caller can open (an admin's placeholders for others' private items never match a filter)."""
    from app.services import folder as folder_service
    from app.services import urls as urls_service
    from app.services import workspace_items as wi
    from app.services.library import search_filter

    actor, actx = access_service.Actor.of(ctx.user), access_service.Ctx(ctx.db)
    limit = max(1, min(wi.MAX_ITEMS_PAGE, int(limit or 50)))
    rf = await access_service.readable_filter(actor, ws_id, actx)
    clauses: list[dict | None] = [wi.NOT_HIDDEN, await wi.space_extra(actor, actx, ws_id, None)]
    if folder in ("root", "unfiled"):
        clauses.append({"folder_id": None})
    elif folder and folder != "all":
        await folder_service._get_owned(ctx.db, ws_id, folder)
        clauses.append({"folder_id": folder})
    if folder in ("all", "", None) and not q:
        hide = await wi._hidden_ids(ctx.db, ws_id)
        if hide:
            clauses.append({"folder_id": {"$nin": sorted(hide)}})
    clauses += [search_filter(q), wi.decode_cursor(cursor), wi.access_clause(access_level), *extra]
    query = {"$and": [*rf.base, rf.readable, *[c for c in clauses if c]]}
    rows = await ctx.db["documents"].find(query, wi.LIST_PROJECTION).sort(
        [("updated_at", -1), ("_id", -1)]).limit(limit + 1).to_list(length=limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    folders = wi.folder_index(await folder_service.list_folders(ctx.db, ws_id))
    names = await wi.owner_cards(ctx.db, [r.get("owner_id") for r in rows])
    hosts = urls_service.HostCache(ctx.db)
    kids = await wi.with_children(ctx.db, [r["_id"] for r in rows])
    out = [await wi.item_for(ctx.db, raw, actor, actx, names=names, folders=folders, hosts=hosts, kids=kids)
           for raw in rows if await access_service.discoverable(actor, raw, actx)]
    return {"items": out, "next_cursor": wi.encode_cursor(rows[-1].get("updated_at"), rows[-1]["_id"]) if more and rows else None}


async def list_workspace_items(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import workspace_items

    ws_id, _ws, _role = await resolve_workspace(ctx, args["workspace"])
    folder = "all"
    if args.get("folder"):
        folder = await resolve_folder(ctx, ws_id, args["folder"]) or "root"
    cursor = (args.get("cursor") or "").strip() or None
    if cursor:
        try:
            workspace_items.decode_cursor(cursor)
        except HTTPException:
            raise ToolError("That cursor isn't one this tool gave: pass the next_cursor of the previous call "
                            "exactly (with the same filters), or leave it out to start again.")
    extra: list[dict] = []
    if args.get("owner"):
        uid = await resolve_member(ctx, [ws_id], args["owner"])
        # The backlog / to-do pages Markdrop keeps for a person weren't created by them.
        extra += [{"owner_id": uid}, NOT_SYSTEM_PAGE]
    for f in ("created", "updated"):
        c = _date_clause(f"{f}_at", args.get(f"{f}_after"), args.get(f"{f}_before"))
        if c:
            extra.append(c)
    token = None
    if args.get("team"):
        # A team the caller can read: the same narrowing as space=team:<id>.
        token = access_service.SPACE.set(f"team:{await _readable_team(ctx, ws_id, args['team'])}")
    try:
        if extra:
            res = await _filtered_items(ctx, ws_id, folder=folder, q=args.get("query"), cursor=cursor,
                                        limit=int(args.get("limit") or 50), access_level=args.get("access") or None,
                                        extra=extra)
        else:
            res = await workspace_items.items(
                ctx.db, access_service.Actor.of(ctx.user), access_service.Ctx(ctx.db), ws_id,
                folder=folder, q=args.get("query"), cursor=cursor,
                limit=int(args.get("limit") or 50), access_level=args.get("access") or None)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    finally:
        if token is not None:
            access_service.SPACE.reset(token)
    shown = [i for i in res["items"] if not i["redacted"]]
    sys_rows = {r["slug"]: system_page(r) for r in await ctx.db["documents"].find(
        {"slug": {"$in": [i["slug"] for i in shown]}, **{"$or": [{k: {"$nin": [None]}} for k in NOT_SYSTEM_PAGE]}},
        {"slug": 1, **{k: 1 for k in NOT_SYSTEM_PAGE}}).to_list(length=len(shown) or 1)} if shown else {}
    items = [{
        "slug": i["slug"], "title": i["title"], "kind": i["kind"], "url": i["url"],
        "markdrop_url": i["markdrop_url"], "access": i["access"], "redacted": i["redacted"],
        "folder": (i["folder"] or {}).get("path") if i.get("folder") else None,
        # Names as every listing shows them to the workspace's members (workspace_items.owner_cards).
        "owner": "you" if i["owner"]["is_you"] else (i["owner"]["name"] or "someone else"),
        "created_at": iso(i.get("created_at")),
        "updated_at": iso(i.get("updated_at")),
        # Its teams the user can read (teams.labels); [] = company-wide or only teams they can't open.
        "teams": [t["name"] for t in i.get("teams") or [] if t.get("kind") == "team" and t.get("name")],
        "system_page": sys_rows.get(i["slug"]),
    } for i in shown]
    if args.get("previews") and items:
        # What each item's card shows (services/card_preview.py), as text: the same read
        # decision as opening it, a few items at a time.
        from app.services import card_preview

        actor, actx = actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp")
        slugs = [i["slug"] for i in items]
        found: dict[str, dict] = {}
        for k in range(0, len(slugs), card_preview.MAX_SLUGS):
            found.update(await card_preview.previews(ctx.db, actor, actx, ws_id,
                                                     slugs[k:k + card_preview.MAX_SLUGS], wait=3.0))
        for i in items:
            i["preview"] = card_preview.as_text(found.get(i["slug"]) or {})
    nxt = res["next_cursor"]
    out = {"items": items, "next_cursor": nxt}
    if not items and not nxt:
        return "Nothing here that the user can open.", out

    def line(i: dict) -> str:
        bits = [f"by {i['owner']}", f"created {(i['created_at'] or '')[:10]}", f"updated {(i['updated_at'] or '')[:10]}"]
        if i["teams"]:
            bits.append("team " + ", ".join(i["teams"]))
        if i["system_page"]:
            bits.append("system page: " + ("team backlog" if i["system_page"] == "team_backlog" else "to-dos"))
        return (f"- {i['title'] or i['slug']} ({'; '.join(b for b in bits if not b.endswith(' '))}): {i['url']}"
                + (f"\n  {i['preview']}" if i.get("preview") else ""))

    text = f"{len(items)} item(s), newest first:\n" + "\n".join(line(i) for i in items)
    if nxt:
        text += f"\nMore items: call list_workspace_items again with cursor={nxt!r} (and the same filters)."
    return text, out


async def add_to_workspace(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import library as lib_service

    raw = await load_for(ctx, args["document"], "read", "add")
    ws_id, ws, _role = await resolve_workspace(ctx, args["workspace"])
    folder_id = await resolve_folder(ctx, ws_id, args.get("folder"))
    level = args.get("access")
    try:
        # access.can(file_into_workspace): the owner, member+ of the target.
        await lib_service.add_document(ctx.db, ws_id, str(raw["_id"]), ctx.user, folder_id, level=level)
    except HTTPException as exc:
        if exc.status_code == 404 and exc.detail == "Document not found":
            raise ToolError("Only the document's owner can add it to a workspace.")
        raise ToolError(http_message(exc))
    final = await load_raw(ctx.db, raw["slug"])
    out = {**await url_pair(ctx, final), "slug": final["slug"], "workspace_id": ws_id,
           "folder": "/".join(final.get("folder_path") or []) or None,
           "access": access_of(final.get("access_level"), bool(final.get("read_password_hash")))}
    return (f"Added {final['slug']} to {ws.name}: {out['url']} (visible to "
            f"{await audience(ctx, final)})."), out


async def remove_from_workspace(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import library as lib_service

    ref = await resolve_doc(ctx, args["document"])
    from app.services import document as _doc

    raw, _moved = await _doc.find_for_read(ctx.db, ref.slug)
    actor = actor_of(ctx)
    # Scoped like get_document (a custom-domain link names that host's
    # workspace only, C10), and one answer for "missing" and "not yours to
    # act on" (C11): only a caller who may unshare it — or at least read it —
    # learns anything about it.
    actx = access_service.Ctx(ctx.db, surface="mcp", workspace_scope=ref.scope)
    if raw is None:
        raise ToolError(NOT_FOUND)
    audit_target(raw)
    if not raw.get("workspace_id"):
        rd = await access_service.can(actor, raw, "read", actx)
        raise ToolError("That document isn't in a workspace." if rd.allowed else NOT_FOUND)
    d = await access_service.can(actor, raw, "unshare", actx)
    if not d.allowed:
        if d.status == 403 and d.code == "forbidden":
            raise ToolError(d.detail or NOT_FOUND)  # a reader: existence already known
        raise deny(d, "remove from its workspace")
    try:
        res = await lib_service.remove_raw(ctx.db, raw["workspace_id"], raw, ctx.user)
    except HTTPException as exc:
        raise ToolError(NOT_FOUND if exc.status_code == 404 else http_message(exc))
    final = await load_raw(ctx.db, raw["slug"])
    out = {"slug": res["slug"], "access_after": res["access_after"], "url": public_url(res["slug"]),
           "markdrop_url": public_url(res["slug"])}
    return (f"Removed {res['slug']} from its workspace; it is now visible to "
            f"{await audience(ctx, final)}."), out


async def create_folder(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.models.workspace import role_allows
    from app.services import folder as folder_service

    ws_id, _ws, role = await resolve_workspace(ctx, args["workspace"])
    if not role_allows(role, "member"):
        raise ToolError("The user is a viewer of that workspace, so they can't create folders.")
    on_conflict = args.get("on_conflict") or "error"
    try:
        folder_id, created = await folder_service.ensure_path(
            ctx.db, ws_id, args["path"], on_conflict=on_conflict, actor=actor_of(ctx),
            ctx=access_service.Ctx(ctx.db, surface="mcp"))
        path = await folder_service.path_of(ctx.db, ws_id, folder_id)
    except HTTPException as exc:
        if exc.status_code == 409 and on_conflict == "error":
            raise ToolError(f"{http_message(exc)} Nothing was created. To use the next free address "
                            "instead (…-2), call again with on_conflict: \"suffix\".")
        raise ToolError(http_message(exc))
    out = {"workspace_id": ws_id, "folder_id": folder_id, "path": "/".join(path), "created": created,
           "existed": not created}
    if not created:
        if args.get("if_exists") == "error":
            raise ToolError(f"The folder {out['path']} already exists (folder id {folder_id}). Nothing was "
                            "created. Use it as it is, or call again without if_exists: \"error\".")
        return f"The folder {out['path']} already exists: nothing was created (existed: true).", out
    # Only the first folder made can have met a taken address (the rest are inside it).
    first = path[len(path) - len(created)] if len(path) >= len(created) else None
    note = (folder_service.suffixed_note(folder_service.base_slug(created[0]), first)
            if on_conflict == "error" and first else None)
    if note:
        out["note"] = note
    return f"Created {out['path']}." + (f" {note}" if note else ""), out


async def _move_many(ctx: Context, refs: list[str], folder: str | None) -> tuple[str, dict]:
    """POST /workspaces/{id}/items/move: all checked before any moves; one refusal refuses the batch."""
    from app.services import folder as folder_service
    from app.services import revalidate

    if len(refs) > MAX_MOVE:
        raise ToolError(f"Move at most {MAX_MOVE} items at a time.")
    rows: list[dict] = []
    for ref in refs:
        try:
            raw = await load_for(ctx, ref, "move_in_workspace", "move")
        except ToolError as exc:
            raise ToolError(f"{ref}: {exc} Nothing was moved.")
        if not raw.get("workspace_id"):
            raise ToolError(f"{ref} isn't in a workspace (add_to_workspace files it). Nothing was moved.")
        if all(r["_id"] != raw["_id"] for r in rows):
            rows.append(raw)
    ws_ids = {r["workspace_id"] for r in rows}
    if len(ws_ids) != 1:
        raise ToolError("Every item must be in the same workspace. Nothing was moved.")
    ws_id = ws_ids.pop()
    folder_id = await resolve_folder(ctx, ws_id, folder)
    try:
        for raw in rows:  # a name clash refuses the batch before anything moves
            if (raw.get("folder_id") or None) != (folder_id or None):
                await folder_service.assert_doc_fits(ctx.db, ws_id, folder_id, raw.get("slug"))
        moved = []
        async with revalidate.batch(ctx.db):
            for raw in rows:
                moved.append(await folder_service.file_document(ctx.db, raw, ws_id, folder_id))
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    where = "/".join(moved[0].get("folder_path") or []) or None if moved else None
    items = [{**await url_pair(ctx, a), "slug": a["slug"]} for a in moved]
    out = {"items": items, "folder": where, "moved": len(items),
           **({k: items[0][k] for k in ("url", "markdrop_url", "workspace_url", "domain_url", "slug")} if items else {})}
    return f"Moved {len(items)} item(s) to {where or 'the workspace root'}.", out


MAX_MOVE = 100


async def move_to_folder(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import folder as folder_service

    if args.get("documents"):
        if args.get("document"):
            raise ToolError("Give document or documents, not both.")
        return await _move_many(ctx, [d for d in args["documents"] if isinstance(d, str) and d.strip()], args.get("folder"))
    if not args.get("document"):
        raise ToolError("Give document (or documents, a list).")
    raw = await load_for(ctx, args["document"], "move_in_workspace", "move")
    ws_id = raw["workspace_id"]
    folder_id = await resolve_folder(ctx, ws_id, args.get("folder"))
    try:
        after = await folder_service.file_document(ctx.db, raw, ws_id, folder_id)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = {**await url_pair(ctx, after), "slug": after["slug"],
           "folder": "/".join(after.get("folder_path") or []) or None}
    return f"Moved {after['slug']} to {out['folder'] or 'the workspace root'}: {out['url']}", out


async def list_shares(ctx: Context, args: dict) -> tuple[str, dict]:
    limit = int(args.get("limit") or 20)
    live_only = bool(args.get("live_only"))
    pipeline = _fold_shares({"user_id": ctx.user.id})
    if not live_only:
        pipeline.append({"$limit": limit})
    shares: list[dict] = []
    async for row in ctx.db["share_events"].aggregate(pipeline):
        snap = share_room.room_snapshot(row["_id"])
        live = bool(snap and snap["host_online"])
        if live_only and not live:
            continue
        shares.append({
            "id": row["_id"],
            "url": share_url(row["_id"]),
            **share_fields(row),
            "live": live,
            "recipients_now": snap["guests"] if snap else 0,
        })
        if len(shares) >= limit:
            break
    done = await downloads_by_room(ctx.db, [s["id"] for s in shares])
    for s in shares:
        s["downloads_completed"] = done.get(s["id"], 0)
    out = {"shares": shares, "count": len(shares)}
    if not shares:
        if live_only:
            return "None of the user's shares is live right now.", out
        return ("No shares found. Shares started while signed in to Markdrop, or from the "
                "markdrop CLI with an API token, appear here."), out
    lines = []
    for s in shares:
        state = f"live, {s['recipients_now']} recipient(s) connected" if s["live"] else "ended"
        lines.append(f"- {share_label(s)}: {s['url']} ({state}; "
                     f"{s['downloads_completed']} download(s) completed)")
    return f"{len(shares)} share(s), newest first:\n" + "\n".join(lines), out


SHARE_REASONS = {
    "ok": "The sender is online: anyone with the link can open it and download now.",
    "held": (
        "The sender's connection dropped a moment ago. Recipients who open the link now "
        f"wait up to {share_room.KEY_HOLD_SECONDS // 60} minutes for the sender to come back."
    ),
    "no_sender": (
        "No one is sharing at this link right now: the sender stopped the share or went "
        "offline. Ask them to share again."
    ),
    "busy": (
        "The sender is online but already sending to someone, and this sender handles one "
        "recipient at a time. Try again when that download finishes."
    ),
    "full": (
        f"The sender is online but already sending to {share_room.MAX_GUESTS} people, the "
        "most at once. Try again shortly."
    ),
}


def join_state(snap: dict | None) -> tuple[bool, str]:
    """(can_join, reason): what the signalling server would do with a new
    recipient right now (routers/share.py, guest branch, in the same order)."""
    if snap is None or (not snap["host_online"] and not snap["held"]):
        return False, "no_sender"
    if snap["guests"] and not snap["multi"]:
        return False, "busy"
    if snap["guests"] >= share_room.MAX_GUESTS:
        return False, "full"
    if not snap["host_online"]:
        return True, "held"
    return True, "ok"


async def get_share_status(ctx: Context, args: dict) -> tuple[str, dict]:
    room_id = resolve_share(args["link"])
    snap = share_room.room_snapshot(room_id)  # read-only: never creates a room
    can_join, reason = join_state(snap)
    out: dict[str, Any] = {
        "id": room_id,
        "url": share_url(room_id),
        "sender_online": bool(snap and snap["host_online"]),
        "can_join": can_join,
        "reason": reason,
        "yours": False,
    }
    text = SHARE_REASONS[reason]
    # Only the user's own shares say what is being shared and to how many.
    # Anyone else learns no more than opening the link would tell them.
    rows = await ctx.db["share_events"].aggregate(
        _fold_shares({"user_id": ctx.user.id, "room_id": room_id})
    ).to_list(length=1)
    if rows:
        fields = share_fields(rows[0])
        done = (await downloads_by_room(ctx.db, [room_id])).get(room_id, 0)
        out.update(fields, yours=True, recipients_now=snap["guests"] if snap else 0,
                   downloads_completed=done)
        text += (f"\nThis is the user's share of {share_label(fields)}: "
                 f"{out['recipients_now']} recipient(s) connected now, {done} download(s) completed.")
    return text, out


# ── Files: upload, replace, versions ──────────────────────────────────────────
#
# Bytes never travel through a tool argument. create_upload hands back
# presigned part URLs and the exact shell commands that PUT the file's parts
# straight to storage; complete_upload then verifies the sha256 and publishes.
# (The local server, `markdrop mcp`, does all of this itself from a path.)


def jsonable(value: Any) -> Any:
    """Datetimes → ISO strings, recursively, for structuredContent."""
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


def _duration(seconds: float | None) -> str | None:
    if not seconds:
        return None
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def describe_file(info: dict) -> str:
    """One line about a file: type, size, version, and media facts if known."""
    label = art_service.label_for(info.get("content_type") or "")
    bits = [f"{label}, {human_bytes(info.get('size_bytes'))}", f"version {info.get('version')}"]
    m = info.get("media") or {}
    if _duration(m.get("duration_s")):
        bits.append(_duration(m.get("duration_s")))
    if m.get("width") and m.get("height"):
        bits.append(f"{m['width']}x{m['height']}")
    codecs = "/".join(c for c in (m.get("video_codec"), m.get("audio_codec")) if c)
    if codecs:
        bits.append(codecs)
    if info.get("sha256"):
        bits.append(f"sha256 {info['sha256'][:12]}…")
    return "; ".join(bits) + "."


def _file_out(info: dict) -> dict:
    out = jsonable(info)
    out["markdrop_url"] = public_url(info["slug"])
    out["url"] = info.get("workspace_url") or out["markdrop_url"]
    return out


def _http_tool_error(exc: HTTPException) -> ToolError:
    """The website's read gates, in the words the other tools use."""
    gate = (exc.headers or {}).get("X-Markdrop-Gate")
    if exc.status_code == 401 and gate == "password":
        return ToolError(PASSWORD_GATED)
    if exc.status_code in (401, 404):
        return ToolError(NOT_FOUND)
    return ToolError(http_message(exc))


def _require_files() -> None:
    if not r2.is_configured() or not settings.artifact_origin_is_isolated:
        raise ToolError("File uploads aren't available on this server right now (file storage isn't configured).")


def upload_instructions(file_name: str, upload_id: str, part_size: int, parts: list[dict]) -> str:
    """The exact commands that send a file's parts: to each part's short link
    (``short_url``, services/upload_links.py) when it has one, else to its
    presigned URL.

    `split` makes files of exactly part_size bytes (R2 wants every part but the
    last the same size), and `curl --upload-file` sends each with a
    Content-Length: R2 refuses chunked uploads, so never pipe from stdin."""
    import shlex

    ttl = settings.file_upload_url_ttl // 60
    prefix = f"/tmp/md-{upload_id}.part."
    lines = [f"FILE={shlex.quote(file_name)}   # use the file's full path"]
    short = all(p.get("short_url") for p in parts)
    split = not (short and len(parts) == 1)  # one short-linked part is the whole file: no split
    if split:
        lines.append(f'split -b {part_size} -d -a 4 "$FILE" {prefix}')
    else:
        lines.append(f"curl -sS --fail-with-body -T \"$FILE\" '{parts[0]['short_url']}'; echo")
    for p in parts if split else []:
        n = int(p["part_number"])
        if short:
            lines.append(f"curl -sS --fail-with-body -T {prefix}{n - 1:04d} '{p['short_url']}'; echo")
        else:
            lines.append(
                f"printf '{n} '; curl -sS --fail -X PUT --upload-file {prefix}{n - 1:04d} "
                f"'{p['url']}' -D - -o /dev/null | grep -i '^etag'"
            )
    if split:
        lines.append(f"rm -f {prefix}*")
    if short:
        head = (
            f"Upload {file_name} in {len(parts)} part(s) of {part_size:,} bytes with the shell commands "
            "below. Each curl prints {\"ok\":true,…} with the part's number and ETag. Then call "
            f'complete_upload with upload_id "{upload_id}" (parts can be left out). Each link works '
            f"once, for {ttl} minutes; calling create_upload again with the same arguments returns "
            "fresh links for the same upload. Use curl -T as shown: storage needs each part's "
            "Content-Length, so never stream a part from stdin. Several files? create_uploads does "
            "them all with one shell block."
        )
    else:
        head = (
            f"Upload {file_name} in {len(parts)} part(s) of {part_size:,} bytes with the shell commands "
            "below. Each curl prints the part number and its ETag. Then call complete_upload with "
            f'upload_id "{upload_id}" and parts [{{"part_number": N, "etag": "..."}}] (or omit parts '
            f"to use the parts storage received). The URLs expire in {ttl} minutes; calling "
            "create_upload again with the same arguments returns fresh ones for the same upload. Use "
            "curl --upload-file as shown: storage needs each part's Content-Length, so never stream a "
            "part from stdin."
        )
    return head + "\n\n" + "\n".join(lines)


async def _open_upload(ctx: Context, args: dict, ws_cache: dict | None = None) -> tuple[str, dict]:
    """Open one upload session from create_upload's arguments: (file name, session)."""
    from app.schemas.files import UploadCreateRequest

    target = None
    target_scope = None
    if args.get("target_slug"):
        ref = await resolve_doc(ctx, args["target_slug"])
        # A custom-domain link names a document of that host's workspace only
        # (§4.1 #34, C10), exactly as get_document resolves it.
        target, target_scope = ref.slug, ref.scope
    access = password = None
    if target is None and (args.get("access") or args.get("password")):
        access, password = access_choice(args)
    ws_id = None
    if target is not None and args.get("slug"):
        raise ToolError("slug applies to new uploads only (a replaced file keeps its link).")
    if args.get("workspace"):
        if target is not None:
            raise ToolError("workspace and folder apply to new uploads only.")
        key = (args["workspace"], args.get("folder"))
        if ws_cache is not None and key in ws_cache:
            ws_id = ws_cache[key]
        else:
            ws_id, _folder_id = await precheck_workspace(ctx, args)
            if ws_cache is not None:
                ws_cache[key] = ws_id
    size = args.get("size_bytes", args.get("size"))
    try:
        data = UploadCreateRequest(
            file_name=(args.get("file_name") or "").strip().replace("\\", "/").rsplit("/", 1)[-1][:255],
            size_bytes=size,
            content_type=args.get("content_type") or "",
            sha256=args.get("sha256") or "",
            target_slug=target,
            title=(args.get("title") or "").strip() or None,
            access=access,
            password=password,
            workspace=ws_id,
            folder=args.get("folder") or None,
            slug=(args.get("slug") or None) if target is None else None,
        )
    except ValidationError:
        raise ToolError("Those upload details aren't valid. Check file_name, size_bytes, sha256 "
                        "(64 hex characters) and slug.")
    try:
        session = await file_uploads.create(ctx.db, ctx.user, data, scope=target_scope)
    except HTTPException as exc:
        raise _http_tool_error(exc)
    return data.file_name, session


async def create_upload(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.services import upload_links

    _require_files()
    name, session = await _open_upload(ctx, args)
    session.pop("resumed", None)
    out = jsonable(await upload_links.add_short_urls(ctx.db, session))
    out["instructions"] = upload_instructions(name, out["upload_id"], out["part_size"], out["parts"])
    return out["instructions"], out


async def create_uploads(ctx: Context, args: dict) -> tuple[str, dict]:
    """Open an upload for each file (up to 50); per-file results and one shell block."""
    from app.services import upload_batch

    _require_files()
    files = args.get("files") or []
    if not files:
        raise ToolError("Pass files: a list of {file_name, size_bytes, sha256, …}, at most 50.")
    if len(files) > upload_batch.MAX_FILES:
        raise ToolError(f"At most {upload_batch.MAX_FILES} files per call; split the list.")
    common = {k: args[k] for k in ("workspace", "folder", "access", "password") if args.get(k)}
    dups = upload_batch.duplicate_slugs([f.get("slug") for f in files])
    ws_cache: dict = {}
    results, entries = [], []
    for i, f in enumerate(files):
        one = {**common, **{k: v for k, v in f.items() if v not in (None, "")}}
        if f.get("access") and not f.get("password") and f.get("access") != "password":
            one.pop("password", None)
        row = {"index": i, "file_name": f.get("file_name") or ""}
        if f.get("path"):
            row["path"] = f["path"]
        try:
            if i in dups:
                raise ToolError(dups[i])
            name, session = await _open_upload(ctx, one, ws_cache)
            row.update(ok=True, file_name=name, **jsonable(await upload_batch.with_links(ctx.db, session)))
            entries.append({"path": f.get("path") or name, **row})
        except ToolError as exc:
            row.update(ok=False, error=str(exc))
        results.append(row)
    ok = [r for r in results if r["ok"]]
    out = {"uploads": results, "count": len(ok), "failed": len(results) - len(ok)}
    lines = [f"{len(ok)} of {len(results)} upload(s) opened."]
    for r in results:
        if not r["ok"]:
            lines.append(f"- {r['file_name'] or '#' + str(r['index'] + 1)}: {r['error']}")
    if ok:
        ids = ", ".join(f'"{r["upload_id"]}"' for r in ok)
        finish = f"complete_uploads with upload_ids [{ids}]"
        out["script"] = upload_batch.script(entries, finish=finish)
        out["upload_ids"] = [r["upload_id"] for r in ok]
        ttl = settings.file_upload_url_ttl // 60
        lines.append(f"Run this shell block (each link works once, for {ttl} minutes; calling create_uploads "
                     f"again with the same files returns fresh links), then call {finish}:")
        lines.append("")
        lines.append(out["script"])
    return "\n".join(lines), out


async def complete_uploads(ctx: Context, args: dict) -> tuple[str, dict]:
    """Finish many file uploads at once; per-file results."""
    from app.services import upload_batch

    _require_files()
    ids = upload_batch.dedupe([str(i) for i in (args.get("upload_ids") or [])])
    if not ids:
        raise ToolError("Pass upload_ids: the ids create_uploads returned.")
    if len(ids) > upload_batch.MAX_FILES:
        raise ToolError(f"At most {upload_batch.MAX_FILES} uploads per call; split the list.")
    rows = await upload_batch.complete_files(ctx.db, ctx.user.id, ids)
    results, lines = [], []
    for uid, status, body in rows:
        if status == 200:
            r = {"upload_id": uid, "state": "done", **jsonable(body)}
            r["markdrop_url"] = public_url(body["slug"])
            if body.get("workspace_error"):
                r["note"] = body["workspace_error"]
            lines.append(f"- done: {r['url']} (version {r['version']}, {human_bytes(r['size_bytes'])})")
        elif status == 202:
            r = {"upload_id": uid, "state": "verifying"}
            lines.append(f"- {uid}: still verifying (call complete_uploads again, or get_upload_status)")
        else:
            r = {"upload_id": uid, "state": body.get("state") or "error",
                 "error": body.get("detail") or "The upload couldn't be completed."}
            lines.append(f"- {uid}: {r['state']}: {r['error']}")
        results.append(r)
    counts = {s: sum(1 for r in results if r["state"] == s) for s in ("done", "verifying")}
    out = {"results": results, "done": counts["done"], "verifying": counts["verifying"],
           "failed": len(results) - counts["done"] - counts["verifying"]}
    head = f"{out['done']} of {len(results)} upload(s) done"
    if out["verifying"]:
        head += f", {out['verifying']} still verifying (large files take a while: call complete_uploads again)"
    if out["failed"]:
        head += f", {out['failed']} not done"
    return head + ".\n" + "\n".join(lines), out


async def complete_upload(ctx: Context, args: dict) -> tuple[str, dict]:
    from app.schemas.files import UploadCompleteRequest

    _require_files()
    try:
        parsed = UploadCompleteRequest(parts=args.get("parts") or None)
    except ValidationError:
        raise ToolError('parts must be a list of {"part_number": N, "etag": "..."}.')
    parts = [p.model_dump() for p in parsed.parts] if parsed.parts else None
    try:
        status, body = await file_uploads.complete(ctx.db, ctx.user.id, args["upload_id"], parts)
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    if status == 200:
        out = {"state": "done", **jsonable(body)}
        out["markdrop_url"] = public_url(body["slug"])
        if body.get("workspace_error"):
            out["note"] = body["workspace_error"]
        return (f"Uploaded: {out['url']} (version {out['version']}, {human_bytes(out['size_bytes'])}, "
                "sha256 verified)."), out
    if status == 202:
        out = {"state": "verifying", "upload_id": args["upload_id"]}
        return ("The parts are in and the file is still being verified (sha256 of a large file "
                "takes a while). Call get_upload_status with this upload_id until state is \"done\" "
                "(it then includes the result) or \"failed\"."), out
    raise ToolError(body.get("detail") or "The upload couldn't be completed.")


async def get_upload_status(ctx: Context, args: dict) -> tuple[str, dict]:
    try:
        st = await file_uploads.status(ctx.db, ctx.user.id, args["upload_id"])
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = jsonable(st)
    if out.get("result"):
        out["result"]["markdrop_url"] = public_url(out["result"]["slug"])
    state = out["state"]
    if state == "done":
        text = f"Done: {out['result']['url']} (version {out['result']['version']})."
    elif state == "failed":
        text = f"Failed: {out.get('error')}"
    elif state == "verifying":
        text = (f"Verifying: {human_bytes(out.get('verified_bytes') or 0)} of "
                f"{human_bytes(out['size_bytes'])} checked. Ask again in a few seconds.")
    elif state == "uploading":
        text = (f"Waiting for parts: {len(out['parts_uploaded'])} of {out['part_count']} received"
                + (f". Last error: {out['error']}" if out.get("error") else "."))
    else:
        text = f"This upload has {state}; start a new one with create_upload."
    return text, out


async def get_file_info(ctx: Context, args: dict) -> tuple[str, dict]:
    ref = await resolve_doc(ctx, args["document"])
    try:
        raw = await file_uploads.readable_artifact(ctx.db, ctx.user, ref.slug, scope=ref.scope)
    except HTTPException as exc:
        raise _http_tool_error(exc)
    info = _file_out(await file_uploads.file_info_for(ctx.db, raw))
    info["access_why"] = await access_why(ctx, raw)
    why = f" Why you can open it: {info['access_why']['text']}." if info.get("access_why") else ""
    return f"{raw.get('title') or raw['slug']} ({info['url']}): {describe_file(info)}{why}", info


async def _owned_file(ctx: Context, document: str, action: str) -> dict:
    """A file this user may see versions of / restore (owner, editors,
    members on non-private files — Q6)."""
    perm = "restore_version" if action.startswith("restore") else "list_versions"
    raw = await load_for(ctx, document, perm, action)
    if raw.get("kind") != "artifact":
        raise ToolError(f"{raw['slug']} is a markdown document, not a file; it has no file versions.")
    return raw


async def list_file_versions(ctx: Context, args: dict) -> tuple[str, dict]:
    raw = await _owned_file(ctx, args["document"], "see the versions of")
    out = jsonable(await file_uploads.versions(ctx.db, raw))
    lines = [
        f"- v{v['version']}{' (current)' if v['current'] else ''}: {human_bytes(v['size_bytes'])}, "
        f"{v['created_at'] or 'date unknown'}" + (f", sha256 {v['sha256'][:12]}…" if v["sha256"] else "")
        for v in out["versions"]
    ]
    return f"{len(lines)} version(s) of {(await url_pair(ctx, raw))['url']}, newest first:\n" + "\n".join(lines), out


async def restore_file_version(ctx: Context, args: dict) -> tuple[str, dict]:
    _require_files()
    raw = await _owned_file(ctx, args["document"], "restore versions of")
    try:
        info = await file_uploads.restore(ctx.db, ctx.user, raw, int(args["version"]))
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    out = _file_out(info)
    return (f"Version {args['version']} of {out['url']} is current again, as version {out['version']}. "
            "The link is unchanged."), out


async def set_captions(ctx: Context, args: dict) -> tuple[str, dict]:
    """Add, replace or remove a video's captions (services/captions.py)."""
    from app.services import captions

    raw = await load_for(ctx, args["document"], "edit_content", "add captions to")
    actor, actx = actor_of(ctx), access_service.Ctx(ctx.db, surface="mcp")
    try:
        if args.get("remove"):
            after = await captions.remove_captions(ctx.db, raw["slug"], actor, actx)
        else:
            if not (args.get("content") or "").strip():
                raise ToolError("Pass content (the .vtt or .srt file's text), or remove: true.")
            after = await captions.set_captions(ctx.db, raw["slug"], actor, actx,
                                                file_name=args.get("file_name"), content=args["content"])
    except HTTPException as exc:
        raise ToolError(http_message(exc))
    url = (await url_pair(ctx, after))["url"]
    out = {"url": url, "slug": after["slug"], "captions": after.get("captions_name")}
    if args.get("remove"):
        return f"Removed the captions from {url}.", out
    return (f"Captions {out['captions']} added to {url}: the player shows them, and search and Ask now read "
            "the video by minute (a moment or two to index)."), out


# ── Schemas ───────────────────────────────────────────────────────────────────

_NULLABLE_STR = {"type": ["string", "null"]}
_DOC_REF = {
    "type": "string",
    "minLength": 1,
    "maxLength": 2048,
    "description": ("The document's slug (e.g. 'q3-report') or its link: https://markdrop.in/q3-report, "
                    "or its address on a workspace's custom domain (https://docs.acme.com/guides/q3-report)."),
}
TAKE_OVER_ARG = {
    "type": "boolean", "default": False,
    "description": ("Someone has the page open in the editor and the write was refused (error 'locked'): "
                    "take it from them and write anyway. Only for the page's owner or a workspace admin; "
                    "their editor is told and keeps its unsaved changes in the page's version history. "
                    "Ask the user before using it."),
}
_ACCESS_OUT = {"type": "string", "enum": ["link", "private", "password", "workspace"]}
_URL_PROPS = {
    "url": {"type": "string", "description": "Canonical link: the workspace's own domain when the "
                                             "document is filed in one with a live domain, else markdrop.in."},
    "markdrop_url": {"type": "string", "description": "The same document on markdrop.in (always works)."},
    "workspace_url": _NULLABLE_STR if False else {"type": ["string", "null"]},
    "domain_url": {"type": ["string", "null"],
                   "description": "The workspace's own domain address when it has a live one, else null."},
}
_WORKSPACE_ARG = {"type": "string", "minLength": 1, "maxLength": 300,
                  "description": ("A workspace the user belongs to: its id, its name, or one of its "
                                  "custom domains (see list_workspaces). The user must be a member.")}
_ON_CONFLICT_ARG = {"type": "string", "enum": ["error", "suffix"], "default": "error",
                    "description": ("When the folder's address is already taken where it goes: \"error\" "
                                    "(default) refuses and says what holds it; \"suffix\" takes the next "
                                    "free address (name-2, name-3…).")}
_FOLDER_ARG = {"type": "string", "minLength": 1, "maxLength": 400,
               "description": ("An existing folder of that workspace, as a path like 'guides/setup' "
                               "(see list_folders). It must exist; create it with create_folder.")}
_PUBLISH_OPTIONS = {
    "title": {"type": "string", "maxLength": 200, "description": "Optional title shown on the page."},
    "slug": {
        "type": "string", "pattern": "^[a-zA-Z0-9_-]{3,50}$",
        "description": ("Optional custom address: markdrop.in/<slug> (and the last part of its address on "
                        "a workspace's domain). 3-50 letters, digits, - or _. Random if omitted. If it is "
                        "taken you get an error naming it (never a silent rename). Change it later with "
                        "set_slug."),
    },
    "access": {
        "type": "string", "enum": ACCESS_WITH_WORKSPACE,
        "description": ("'link': anyone with the link (the default outside a workspace). 'private': "
                        "only the user. 'password': anyone with the link and the password. "
                        "'workspace': members of its workspace (needs workspace). With workspace and no "
                        "access, the folder's \"new items start as\" setting applies (else the "
                        "workspace's default access)."),
    },
    "workspace": {**_WORKSPACE_ARG, "description": (
        "Optional: file it in this workspace (id, name or custom domain) — use it when the user "
        "mentions a workspace, team space or custom domain. Its link is then on that domain.")},
    "folder": {**_FOLDER_ARG, "description": "Optional: an existing folder of that workspace (path like 'guides/setup')."},
    "password": {"type": "string", "minLength": 1, "maxLength": 100,
                 "description": "Required when access is 'password'."},
    "expires": {"type": "string", "enum": EXPIRY_CHOICES, "default": "never",
                "description": "When the link stops working."},
}


SLUG_ARG = {
    "type": "string", "pattern": "^[a-zA-Z0-9_-]{3,50}$",
    "description": ("The link: markdrop.in/<slug>, and the last part of its address on its workspace's "
                    "domain. 3-50 letters, digits, - or _. If it is taken you get an error (never a "
                    "silent rename)."),
}


def slug_error(slug: str | None, exc: HTTPException) -> str:
    """A refused custom link, naming it. Anything else: the API's own words."""
    detail = http_message(exc)
    if not slug:
        return detail
    if exc.status_code == 422 and "3-50" in detail:
        return f"'{slug}' can't be a link: use 3-50 letters, digits, - or _. Nothing was changed."
    if exc.status_code == 409 and "reserved" in detail.lower():
        return f"The link '{slug}' is reserved for Markdrop's own pages. Choose another; nothing was changed."
    if exc.status_code == 409 and "already taken" in detail:
        return (f"The link '{slug}' is already taken (another document has it or had it, or it was "
                "deleted less than 30 days ago). Choose another; nothing was changed.")
    return detail


def _out(properties: dict, required: list[str] | None = None) -> dict:
    req = required if required is not None else list(properties)
    if "workspace_url" in properties and "domain_url" not in properties:
        # with_domain_url adds it to every result that has workspace_url.
        properties = {**properties, "domain_url": _DOMAIN_URL}
    return {"type": "object", "properties": properties, "required": req}


_PAGE_PARAMS = {
    "page_from": {"type": "integer", "minimum": 1,
                  "description": "PDF, deck, Word or Excel files: the first page (slide, part) to return, 1-based. Default 1."},
    "page_to": {"type": "integer", "minimum": 1,
                "description": "The last page to return (inclusive). Default: as many as fit (about 40,000 characters)."},
    "part": {"type": "integer", "minimum": 1,
             "description": "HTML files: which part of the visible text to return, 1-based. Default 1."},
}
_NULLABLE_INT = {"type": ["integer", "null"]}
_PAGED_OUT = {
    "unit": {"type": "string", "enum": ["page", "slide", "part"]},
    "total_pages": {"type": "integer"}, "page_from": _NULLABLE_INT, "page_to": _NULLABLE_INT,
    "next_page_from": {**_NULLABLE_INT, "description": "Pass as page_from for the rest; null when done."},
    "scanned": {"type": "boolean"},
    "part": _NULLABLE_INT, "total_parts": {"type": "integer"},
    "next_part": {**_NULLABLE_INT, "description": "Pass as part for the next part; null when done."},
}


_DOMAIN_URL = {"type": ["string", "null"],
               "description": "The workspace's own domain address when it has a live one, else null."}


_NULLABLE_INT = {"type": ["integer", "null"]}
_MEDIA = {
    "type": ["object", "null"],
    "description": "ffprobe's reading of a video or audio file; null until known.",
    "properties": {
        "duration_s": {"type": ["number", "null"]}, "width": _NULLABLE_INT, "height": _NULLABLE_INT,
        "video_codec": _NULLABLE_STR, "audio_codec": _NULLABLE_STR,
    },
}
_FILE_INFO = _out(
    {
        "slug": {"type": "string"}, "url": {"type": "string"}, "title": _NULLABLE_STR,
        "markdrop_url": {"type": ["string", "null"]}, "workspace_url": {"type": ["string", "null"]},
        "content_type": {"type": "string"}, "size_bytes": {"type": "integer"},
        "sha256": _NULLABLE_STR, "version": {"type": "integer"},
        "updated_at": {"type": "string"}, "created_at": {"type": "string"},
        "media": _MEDIA, "poster_url": _NULLABLE_STR, "download_url": _NULLABLE_STR,
        "access": _ACCESS_OUT, "access_why": _WHY_OUT,
    },
    ["slug", "url", "content_type", "size_bytes", "sha256", "version", "updated_at", "created_at",
     "media", "poster_url"],
)
_UPLOAD_ID = {"type": "string", "minLength": 1, "maxLength": 64, "pattern": "^up_[A-Za-z0-9_-]+$",
              "description": "The upload_id from create_upload."}
_RESULT_PROPS = {
    "url": {"type": "string"}, "markdrop_url": {"type": ["string", "null"]},
    "workspace_url": {"type": ["string", "null"]}, "workspace_error": {"type": ["string", "null"]},
    "slug": {"type": "string"}, "version": {"type": "integer"},
    "size_bytes": {"type": "integer"}, "content_type": {"type": "string"}, "sha256": {"type": "string"},
}


def _ann(read_only: bool, destructive: bool, idempotent: bool) -> dict:
    return {"readOnlyHint": read_only, "destructiveHint": destructive,
            "idempotentHint": idempotent, "openWorldHint": False}


_DELETED_ITEMS = {"type": "array", "items": {"type": "object", "properties": {
    "slug": {"type": "string"}, "title": _NULLABLE_STR,
    "kind": {"type": "string", "enum": ["file", "page", "document"]},
}, "required": ["slug", "title", "kind"]}}

TOOLS: list[Tool] = [
    Tool(
        name="publish_document",
        title="Publish a document",
        description=(
            "Publish markdown as a Markdrop document and get back a link that opens it "
            "rendered in any browser (headings, tables, code, Mermaid diagrams and math). "
            "Use it for notes, reports, docs and write-ups. Always give the user the returned url "
            "(its workspace's own domain when filed in one with a live domain; markdrop_url is the "
            "same document on markdrop.in, so give both when there are two). "
            "Documents are readable by anyone with the link unless access is 'private' or 'password'. "
            "slug sets its link (change it later with set_slug). editor 'blocks' makes it a page that opens "
            "in the block editor (like create_page); 'classic' (the default) opens in the Markdown editor."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "markdown": {"type": "string", "minLength": 1, "maxLength": settings.max_content_chars,
                             "description": "The document, in GitHub-flavoured markdown."},
                **_PUBLISH_OPTIONS,
                "editor": {"type": "string", "enum": ["classic", "blocks"], "default": "classic",
                           "description": ("Optional: 'blocks' makes it a page (it opens in the block editor; "
                                           "see create_page for page Markdown); 'classic' (the default) "
                                           "opens in the Markdown editor.")},
            },
            "required": ["markdown"],
        },
        output_schema=_out({
            **_URL_PROPS, "slug": {"type": "string"}, "title": _NULLABLE_STR,
            "access": _ACCESS_OUT, "expires_at": _NULLABLE_STR,
            "editor": {"type": "string", "enum": ["classic", "blocks"]},
        }, ["url", "markdrop_url", "slug", "title", "access", "expires_at"]),
        annotations=_ann(False, False, False),
        handler=publish_document,
    ),
    Tool(
        name="publish_page",
        title="Publish a page or file",
        description=(
            "Publish a complete HTML page, or a text file (.txt, .csv, .json, .svg), as a Markdrop "
            "link that opens it rendered in the browser: HTML runs as a page, CSV shows as a table. "
            "Use publish_document for markdown instead. Always give the user the returned url "
            "(and markdrop_url, the markdrop.in address, when the url is a workspace domain)."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "minLength": 3, "maxLength": 200,
                             "description": "File name with its extension, e.g. 'report.html' or 'data.csv'."},
                "content": {"type": "string", "minLength": 1,
                            "description": "The complete file contents, as text."},
                **_PUBLISH_OPTIONS,
            },
            "required": ["filename", "content"],
        },
        output_schema=_out({
            **_URL_PROPS, "slug": {"type": "string"}, "title": _NULLABLE_STR,
            "kind": {"type": "string", "enum": ["artifact"]},
            "access": _ACCESS_OUT, "expires_at": _NULLABLE_STR,
        }, ["url", "markdrop_url", "slug", "title", "kind", "access", "expires_at"]),
        annotations=_ann(False, False, False),
        handler=publish_page,
    ),
    Tool(
        name="update_document",
        title="Update a document",
        description=(
            "Replace the full content of a document or text file the user owns or can edit (a "
            "document shared with them as an editor, or a non-private document of a workspace they "
            "are a member of), keeping its link. Encrypted documents and non-text files can't be updated. "
            "Pass base_rev (the rev get_document returned) so a change someone made after you read it "
            "is never overwritten: if the document moved on, nothing is written and you're told to read "
            "it again. For pages, prefer update_page / replace_section / append_blocks."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "document": _DOC_REF,
                "content": {"type": "string", "minLength": 1,
                            "description": "The new full content (markdown for documents, the file text for files)."},
                "title": {"type": "string", "maxLength": 200, "description": "Optional new title."},
                "base_rev": {"type": "integer", "minimum": 1,
                             "description": "The rev get_document returned. Recommended: the update is refused "
                                            "if the document changed since (no silent overwrite)."},
                "take_over": TAKE_OVER_ARG,
            },
            "required": ["document", "content"],
        },
        output_schema=_out({
            **_URL_PROPS, "slug": {"type": "string"},
            "rev": {"type": "integer"}, "updated_at": {"type": "string"},
        }, ["url", "markdrop_url", "slug", "rev", "updated_at"]),
        annotations=_ann(False, True, True),
        handler=update_document,
    ),
    Tool(
        name="get_document",
        title="Read a document",
        description=(
            "Read a Markdrop document or text file by slug or link — a markdrop.in link or a link on "
            "a workspace's own custom domain: its content, title, access, view count and workspace. "
            "Works for documents the user can open (their own, shared with them, their workspaces', "
            "and anyone-with-the-link ones). Password-protected and encrypted documents can't be read. "
            "For a PDF, PowerPoint deck, Word or Excel file: its text by page ('--- Page N ---', "
            "'--- Slide N ---'), about 40,000 characters per call, with total_pages and next_page_from "
            "(call again with page_from=next_page_from until it's null); a scanned PDF with no text says "
            "so. For an HTML file: its source, or — when it's larger than 200,000 characters, or with "
            "format=text or part — its visible text in parts (part, total_parts, next_part)."
        ),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "document": _DOC_REF, **_PAGE_PARAMS,
            "format": {"type": "string", "enum": ["source", "text"],
                       "description": "HTML files: source (the default, when it fits) or text (visible text in parts)."},
        }, "required": ["document"]},
        output_schema=_out(
            {
                **_URL_PROPS, "slug": {"type": "string"}, "title": _NULLABLE_STR,
                "workspace_id": _NULLABLE_STR,
                "folder": {"type": ["object", "null"]},
                "kind": {"type": "string", "enum": ["document", "artifact"]},
                "content": {"type": "string"}, "note": {"type": "string"},
                "access": _ACCESS_OUT, "created_at": {"type": "string"},
                "updated_at": {"type": "string"}, "views": {"type": "integer"}, "rev": {"type": "integer"},
                "owner": {"type": "string", "enum": ["you", "someone else"]},
                "file": _FILE_INFO,
                **_PAGED_OUT,
                "format": {"type": "string", "enum": ["source", "text"]},
            },
            ["url", "slug", "title", "kind", "access", "created_at", "updated_at", "views", "owner"],
        ),
        annotations=_ann(True, False, True),
        handler=get_document,
    ),
    Tool(
        name="list_documents",
        title="List my documents",
        description=("List Markdrop documents and files, newest first, optionally filtered by a title "
                     "or slug search. scope 'mine' (default): the user's own; 'workspaces': what they "
                     "can open in their workspaces; 'shared': only what other people shared with them by "
                     "email (Shared with me); 'all': all of these."),
        scope=READ,
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 200, "description": "Optional text to match in titles or slugs."},
                "kind": {"type": "string", "enum": ["all", "document", "file"], "default": "all",
                         "description": "'document' for markdown, 'file' for published pages and files."},
                "type": {"type": "string", "enum": ["all", *FILE_TYPES], "default": "all",
                         "description": ("What it is: 'document' (markdown documents and pages), 'pdf', "
                                         "'video', 'image', 'sheet' (xlsx, csv), 'slides' (pptx), "
                                         "'word' (docx), 'html' (HTML pages and sites) or 'other'.")},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "cursor": {"type": "string", "maxLength": 100, "description": "next_cursor from a previous call."},
                "scope": {"type": "string", "enum": SCOPE_CHOICES, "default": "mine"},
            },
        },
        output_schema=_out({
            "items": {"type": "array", "items": _out({
                **_URL_PROPS, "slug": {"type": "string"}, "title": _NULLABLE_STR,
                "kind": {"type": "string", "enum": ["document", "artifact"]},
                "type": {"type": "string", "enum": list(FILE_TYPES)}, "access": _ACCESS_OUT,
                "views": {"type": "integer"}, "updated_at": {"type": "string"},
                "encrypted": {"type": "boolean"}, "owner": {"type": "string"},
                "workspace_id": _NULLABLE_STR,
            }, ["url", "markdrop_url", "slug", "title", "kind", "access", "views", "updated_at",
                "encrypted"])},
            "next_cursor": _NULLABLE_STR,
        }),
        annotations=_ann(True, False, True),
        handler=list_documents,
    ),
    Tool(
        name="set_access",
        title="Change who can open a document",
        description=(
            "Change who can open one of the user's documents: 'link' (anyone with the link), "
            "'private' (only the user), 'password' (anyone with the link and the password) or "
            "'workspace' (members of the workspace it is in). A document has one access level for "
            "every address it has — markdrop.in and its workspace's custom domains alike — so 'link' "
            "on a workspace document makes it public everywhere. Optionally set when the link expires. "
            "allow_resharing (owner only) is the Share dialog's 'Let people I share with add others': "
            "true lets people it's shared with add others, including people outside the workspace, "
            "never with more access than they have and never changing who can open it by link; false "
            "means only the owner shares it. Not given: unchanged (a workspace item without its own "
            "choice follows the workspace's setting, on by default). Give access, allow_resharing, or both."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "document": _DOC_REF,
                "access": {"type": "string", "enum": ACCESS_WITH_WORKSPACE},
                "password": {"type": "string", "minLength": 1, "maxLength": 100,
                             "description": "Required when access is 'password'."},
                "remove_password": {"type": "boolean",
                                    "description": "Only with access 'link': also remove the document's "
                                                   "password. Without it, a stored password is kept and "
                                                   "applies again."},
                "expires": {"type": "string", "enum": EXPIRY_CHOICES,
                            "description": "Optional: when the link stops working, counted from now."},
                "allow_resharing": {"type": "boolean",
                                    "description": "Optional: let people it's shared with add others "
                                                   "(true) or not (false)."},
            },
            "required": ["document"],
        },
        output_schema=_out({**_URL_PROPS, "access": _ACCESS_OUT, "expires_at": _NULLABLE_STR,
                            "allow_resharing": {"type": "boolean"}},
                           ["url", "markdrop_url", "access", "expires_at", "allow_resharing"]),
        annotations=_ann(False, False, True),
        handler=set_access,
    ),
    Tool(
        name="delete_document",
        title="Delete a document",
        description=("Delete one of the user's documents, pages or files: exactly the one at the slug or link "
                     "given (never matched by title, so another item with the same title is untouched). It goes "
                     "to the trash: its link stops working at once, and for 30 days it can be brought back as it "
                     "was with restore_document (or from Trash in Markdrop); then it is deleted for good. "
                     "permanent: true deletes it forever at once (also for an item already in the trash); only "
                     "its owner (or, for an item in the trash, an admin of its workspace) can, and only when the "
                     "user explicitly asked for that. A page with pages inside it needs children: 'delete' (they "
                     "go to the trash with it and come back with it) or 'lift' (they move up a level and stay). "
                     "The result lists every item deleted in deleted_items ({slug, title, kind: "
                     "file|page|document}, sub-pages first, the item itself last), any sub-pages moved up in "
                     "lifted_items, trashed (false only for a permanent delete) and restore_until."),
        scope=WRITE,
        writes=True,
        input_schema={"type": "object", "properties": {
            "document": _DOC_REF,
            "children": {"type": "string", "enum": ["delete", "lift"],
                         "description": "Only for a page with sub-pages: delete them too, or move them up a level."},
            "permanent": {"type": "boolean", "default": False,
                          "description": "Delete forever instead of moving to the trash. Can't be undone; only "
                                         "when the user asked for exactly that."},
        }, "required": ["document"]},
        output_schema=_out({"deleted": {"type": "boolean"}, "trashed": {"type": "boolean"},
                            "slug": {"type": "string"}, "restore_until": _NULLABLE_STR,
                            "deleted_items": _DELETED_ITEMS, "lifted_items": _DELETED_ITEMS},
                           ["deleted", "trashed", "slug", "restore_until", "deleted_items", "lifted_items"]),
        annotations=_ann(False, True, True),
        handler=delete_document,
    ),
    Tool(
        name="restore_document",
        title="Restore from the trash",
        description=("Bring a deleted document, page, file or folder back from the trash (within 30 days of "
                     "the delete): a page with the sub-pages deleted with it, a folder with its folders and "
                     "everything in them. It returns where it was: the same link, page, workspace, folder, access "
                     "and people. If the page or folder it was in is gone it goes to the top level (notes says "
                     "so). document: the item's slug or link, or for a folder the id list_trash gives as its "
                     "slug. list_trash shows what can be restored."),
        scope=WRITE,
        writes=True,
        input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
        output_schema=_out({"restored": {"type": "boolean"}, "slug": {"type": "string"},
                            "kind": {"type": "string", "enum": ["file", "page", "document", "folder"]},
                            "url": _NULLABLE_STR, "markdrop_url": _NULLABLE_STR, "workspace_url": _NULLABLE_STR,
                            "restored_items": _DELETED_ITEMS, "notes": {"type": "array", "items": {"type": "string"}}},
                           ["restored", "slug", "kind", "url", "restored_items", "notes"]),
        annotations=_ann(False, False, True),
        handler=restore_document,
    ),
    Tool(
        name="list_trash",
        title="List the trash",
        description=("What the user can restore: their deleted documents, pages and files, and everything "
                     "(folders too) deleted from workspaces they administer, newest first, with where each was, who deleted "
                     "it, when, and how many days are left before it is deleted for good (30 days after the "
                     "delete). Optionally only one workspace's."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "workspace": {**_WORKSPACE_ARG, "description": "Only items deleted from this workspace (id, name or domain)."},
        }},
        output_schema=_out({"items": {"type": "array", "items": {"type": "object", "properties": {
            "slug": {"type": "string", "description": "A document's slug, or a folder's id."}, "title": _NULLABLE_STR,
            "kind": {"type": "string", "enum": ["file", "page", "document", "folder"]}, "url": _NULLABLE_STR,
            "workspace": _NULLABLE_STR, "folder": _NULLABLE_STR, "parent": _NULLABLE_STR,
            "deleted_at": {"type": "string"}, "deleted_by": _NULLABLE_STR, "restore_until": {"type": "string"},
            "days_left": {"type": "integer"}, "sub_pages": {"type": "integer"},
            "items_inside": _NULLABLE_INT,
        }}}, "days": {"type": "integer"}}),
        annotations=_ann(True, False, True),
        handler=list_trash,
    ),
    Tool(
        name="get_document_stats",
        title="Document stats",
        description="View counts, unique readers, read depth and top referrers for one of the user's own documents.",
        scope=READ,
        input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
        output_schema=_out({
            "views": {"type": "integer"},
            "unique_readers": {"type": "integer"},
            "reads": {"type": "integer"},
            "avg_read_depth": {"type": ["number", "null"]},
            "top_referrers": {"type": "array", "items": _out({
                "referrer": {"type": "string"}, "views": {"type": "integer"}})},
            "last_viewed_at": _NULLABLE_STR,
        }),
        annotations=_ann(True, False, True),
        handler=get_document_stats,
    ),
    Tool(
        name="get_document_analytics",
        title="Document analytics",
        description=("How one of the user's own documents or files is being read or watched: views, people, "
                     "where they came from, and what the dashboard noticed. For a video or audio file: how "
                     "many are still watching at 0:30 / 25% / 50% / 75% / the end, where most leave, and "
                     "playback health. For a markdown document: how many read to the end, how far readers "
                     "get section by section, and what they copy and click. For a PDF: how many reach each "
                     "page. The owner's own views are never counted; workspace members' views are left out. "
                     "The text result is a short summary you can quote."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "document": _DOC_REF,
            "range": {"type": "string", "enum": ["7d", "30d", "90d", "all"], "default": "30d",
                      "description": "The period: the last 7, 30 or 90 days (compared with the period "
                                     "before), or all time."},
        }, "required": ["document"]},
        output_schema=_out({
            "slug": {"type": "string"},
            "title": {"type": "string"},
            "kind": {"type": "string", "enum": ["doc", "pdf", "video", "audio", "other"]},
            "range": {"type": "string"},
            "views": {"type": "integer"},
            "people": {"type": "integer"},
            "kpis": {"type": "array", "items": _out(
                {"key": {"type": "string"}, "label": {"type": "string"}, "value": {"type": "number"},
                 "unit": {"type": "string", "enum": ["count", "seconds", "percent", "hours"]},
                 "prev": {"type": ["number", "null"]}}, ["key", "label", "value", "unit"])},
            "top_sources": {"type": "array", "items": _out(
                {"channel": {"type": "string"}, "views": {"type": "integer"}})},
            "insights": {"type": "array", "items": _out({"title": {"type": "string"}, "body": {"type": "string"}})},
            "media": {"type": ["object", "null"], "description": "Video and audio only.", "properties": {
                "duration_s": {"type": ["number", "null"]},
                "sessions": {"type": "integer"},
                "retention_at": {"type": "object", "description": (
                    "Percent of people who pressed play still watching at 0:30, 25%, 50%, 75% and the end."),
                    "additionalProperties": {"type": ["number", "null"]}},
                "biggest_drop": {"type": ["object", "null"], "properties": {
                    "t": {"type": "number"}, "at": {"type": "string"}, "delta": {"type": "number"}}},
                "avg_watched_pct": {"type": ["number", "null"]},
                "qoe": {"type": "object", "properties": {
                    "startup_p50_ms": {"type": ["number", "null"]}, "stalled_pct": {"type": "number"},
                    "failed_pct": {"type": "number"}}},
            }},
            "content": {"type": ["object", "null"], "description": "Markdown documents only.", "properties": {
                "read_all_pct": {"type": "number"},
                "median_read_s": {"type": "number"},
                "sections": {"type": "array", "items": _out(
                    {"id": {"type": "string"}, "title": _NULLABLE_STR, "reached_pct": {"type": "number"},
                     "median_s": {"type": "number"}})},
                "top_copies": {"type": "array", "items": _out(
                    {"section": _NULLABLE_STR, "preview": _NULLABLE_STR, "n": {"type": "integer"}})},
                "top_links": {"type": "array", "items": _out(
                    {"href": {"type": "string"}, "section": _NULLABLE_STR, "n": {"type": "integer"}})},
            }},
            "pages": {"type": ["object", "null"], "description": "PDFs only.", "properties": {
                "npages": _NULLABLE_INT,
                "reach": {"type": "array", "items": _out({"page": {"type": "integer"}, "pct": {"type": "number"}})},
                "biggest_drop": {"type": ["object", "null"], "properties": {
                    "after_page": {"type": "integer"}, "delta": {"type": "number"}}},
            }},
            "comments": {"type": ["object", "null"], "description": (
                "Pages and Markdown documents: comment threads (comment_insights has more)."), "properties": {
                "open": {"type": "integer"}, "resolved": {"type": "integer"}, "messages": {"type": "integer"},
                "median_first_reply_s": {"type": ["number", "null"]}, "waiting_for_reply": {"type": "integer"},
                "top_sections": {"type": "array", "items": _out({"title": {"type": "string"},
                                                                  "threads": {"type": "integer"}})},
            }},
        }),
        annotations=_ann(True, False, True),
        handler=get_document_analytics,
    ),
    Tool(
        name="analyze_document_engagement",
        title="Analyse a document's engagement (AI)",
        description=("Markdrop's AI reads the analytics of one of the user's own documents or files and says "
                     "what to change, with 3 to 5 findings that point at the exact place. kind: content (a "
                     "Markdown document or page: why readers stop, section by section, with rewrites), media "
                     "(a video or audio file: drops, skips and rewatches with timestamps, chapter suggestions), "
                     "pages (a PDF: where readers stop and linger, page by page) or versions (a file with several "
                     "versions: which works better, with a confidence Markdrop computes). Defaults to the "
                     "document's own kind. Only the numbers and the owner's own content are sent to the AI, "
                     "never anything about individual viewers; an end-to-end encrypted "
                     "document's content is never sent. Needs at least 20 sessions; results are cached and "
                     "shared with the dashboard (refresh re-analyses). Counts towards the user's AI limits."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "document": _DOC_REF,
            "kind": {"type": "string", "enum": ["content", "media", "pages", "versions"],
                     "description": "Which analysis (default: the document's own)."},
            "range": {"type": "string", "enum": ["7d", "30d", "90d", "all"], "default": "30d",
                      "description": "The period analysed (versions are compared over their whole life)."},
            "refresh": {"type": "boolean", "default": False,
                        "description": "Analyse again even if a cached analysis exists."},
        }, "required": ["document"]},
        output_schema=_out({
            "slug": {"type": "string"},
            "title": {"type": "string"},
            "kind": {"type": "string"},
            "range": {"type": "string"},
            "state": {"type": "string", "enum": ["ready", "empty", "thin", "encrypted", "unsupported"]},
            "available_kinds": {"type": "array", "items": {"type": "string"}},
            "generated_at": _NULLABLE_STR,
            "stale": {"type": "boolean"},
            "note": _NULLABLE_STR,
            "sample": {"type": ["object", "null"], "properties": {
                "have": {"type": "integer"}, "need": {"type": "integer"}}},
            "result": {"type": ["object", "null"], "description": (
                "summary, findings [{severity, title, why, suggestion, section?|t?|page?|version?, rewrite?}], "
                "and per kind: chapters and moments (media), verdict with confidence (versions).")},
        }),
        annotations=_ann(True, False, False),
        handler=analyze_document_engagement,
    ),
    Tool(
        name="get_viewers",
        title="Who's viewing",
        description=(
            "Who has a document or file open right now (live presence), as its page shows it: the "
            "owner, workspace members and people it was shared with by email appear by name, everyone "
            "else (and anyone who chose 'show me as anonymous') as 'Anonymous <Animal>'; each with "
            "the section, page or video time they are on and whether they are active or away, plus "
            "the total. Works for any document the user can open. An end-to-end encrypted document "
            "gives only the count; if its owner turned 'Show who's viewing' off, nothing. Never "
            "returns emails or account ids, and asking doesn't add the user to the list."
        ),
        scope=READ,
        input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
        output_schema=_out(
            {
                **_URL_PROPS, "slug": {"type": "string"},
                "presence": {"type": "string", "enum": ["on", "off", "count_only"],
                             "description": ("'off': the owner turned 'Show who's viewing' off (no "
                                             "count either); 'count_only': end-to-end encrypted.")},
                "total": {"type": ["integer", "null"],
                          "description": "People on it now (a person's tabs count once); null when off."},
                "viewers": {"type": "array", "description": (
                    f"Up to {viewers.MAX_LISTED} entries: named people first, active before away."),
                    "items": _out({
                        "name": {"type": "string", "description": "Their name, or 'Anonymous <Animal>'."},
                        "anonymous": {"type": "boolean"},
                        "owner": {"type": "boolean", "description": "The document's owner."},
                        "state": {"type": "string", "enum": ["active", "away"],
                                  "description": "'away': their tab is in the background."},
                        "section": {**_NULLABLE_STR, "description": (
                            "Where they are: a heading, 'Page 3' or 'At 2:30'.")},
                        "you": {"type": "boolean", "description": "One of the user's own open tabs."},
                        "editing": {"type": "boolean",
                                    "description": "Editing the page right now (holds its edit lock)."},
                    })},
            },
            ["url", "markdrop_url", "slug", "presence", "total", "viewers"],
        ),
        annotations=_ann(True, False, True),
        handler=get_viewers,
    ),
    Tool(
        name="set_presence",
        title="Turn who's viewing on or off",
        description=(
            "Turn 'Show who's viewing' on or off for one of the user's own documents or files (owner "
            "only; on by default). Off: nobody on the page sees anyone, not even a count, and pages "
            "stop reporting where readers are. Use get_viewers to see who is on it."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "document": _DOC_REF,
                "show": {"type": "boolean", "description": "true to show who's viewing, false to hide it."},
            },
            "required": ["document", "show"],
        },
        output_schema=_out({**_URL_PROPS, "slug": {"type": "string"}, "show_presence": {"type": "boolean"}},
                           ["url", "markdrop_url", "slug", "show_presence"]),
        annotations=_ann(False, False, True),
        handler=set_presence,
    ),
    Tool(
        name="search",
        title="Search everything I can open",
        description=("Fuzzy search over everything the user can open in Markdrop: their own documents, pages "
                     "and files (private ones too), their workspaces' items, what is shared with them, and with "
                     "kind folder / workspace / guide also folders, workspaces and Guides pages. Matches titles, "
                     "headings, text and file contents (HTML, PDF), with typos, partial words and any word order. "
                     "Encrypted and password-protected items match by title only. scope: all (default), mine, "
                     "workspaces or workspace:<id>; kind: page, doc, file, folder, workspace, guide (comma-separated); "
                     "updated: any, week, month; owner: me, anyone, or a person (name, email or id: what they own, "
                     "e.g. \"everything Arun created\"; the backlog and to-do pages Markdrop keeps for people don't "
                     "count). query may be left out when owner, updated or space narrows it: then documents, pages "
                     "and files newest first. Returns ids to pass to fetch."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "query": {"type": "string", "maxLength": 200,
                      "description": "Words to find. Optional when owner, updated or space is given."},
            "scope": {"type": "string", "maxLength": 40, "default": "all",
                      "description": "all | mine | workspaces | workspace:<workspace id>"},
            "kind": {"type": "string", "maxLength": 80,
                     "description": "page, doc, file, folder, workspace or guide; comma-separated. Default: page,doc,file."},
            "owner": {"type": "string", "maxLength": 200, "description": (
                "anyone (default), me, or a member of the user's workspaces by name (a unique first name is "
                "enough), email or id (list_workspace_members): only what that person owns.")},
            "updated": {"type": "string", "enum": ["any", "week", "month"], "default": "any"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}},
            "required": []},
        output_schema=_out({"results": {"type": "array", "items": _out({
            "id": {"type": "string"}, "title": {"type": "string"}, "url": {"type": "string"},
            "kind": {"type": "string"}, "snippet": {"type": "string"}, "workspace": _NULLABLE_STR,
            "folder": _NULLABLE_STR, "owner": _NULLABLE_STR, "updated_at": {"type": "string"},
            "fetchable": {"type": "boolean"}}, ["id", "title", "url", "kind"])}}),
        annotations=_ann(True, False, True),
        handler=search,
    ),
    Tool(
        name="ask_documents",
        title="Ask (AI)",
        description=("Ask, the in-app assistant (\"Ask <Workspace>\", \"Ask my files\", \"Ask this page\"). "
                     "Ask a question in plain words; Markdrop's AI searches everything the user can open "
                     "(meetings and their transcripts, documents, pages, files, Guides) and answers briefly, "
                     "citing the items it used as [n] (a meeting's transcript moment as [n-sK]) with their links. "
                     "It reads who created and last edited each item, its teams, its status and its comment threads, "
                     "and a meeting's open and done action items, so ask who / which / how many questions directly "
                     "('which documents did Rahul write?', 'what feedback did Meera leave on the billing PRD?'); "
                     "a name that fits several members is answered for each of them. "
                     "Pass the returned thread_id to ask a follow-up in the same conversation. intent: ask "
                     "(default), catch_up (what changed in the last 7 days) or my_actions (open tasks that "
                     "@mention the user). Only text the user can read is sent to the AI; "
                     "workspaces with AI turned off are left out. scope: all (default), workspace:<id> (Ask "
                     "<Workspace>) or mine (Ask my files: the user's own items outside any workspace); folder: "
                     "only that folder of the workspace (and its sub-folders); page: ask about that document or page "
                     "first (then its workspace's meetings and documents), as the in-app assistant's Ask this page. "
                     "It knows who is asking (the signed-in user: name, email, workspaces and role, how they appear "
                     "in meetings), so pass questions about the user as they are: 'what did I say in my last "
                     "sync-up', 'my action items', 'what have I been working on', 'which workspaces am I in'. "
                     "Prefer ask_meetings for questions only about meetings. "
                     "Counts towards the user's AI limits."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "question": {"type": "string", "maxLength": 500,
                         "description": "The question (may be empty with intent catch_up or my_actions)."},
            "scope": {"type": "string", "maxLength": 40, "default": "all",
                      "description": "all | workspace:<workspace id> | mine"},
            "thread_id": {"type": "string", "maxLength": 40,
                          "description": "Continue this conversation (from an earlier answer)."},
            "intent": {"type": "string", "enum": ["ask", "catch_up", "my_actions", "what_changed"],
                       "description": "ask (default; detected from the words when left out), catch_up, my_actions or "
                                      "what_changed (since you last looked)."},
            "page": {"type": "string", "maxLength": 300,
                     "description": "Optional: a document or page (slug or link) to ask about first; then its "
                                    "workspace's meetings (recorded decisions) and documents."},
            "folder": {"type": "string", "maxLength": 40,
                       "description": "Optional: only this folder (its id, from list_folders) and its sub-folders; "
                                      "needs scope workspace:<id>."}},
            "required": ["question"]},
        output_schema=_out({
            "answer": {"type": "string"},
            "citations": {"type": "array", "items": _out({
                "n": {"type": "integer"}, "title": {"type": "string"}, "url": {"type": "string"},
                "kind": {"type": "string"}, "id": {"type": "string"}, "label": {"type": "string"},
                "moment": {"type": "string"}, "task": {"type": "string"}}, ["n", "title", "url"])},
            "results": {"type": "array", "items": _out({
                "n": {"type": "integer"}, "title": {"type": "string"}, "url": {"type": "string"},
                "kind": {"type": "string"}, "id": {"type": "string"}}, ["n", "title", "url"])},
            "thread_id": _NULLABLE_STR,
            "intent": {"type": "string"},
            "people": {"type": "array", "items": {"type": "object"}}}),
        annotations=_ann(True, False, False),
        handler=ask_documents,
    ),
    Tool(
        name="ask_suggestions",
        title="Ask: suggested questions",
        description=("What to ask about right now. With workspace (an id from list_workspaces): that workspace's "
                     "live team questions, each with its topic (\"Sourcing: What did we decide this week?\"), "
                     "written by Markdrop's AI from the last 7 days of meetings and pages every member can read "
                     "(never a restricted meeting or a private page), refreshed as they change, the same list for "
                     "every member; and the user's own (their action items, their latest meeting). With team "
                     "too: that team's own list, from its meetings and pages only (General: the workspace's); "
                     "quiet is true when nothing happened there lately. Without workspace: the user's own only. "
                     "Reading the list never calls the model."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "workspace": {"type": "string", "maxLength": 40,
                          "description": "Optional: a workspace id (from list_workspaces)."},
            "team": {"type": "string", "maxLength": 60,
                     "description": "Optional, with workspace: a team id, slug or name (from list_teams)."}}},
        output_schema=_out({
            "workspace": {"type": ["object", "null"]},
            "team_scope": {"type": ["object", "null"]},
            "quiet": {"type": "boolean"},
            "updated_at": _NULLABLE_STR,
            "refreshing": {"type": "boolean"},
            "team": {"type": "array", "items": _out({"topic": _NULLABLE_STR, "question": {"type": "string"}}, ["question"])},
            "personal": {"type": "array", "items": _out({"label": {"type": "string"}, "question": {"type": "string"},
                                                         "intent": {"type": "string"}}, ["question"])}}),
        annotations=_ann(True, False, True),
        handler=ask_suggestions,
    ),
    Tool(
        name="fetch",
        title="Fetch a document",
        description=(
            "Fetch the full text of a document by the id returned from search (a slug or Markdrop link). "
            "A PDF, PowerPoint deck, Word or Excel file comes back by page ('--- Page N ---', '--- Slide N ---'), "
            "about 40,000 characters per call: metadata has total_pages and next_page_from (pass it as "
            "page_from for the rest). An HTML file comes back as its visible text in parts (part, total_parts, "
            "next_part). A scanned PDF with no text says so."
        ),
        scope=READ,
        input_schema={"type": "object", "properties": {"id": {**_DOC_REF, "description": "An id from search, or a slug or link."},
                                                       **_PAGE_PARAMS},
                      "required": ["id"]},
        output_schema=_out({
            "id": {"type": "string"}, "title": {"type": "string"}, "text": {"type": "string"},
            "url": {"type": "string"},
            "metadata": _out({"kind": {"type": "string", "enum": ["document", "artifact"]},
                              "updated_at": {"type": "string"}, **_PAGED_OUT,
                              "note": {"type": "string"}}, ["kind", "updated_at"]),
        }),
        annotations=_ann(True, False, True),
        handler=fetch,
    ),
    Tool(
        name="list_shares",
        title="List my P2P shares",
        description=(
            "List the peer-to-peer file shares the user started while signed in (in the browser, or "
            "from the markdrop CLI with their API token), newest first, with whether each one is live "
            "right now and how many recipients are connected. A share is listed once its first "
            "recipient has connected; before that, check its link with get_share_status. "
            "downloads_completed counts downloads "
            "finished in a recipient's browser; downloads with the markdrop CLI aren't counted. "
            "This server can't send or receive files: that needs the markdrop CLI's local MCP server."
        ),
        scope=READ,
        input_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "live_only": {"type": "boolean", "default": False,
                              "description": "Only shares whose sender is online right now."},
            },
        },
        output_schema=_out({
            "shares": {"type": "array", "items": _out({
                "id": {"type": "string"}, "url": {"type": "string"},
                "file_name": _NULLABLE_STR, "file_count": {"type": "integer"},
                "total_bytes": {"type": ["integer", "null"]}, "started_at": {"type": "string"},
                "live": {"type": "boolean"}, "recipients_now": {"type": "integer"},
                "downloads_completed": {"type": "integer"},
            })},
            "count": {"type": "integer"},
        }),
        annotations=_ann(True, False, True),
        handler=list_shares,
    ),
    Tool(
        name="get_share_status",
        title="Check a share link",
        description=(
            "Check a Markdrop peer-to-peer share link (https://markdrop.in/share/...): whether the "
            "sender is online and recipients can join. For the user's own shares it also says what "
            "is being shared, how many recipients are connected and how many downloads finished."
        ),
        scope=READ,
        input_schema={
            "type": "object",
            "properties": {
                "link": {"type": "string", "minLength": 1, "maxLength": 2048,
                         "description": "The share link (https://markdrop.in/share/<id>) or just its id."},
            },
            "required": ["link"],
        },
        output_schema=_out(
            {
                "id": {"type": "string"}, "url": {"type": "string"},
                "sender_online": {"type": "boolean"}, "can_join": {"type": "boolean"},
                "reason": {"type": "string", "enum": list(SHARE_REASONS)},
                "yours": {"type": "boolean"},
                "file_name": _NULLABLE_STR, "file_count": {"type": "integer"},
                "total_bytes": {"type": ["integer", "null"]}, "started_at": {"type": "string"},
                "recipients_now": {"type": "integer"}, "downloads_completed": {"type": "integer"},
            },
            ["id", "url", "sender_online", "can_join", "reason", "yours"],
        ),
        annotations=_ann(True, False, True),
        handler=get_share_status,
    ),
    Tool(
        name="create_upload",
        title="Start a file upload",
        description=(
            "Upload a file from the machine you run shell commands on (video up to 2 GB, PDF, image, "
            "HTML, spreadsheet, Word .docx, PowerPoint .pptx...) as a Markdrop link, or replace the file behind an existing link "
            "with target_slug: the link, access, title and views stay the same and the previous "
            "version is kept and can be restored. Give the file's name, exact size in bytes and "
            "sha256 (e.g. `shasum -a 256 FILE`). Returns each part's upload link (short_url, "
            "https://api.markdrop.in/u/…, single use, 60 minutes; url is the long presigned form) plus "
            "the exact shell commands (split + curl) that send the bytes; then call complete_upload. "
            "Several files: create_uploads does them in one call. Never put file contents in an argument. If the user's computer runs "
            "the local Markdrop server (markdrop mcp), its upload_file / replace_file tools are simpler."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "file_name": {"type": "string", "minLength": 1, "maxLength": 255,
                              "description": "The file's name with its extension, e.g. 'demo.mp4'."},
                "size_bytes": {"type": "integer", "minimum": 1,
                               "description": "Exact size in bytes (e.g. `wc -c < FILE`)."},
                "content_type": {"type": "string", "maxLength": 255,
                                 "description": "MIME type, e.g. 'video/mp4'. Optional: the extension decides when omitted."},
                "sha256": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$",
                           "description": "Hex sha256 of the file; the upload is verified against it."},
                "target_slug": {**_DOC_REF, "description": (
                    "Replace the file at this slug or link (one the user owns) instead of creating "
                    "a new link.")},
                "title": {"type": "string", "maxLength": 200, "description": "Optional title (a new title for a replaced file)."},
                "access": {**_PUBLISH_OPTIONS["access"], "description": (
                    "New uploads only: 'link' (default), 'private', 'password' or 'workspace' (needs workspace).")},
                "password": _PUBLISH_OPTIONS["password"],
                "workspace": {**_WORKSPACE_ARG, "description": "New uploads only: file it in this workspace (id, name or custom domain)."},
                "folder": {**_FOLDER_ARG, "description": "New uploads only: an existing folder of that workspace."},
                "slug": {**_PUBLISH_OPTIONS["slug"], "description": (
                    "New uploads only: a custom address (markdrop.in/<slug>), 3-50 letters, digits, "
                    "- or _. Taken or reserved is an error before any byte is sent, never a silent "
                    "rename. Default: derived from the file name.")},
            },
            "required": ["file_name", "size_bytes", "sha256"],
        },
        output_schema=_out({
            "upload_id": {"type": "string"}, "part_size": {"type": "integer"},
            "parts": {"type": "array", "items": _out({"part_number": {"type": "integer"},
                                                       "url": {"type": "string"},
                                                       "short_url": {"type": "string"}},
                                                      ["part_number", "url"])},
            "expires_at": {"type": "string"}, "instructions": {"type": "string"},
        }),
        annotations=_ann(False, False, False),
        handler=create_upload,
    ),
    Tool(
        name="complete_upload",
        title="Finish a file upload",
        description=(
            "Finish an upload started with create_upload, once every part is uploaded: storage "
            "assembles the parts, Markdrop checks the size and sha256, then publishes the file (or "
            "swaps it in behind target_slug's link as a new version). Returns the link, or "
            "state 'verifying' for a large file: then poll get_upload_status. Safe to call again."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "upload_id": _UPLOAD_ID,
                "parts": {
                    "type": "array", "maxItems": 10000,
                    "description": ("Each part's number and the ETag its upload returned. Optional: "
                                    "omitted, the parts storage received are used."),
                    "items": {"type": "object", "properties": {
                        "part_number": {"type": "integer", "minimum": 1},
                        "etag": {"type": "string", "minLength": 1}},
                        "required": ["part_number", "etag"]},
                },
            },
            "required": ["upload_id"],
        },
        output_schema=_out(
            {"state": {"type": "string", "enum": ["done", "verifying"]}, "upload_id": {"type": "string"},
             **_RESULT_PROPS},
            ["state"],
        ),
        annotations=_ann(False, False, True),
        handler=complete_upload,
    ),
    Tool(
        name="create_uploads",
        title="Start many file uploads",
        description=(
            "Upload several files at once (up to 50) from the machine you run shell commands on: one "
            "call here, one shell block, then one complete_uploads. Give each file's name, exact size "
            "in bytes and sha256 (e.g. `wc -c < F; shasum -a 256 F`), and optionally its local path "
            "(used in the shell block), title, slug, folder and access; workspace, folder and access "
            "given at the top apply to every file that doesn't say otherwise. Returns, per file, "
            "upload_id and short upload link(s) (https://api.markdrop.in/u/…, each works once, for 60 "
            "minutes), and script: the curl lines that send every file. A file that can't be uploaded "
            "(wrong type, taken slug, …) is reported with its error; the others go ahead. Never put "
            "file contents in an argument. To replace the file behind an existing link use "
            "create_upload with target_slug (or the local server's replace_file)."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "files": {
                    "type": "array", "minItems": 1, "maxItems": 50,
                    "description": "The files, at most 50.",
                    "items": {"type": "object", "properties": {
                        "file_name": {"type": "string", "minLength": 1, "maxLength": 255,
                                      "description": "The file's name with its extension, e.g. 'q3.pdf'."},
                        "size_bytes": {"type": "integer", "minimum": 1, "description": "Exact size in bytes."},
                        "size": {"type": "integer", "minimum": 1, "description": "Same as size_bytes."},
                        "sha256": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$",
                                   "description": "Hex sha256 of the file; the upload is verified against it."},
                        "path": {"type": "string", "maxLength": 1024, "description": (
                            "Optional: the file's path on the machine that will run the shell block "
                            "(default: file_name, run from its folder).")},
                        "content_type": {"type": "string", "maxLength": 255,
                                         "description": "Optional MIME type; the extension decides when omitted."},
                        "title": {"type": "string", "maxLength": 200, "description": "Optional title."},
                        "slug": {**_PUBLISH_OPTIONS["slug"], "description": (
                            "Optional custom address (markdrop.in/<slug>), 3-50 letters, digits, - or _. "
                            "Taken or reserved is that file's error, never a silent rename.")},
                        "access": {**_PUBLISH_OPTIONS["access"], "description": (
                            "Optional: 'link', 'private', 'password' or 'workspace'. Default: the top-level "
                            "access, else the folder's \"new items start as\" (else the workspace's default, "
                            "else 'link').")},
                        "password": _PUBLISH_OPTIONS["password"],
                        "workspace": {**_WORKSPACE_ARG, "description": "Optional: this file's workspace (overrides the top-level one)."},
                        "folder": {**_FOLDER_ARG, "description": "Optional: an existing folder of the workspace."},
                    }, "required": ["file_name", "sha256"]},
                },
                "workspace": {**_WORKSPACE_ARG, "description": "Optional: file every upload in this workspace (id, name or custom domain)."},
                "folder": {**_FOLDER_ARG, "description": "Optional: an existing folder of that workspace, for every file."},
                "access": {**_PUBLISH_OPTIONS["access"], "description": (
                    "Optional default access for every file: 'link', 'private', 'password' or 'workspace'.")},
                "password": _PUBLISH_OPTIONS["password"],
            },
            "required": ["files"],
        },
        output_schema=_out({
            "uploads": {"type": "array", "items": {"type": "object", "properties": {
                "index": {"type": "integer"}, "ok": {"type": "boolean"}, "file_name": {"type": "string"},
                "upload_id": {"type": "string"}, "url": {"type": "string"},
                "part_size": {"type": "integer"}, "part_count": {"type": "integer"},
                "parts": {"type": "array", "items": {"type": "object", "properties": {
                    "part_number": {"type": "integer"}, "url": {"type": "string"}}}},
                "expires_at": {"type": "string"}, "resumed": {"type": "boolean"}, "error": {"type": "string"},
            }, "required": ["index", "ok", "file_name"]}},
            "count": {"type": "integer"}, "failed": {"type": "integer"},
            "upload_ids": {"type": "array", "items": {"type": "string"}}, "script": {"type": "string"},
        }, ["uploads", "count", "failed"]),
        annotations=_ann(False, False, False),
        handler=create_uploads,
    ),
    Tool(
        name="complete_uploads",
        title="Finish many file uploads",
        description=(
            "Finish uploads started with create_uploads (or create_upload), once the shell block ran: "
            "each file is assembled, its size and sha256 checked, and it is published. Returns per file "
            "state 'done' with its link, 'verifying' (a large file still being checked: call again) or "
            "an error (the others are not affected). Safe to call again."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "upload_ids": {"type": "array", "minItems": 1, "maxItems": 50,
                               "items": {**_UPLOAD_ID, "description": "An upload_id from create_uploads."},
                               "description": "The upload_ids create_uploads returned (at most 50)."},
            },
            "required": ["upload_ids"],
        },
        output_schema=_out({
            "results": {"type": "array", "items": {"type": "object", "properties": {
                "upload_id": {"type": "string"}, "state": {"type": "string"}, "error": {"type": "string"},
                **_RESULT_PROPS}, "required": ["upload_id", "state"]}},
            "done": {"type": "integer"}, "verifying": {"type": "integer"}, "failed": {"type": "integer"},
        }),
        annotations=_ann(False, False, True),
        handler=complete_uploads,
    ),
    Tool(
        name="get_upload_status",
        title="Check a file upload",
        description=(
            "State of an upload from create_upload: 'uploading' (with the parts received so far), "
            "'verifying', 'done' (with the result: link and version), 'failed' (with the error), "
            "'expired' or 'cancelled'."
        ),
        scope=READ,
        input_schema={"type": "object", "properties": {"upload_id": _UPLOAD_ID}, "required": ["upload_id"]},
        output_schema=_out(
            {
                "upload_id": {"type": "string"},
                "state": {"type": "string", "enum": ["uploading", "verifying", "done", "failed",
                                                     "expired", "cancelled"]},
                "file_name": {"type": "string"}, "content_type": {"type": "string"},
                "size_bytes": {"type": "integer"}, "sha256": {"type": "string"},
                "part_size": {"type": "integer"}, "part_count": {"type": "integer"},
                "parts_uploaded": {"type": "array", "items": _out({
                    "part_number": {"type": "integer"}, "etag": {"type": "string"},
                    "size": {"type": "integer"}})},
                "target_slug": _NULLABLE_STR, "expires_at": {"type": "string"},
                "verified_bytes": {"type": "integer"},
                "result": _out(_RESULT_PROPS, ["url", "slug", "version", "size_bytes", "content_type", "sha256"]),
                "error": {"type": "string"},
            },
            ["upload_id", "state", "size_bytes", "part_size", "part_count", "parts_uploaded", "expires_at"],
        ),
        annotations=_ann(True, False, True),
        handler=get_upload_status,
    ),
    Tool(
        name="get_file_info",
        title="File details",
        description=(
            "Details of a Markdrop file (video, PDF, image, page...) by slug or link: type, size, "
            "sha256, current version, duration and dimensions for video or audio, and poster and "
            "download links. Works for the user's files and files they can open."
        ),
        scope=READ,
        input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
        output_schema=_FILE_INFO,
        annotations=_ann(True, False, True),
        handler=get_file_info,
    ),
    Tool(
        name="list_file_versions",
        title="List file versions",
        description=(
            "The kept versions of one of the user's files, newest first, marking the current one. "
            f"Up to {settings.file_versions_keep} versions are kept per file; restore one with "
            "restore_file_version."
        ),
        scope=READ,
        input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
        output_schema=_out({"versions": {"type": "array", "items": _out(
            {
                "version": {"type": "integer"}, "size_bytes": {"type": "integer"},
                "sha256": _NULLABLE_STR, "content_type": {"type": "string"},
                "created_at": _NULLABLE_STR, "current": {"type": "boolean"}, "media": _MEDIA,
                "filename": _NULLABLE_STR,
            },
            ["version", "size_bytes", "sha256", "content_type", "created_at", "current"],
        )}}),
        annotations=_ann(True, False, True),
        handler=list_file_versions,
    ),
    Tool(
        name="restore_file_version",
        title="Restore a file version",
        description=(
            "Make an earlier version of one of the user's files current again, keeping its link. "
            "The restored file becomes a new version; nothing is deleted, so this can be undone by "
            "restoring again."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "document": _DOC_REF,
                "version": {"type": "integer", "minimum": 1,
                            "description": "The version number from list_file_versions."},
            },
            "required": ["document", "version"],
        },
        output_schema=_FILE_INFO,
        annotations=_ann(False, False, False),
        handler=restore_file_version,
    ),
    Tool(
        name="set_captions",
        title="Add captions to a video",
        description=(
            "Add or replace a video file's captions (subtitles) from a .vtt or .srt file's text, or remove "
            "them (remove: true). The player shows them; global search and ask_documents read the video by "
            "minute and link to the moment. Needs edit rights on the file; at most 2 MB."
        ),
        scope=WRITE,
        writes=True,
        input_schema={
            "type": "object",
            "properties": {
                "document": _DOC_REF,
                "file_name": {"type": "string", "maxLength": 200,
                              "description": "The captions file's name, ending .vtt or .srt (e.g. 'demo.en.vtt')."},
                "content": {"type": "string", "maxLength": 2_200_000,
                            "description": "The .vtt or .srt file's text (WebVTT or SubRip cues)."},
                "remove": {"type": "boolean", "description": "true removes the video's captions instead."},
            },
            "required": ["document"],
        },
        output_schema=_out({"url": {"type": "string"}, "slug": {"type": "string"}, "captions": _NULLABLE_STR},
                           ["url", "slug"]),
        annotations=_ann(False, False, True),
        handler=set_captions,
    ),
]


_WS_ITEM = _out({
    "slug": {"type": "string"}, "title": _NULLABLE_STR, "kind": {"type": "string"},
    "url": {"type": "string"}, "markdrop_url": {"type": "string"}, "access": _ACCESS_OUT,
    "redacted": {"type": "boolean"}, "folder": _NULLABLE_STR, "owner": {"type": "string"},
    "created_at": _NULLABLE_STR, "updated_at": _NULLABLE_STR,
    "teams": {"type": "array", "items": {"type": "string"},
              "description": "Its teams the user can open ([] = company-wide)."},
    "system_page": {"type": ["string", "null"], "enum": ["team_backlog", "to_dos", None], "description": (
        "Set on the pages Markdrop keeps itself (a team's backlog, a person's to-do page): their owner "
        "didn't write them, so the owner filter leaves them out.")},
    "preview": {"type": ["string", "null"], "description": (
        "Only with previews=true: the start of the item as plain text, what its card in the app's "
        "Cards view shows (headings and first lines, a sheet's first cells, a text file's first "
        "lines). Null when there is no text to show (an image, a video, audio).")},
}, ["slug", "title", "kind", "url", "markdrop_url", "access", "owner"])

TOOLS += [
    Tool(
        name="list_workspaces",
        title="List my workspaces",
        description=("The workspaces the user belongs to: id, name, their role, custom domains (and "
                     "whether each is live), the default access for new documents and allow_resharing "
                     "(whether people a document is shared with may share it onward, for items without their "
                     "own choice; admins change it in workspace settings). Use the id, name or a domain as "
                     "`workspace` in the other tools."),
        scope=READ,
        input_schema={"type": "object", "properties": {}},
        output_schema=_out({"workspaces": {"type": "array", "items": _out({
            "workspace_id": {"type": "string"}, "name": {"type": "string"}, "role": {"type": "string"},
            "custom_domains": {"type": "array"}, "default_access": {"type": "string"},
            "allow_resharing": {"type": "boolean"},
        })}}),
        annotations=_ann(True, False, True),
        handler=list_workspaces,
    ),
    Tool(
        name="list_folders",
        title="List a workspace's folders",
        description=("The folders of a workspace as paths (e.g. 'guides/setup'), with how many items the user can open "
                     "in each, when something in each last changed, and whose items are in it (up to three people). "
                     "Each folder's path or id is what rename_folder, move_folder and delete_folder take."),
        scope=READ,
        input_schema={"type": "object", "properties": {"workspace": _WORKSPACE_ARG}, "required": ["workspace"]},
        output_schema=_out({"workspace_id": {"type": "string"}, "folders": {"type": "array"},
                            "root_items": {"type": "integer"}}),
        annotations=_ann(True, False, True),
        handler=list_folders,
    ),
    Tool(
        name="list_workspace_members",
        title="List a workspace's members",
        description=("The members of a workspace the user belongs to: name, account id and role (owner, admin, "
                     "member, viewer), and their email addresses when the user is an admin or the owner of "
                     "the workspace. include_invitations (admins) adds the pending invitations. Use the id to mention someone in a page: "
                     ":person[Name]{id=\"<id>\"} (a name without an id also works when exactly one member has "
                     "it)."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "workspace": _WORKSPACE_ARG,
            "include_invitations": {"type": "boolean", "description": "Admins: also the pending invitations."}},
            "required": ["workspace"]},
        output_schema=_out({"workspace_id": {"type": "string"}, "invitations": {"type": "array", "items": {"type": "object"}},
                            "members": {"type": "array", "items": _out({
            "name": {"type": "string"}, "id": {"type": "string"},
            "role": {"type": "string", "enum": ["owner", "admin", "member", "viewer"]},
            "email": {"type": "string", "description": "Only for the workspace's admins and owner."},
        }, ["name", "id", "role"])}}, ["workspace_id", "members"]),
        annotations=_ann(True, False, True),
        handler=list_workspace_members,
    ),
    Tool(
        name="list_workspace_items",
        title="List a workspace's documents",
        description=("Documents and files in a workspace (or one folder of it) that the user can open, "
                     "newest first (most recently updated), with their canonical links (custom domain when live), "
                     "who owns each, when it was created and updated, and its teams. Filter by owner (a member's "
                     "name, email or id: what they created; the backlog and to-do pages Markdrop keeps don't "
                     "count), team, created_after / created_before, updated_after / updated_before (ISO dates, "
                     "both ends inclusive), access or query (title words). A page at a time: when next_cursor is "
                     "set, pass it back exactly as cursor, with the same filters, for the next page. "
                     "previews=true adds the start of each item as plain text (what its card shows in the "
                     "app's Cards view); it is slower, so ask for it with a small limit."),
        scope=READ,
        input_schema={"type": "object", "properties": {
            "workspace": _WORKSPACE_ARG,
            "folder": {**_FOLDER_ARG, "description": "Optional: only this folder (path)."},
            "access": {"type": "string", "enum": ["private", "workspace", "link"], "description": (
                "Optional: only items with this access: 'private' (only their owner and people they're "
                "shared with), 'workspace' (members) or 'link' (anyone with the link, with or without a "
                "password).")},
            "query": {"type": "string", "maxLength": 200},
            "owner": {"type": "string", "maxLength": 200, "description": (
                "Optional: only items this member owns: their name (a unique first name is enough), email, "
                "id (list_workspace_members) or me.")},
            "team": {"type": "string", "maxLength": 200,
                     "description": "Optional: only this team's items: its id, slug or name (list_teams)."},
            "created_after": {"type": "string", "maxLength": 40,
                              "description": "Optional: created on or after this ISO date (YYYY-MM-DD) or date-time."},
            "created_before": {"type": "string", "maxLength": 40,
                               "description": "Optional: created on or before this ISO date (the whole day) or date-time."},
            "updated_after": {"type": "string", "maxLength": 40,
                              "description": "Optional: last updated on or after this ISO date or date-time."},
            "updated_before": {"type": "string", "maxLength": 40,
                               "description": "Optional: last updated on or before this ISO date (the whole day) or date-time."},
            "cursor": {"type": "string", "maxLength": 300,
                       "description": "Optional: the next_cursor of the previous call, exactly (same filters)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            "previews": {"type": "boolean", "default": False,
                         "description": "Add each item's opening text as `preview`."},
        }, "required": ["workspace"]},
        output_schema=_out({"items": {"type": "array", "items": _WS_ITEM}, "next_cursor": _NULLABLE_STR}),
        annotations=_ann(True, False, True),
        handler=list_workspace_items,
    ),
    Tool(
        name="add_to_workspace",
        title="Add a document to a workspace",
        description=("File one of the user's own documents into a workspace (and optionally a folder). "
                     "It stays the same document with the same link; its access only changes when "
                     "`access` is given ('workspace' = members only). Returns its canonical link."),
        scope=WRITE,
        writes=True,
        input_schema={"type": "object", "properties": {
            "document": _DOC_REF, "workspace": _WORKSPACE_ARG,
            "folder": {**_FOLDER_ARG, "description": "Optional: an existing folder (path)."},
            "access": {"type": "string", "enum": ["link", "private", "workspace"]},
        }, "required": ["document", "workspace"]},
        output_schema=_out({**_URL_PROPS, "slug": {"type": "string"}, "workspace_id": {"type": "string"},
                            "folder": _NULLABLE_STR, "access": _ACCESS_OUT},
                           ["url", "markdrop_url", "slug", "workspace_id", "access"]),
        annotations=_ann(False, False, True),
        handler=add_to_workspace,
    ),
    Tool(
        name="remove_from_workspace",
        title="Remove a document from its workspace",
        description=("Take a document out of its workspace (its owner, or a workspace admin). It keeps "
                     "its markdrop.in link; a workspace-only document becomes private."),
        scope=WRITE,
        writes=True,
        input_schema={"type": "object", "properties": {"document": _DOC_REF}, "required": ["document"]},
        output_schema=_out({"slug": {"type": "string"}, "access_after": {"type": "string"},
                            "url": {"type": "string"}, "markdrop_url": {"type": "string"}}),
        annotations=_ann(False, False, True),
        handler=remove_from_workspace,
    ),
    Tool(
        name="create_folder",
        title="Create a folder",
        description=("Create a folder in a workspace by path ('guides/setup'), including any missing parent "
                     "folders; folders that already exist along the path are used as they are (matched by "
                     "name, case ignored, or address), and a path that's all there returns that folder "
                     "with existed: true (if_exists: \"error\" refuses instead). If the new "
                     "folder's address is already taken where it goes (a page, document, file or another "
                     "folder there has that slug), nothing is created and the error says what holds it — never "
                     "a silent '-2'. on_conflict: \"suffix\" takes the next free address instead. Members "
                     "can create folders; rename_folder, move_folder and delete_folder need an admin."),
        scope=WRITE,
        writes=True,
        input_schema={"type": "object", "properties": {
            "workspace": _WORKSPACE_ARG,
            "path": {"type": "string", "minLength": 1, "maxLength": 400,
                     "description": "Folder path, e.g. 'guides/setup'."},
            "on_conflict": _ON_CONFLICT_ARG,
            "if_exists": {"type": "string", "enum": ["return", "error"], "default": "return", "description": (
                "When the whole path is already there: \"return\" (default) answers with that folder and "
                "existed: true; \"error\" refuses. Either way nothing new is made.")},
        }, "required": ["workspace", "path"]},
        output_schema=_out({"workspace_id": {"type": "string"}, "folder_id": {"type": "string"},
                            "path": {"type": "string"}, "created": {"type": "array"},
                            "existed": {"type": "boolean", "description": "The folder was already there "
                                                                           "(nothing created)."},
                            "note": {"type": "string", "description": "Set when the address had to be "
                                                                      "suffixed (an item the user can't open has it)."}},
                           ["workspace_id", "folder_id", "path", "created"]),
        annotations=_ann(False, False, True),
        handler=create_folder,
    ),
    Tool(
        name="move_to_folder",
        title="Move a document to a folder",
        description=("Move a workspace document to another folder of the same workspace (omit folder for the root). "
                     "documents (a list, up to 100) moves many at once, like dragging a selection: all are checked "
                     "first and one that can't move (or a name clash in the folder) moves none of them."),
        scope=WRITE,
        writes=True,
        input_schema={"type": "object", "properties": {
            "document": _DOC_REF,
            "documents": {"type": "array", "items": _DOC_REF, "minItems": 1, "maxItems": MAX_MOVE,
                          "description": "Several items of one workspace at once (instead of document)."},
            "folder": {**_FOLDER_ARG, "description": "An existing folder (path); omit for the workspace root."},
        }},
        output_schema=_out({**_URL_PROPS, "slug": {"type": "string"}, "folder": _NULLABLE_STR,
                            "items": {"type": "array", "items": {"type": "object"},
                                      "description": "With documents: each moved item's url and slug."},
                            "moved": {"type": "integer"}},
                           ["folder"]),
        annotations=_ann(False, False, True),
        handler=move_to_folder,
    ),
]

# Pages (block editor, sub-pages, embeds, page images): app/mcp/page_tools.py.
from app.mcp.page_tools import PAGE_TOOLS  # noqa: E402  (it imports helpers from here)

TOOLS += PAGE_TOOLS
# Many page images at once (create_page_image_uploads, complete_page_image_uploads): app/mcp/upload_batch_tools.py.
from app.mcp.upload_batch_tools import UPLOAD_BATCH_TOOLS  # noqa: E402

TOOLS += UPLOAD_BATCH_TOOLS
# A page's version history: app/mcp/history_tools.py.
from app.mcp.history_tools import HISTORY_TOOLS  # noqa: E402

TOOLS += HISTORY_TOOLS

# Rename, move and delete folders: app/mcp/folder_tools.py.
from app.mcp.folder_tools import FOLDER_TOOLS  # noqa: E402

TOOLS += FOLDER_TOOLS
# Who can access a folder (get_folder_access, set_folder_access, share_folder): app/mcp/folder_access_tools.py.
from app.mcp.folder_access_tools import FOLDER_ACCESS_TOOLS  # noqa: E402

TOOLS += FOLDER_ACCESS_TOOLS

# A document's link (set_slug): app/mcp/slug_tools.py.
from app.mcp.slug_tools import SLUG_TOOLS  # noqa: E402

TOOLS += SLUG_TOOLS

# Notifications (mentions, sign-off requests, shares) and sharing with people: app/mcp/notify_tools.py.
from app.mcp.notify_tools import NOTIFY_TOOLS  # noqa: E402

TOOLS += NOTIFY_TOOLS

# Sign-off blocks in pages (list_signoffs, sign_off): app/mcp/signoff_tools.py.
from app.mcp.signoff_tools import SIGNOFF_TOOLS  # noqa: E402

TOOLS += SIGNOFF_TOOLS

# Typed page properties and folder databases: app/mcp/props_tools.py.
from app.mcp.props_tools import PROPS_TOOLS  # noqa: E402

TOOLS += PROPS_TOOLS

# Access requests (request edit access, the owner's list, approve / decline): app/mcp/access_request_tools.py.
from app.mcp.access_request_tools import ACCESS_REQUEST_TOOLS  # noqa: E402

TOOLS += ACCESS_REQUEST_TOOLS

# Analytics AI on the analytics home (analytics_story, ask_analytics, content_gaps): app/mcp/analytics_ai_tools.py.
from app.mcp.analytics_ai_tools import ANALYTICS_AI_TOOLS  # noqa: E402

TOOLS += ANALYTICS_AI_TOOLS
# Viewer analytics (get_document_viewers, get_view_timeline): app/mcp/viewer_tools.py.
from app.mcp.viewer_tools import VIEWER_TOOLS  # noqa: E402

TOOLS += VIEWER_TOOLS
# Meetings (import a call, list / read meetings, ask them): app/mcp/meeting_tools.py.
from app.mcp.meeting_tools import MEETING_TOOLS  # noqa: E402

TOOLS += MEETING_TOOLS
# Import past meetings in bulk: app/mcp/meeting_backfill_tools.py.
from app.mcp.meeting_backfill_tools import BACKFILL_TOOLS  # noqa: E402

TOOLS += BACKFILL_TOOLS
# Markdrop for Slack (slack_status, post_meeting_to_slack): app/mcp/slack_tools.py.
from app.mcp.slack_tools import SLACK_TOOLS  # noqa: E402

TOOLS += SLACK_TOOLS
# Team memory (list_team, get_person_profile, get_project_status): app/mcp/team_tools.py.
from app.mcp.team_tools import TEAM_TOOLS  # noqa: E402

TOOLS += TEAM_TOOLS
# Jira Cloud (jira_status, create_jira_issue, link_jira_issue, list_jira_issues, transition_jira_issue):
# app/mcp/jira_tools.py.
from app.mcp.jira_tools import JIRA_TOOLS  # noqa: E402

TOOLS += JIRA_TOOLS
# Jira inside pages (insert_jira, update_jira_issue, list_jira_transitions): app/mcp/jira_page_tools.py.
from app.mcp.jira_page_tools import JIRA_PAGE_TOOLS  # noqa: E402

TOOLS += JIRA_PAGE_TOOLS
# Zoom (zoom_status, import_zoom_meetings): app/mcp/zoom_tools.py.
from app.mcp.zoom_tools import ZOOM_TOOLS  # noqa: E402

TOOLS += ZOOM_TOOLS
# HubSpot (hubspot_status, hubspot_match, log_to_hubspot, hubspot_tasks): app/mcp/hubspot_tools.py.
from app.mcp.hubspot_tools import HUBSPOT_TOOLS  # noqa: E402

TOOLS += HUBSPOT_TOOLS
# Running a workspace and auditing access (get_workspace, update_workspace, invite_to_workspace,
# update_workspace_member, get_document_access): app/mcp/workspace_admin_tools.py.
from app.mcp.workspace_admin_tools import WORKSPACE_ADMIN_TOOLS  # noqa: E402

TOOLS += WORKSPACE_ADMIN_TOOLS

# Import from Notion (import_notion, get_notion_import): app/mcp/notion_tools.py.
from app.mcp.notion_tools import NOTION_TOOLS  # noqa: E402

TOOLS += NOTION_TOOLS

# Comments (Track A core; Track B review/AI; Track C insights): app/mcp/comment_tools.py and friends.
from app.mcp.comment_tools import COMMENT_TOOLS  # noqa: E402
from app.mcp.comment_review_tools import REVIEW_TOOLS  # noqa: E402
from app.mcp.comment_insights_tools import INSIGHTS_TOOLS  # noqa: E402
from app.mcp.comment_notify_tools import COMMENT_NOTIFY_TOOLS  # noqa: E402

TOOLS += COMMENT_TOOLS
TOOLS += REVIEW_TOOLS
TOOLS += INSIGHTS_TOOLS
TOOLS += COMMENT_NOTIFY_TOOLS

# Every write tool takes an optional idempotency_key (mcp/protocol.py): a retry with the same key
# answers with the first call's result instead of writing twice.
IDEMPOTENCY_KEY = {
    "type": "string", "minLength": 8, "maxLength": 200,
    "description": ("Optional. A unique id for this change (a UUID). Retrying with the same key within "
                    "24 hours returns the first call's result instead of doing it again (no duplicate "
                    "pages, blocks or uploads after a timeout)."),
}
# Teams (list_teams, get_team, move_to_team, …; ``space`` on the cross-workspace readers): app/mcp/teams_tools.py.
from app.mcp.teams_tools import TEAMS_TOOLS, add_space  # noqa: E402

TOOLS += TEAMS_TOOLS
# Personal to-do pages (my_todos, team_todos, tick_todo, refresh_my_todos): app/mcp/todo_tools.py.
from app.mcp.todo_tools import TODO_TOOLS  # noqa: E402

TOOLS += TODO_TOOLS
# Team backlogs (team_backlog, update_backlog_item, refresh_team_backlog): app/mcp/backlog_tools.py.
from app.mcp.backlog_tools import BACKLOG_TOOLS  # noqa: E402

TOOLS += BACKLOG_TOOLS
# Customizable Home (get_dashboard, set_dashboard): app/mcp/dashboard_tools.py.
from app.mcp.dashboard_tools import DASHBOARD_TOOLS  # noqa: E402

TOOLS += DASHBOARD_TOOLS
# Ask's index (list_items, person_card, team_overview): app/mcp/index_tools.py.
from app.mcp.index_tools import INDEX_TOOLS  # noqa: E402

TOOLS += INDEX_TOOLS
# Creating, ending and handing over workspaces, invitation links, custom domains: app/mcp/workspace_setup_tools.py.
from app.mcp.workspace_setup_tools import WORKSPACE_SETUP_TOOLS  # noqa: E402

TOOLS += WORKSPACE_SETUP_TOOLS
# The user's own account (API tokens, connected apps, name and emails, Recent): app/mcp/account_tools.py.
from app.mcp.account_tools import ACCOUNT_TOOLS  # noqa: E402

TOOLS += ACCOUNT_TOOLS
# Backlinks, deleting a file version, managing saved page templates: app/mcp/content_extra_tools.py.
from app.mcp.content_extra_tools import CONTENT_EXTRA_TOOLS  # noqa: E402

TOOLS += CONTENT_EXTRA_TOOLS
add_space(TOOLS)

for _t in TOOLS:
    if _t.writes and isinstance(_t.input_schema.get("properties"), dict):
        _t.input_schema["properties"].setdefault("idempotency_key", IDEMPOTENCY_KEY)

BY_NAME: dict[str, Tool] = {t.name: t for t in TOOLS}
