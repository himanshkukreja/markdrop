"""MCP tools that close the second round of gaps with the website (.work/mcp-gap/GAPS.md): the same rules as
the REST routes, through the JSON-RPC layer with real OAuth tokens (read vs write scope).

Workspaces: create_workspace, delete_workspace (owner, confirm + name), transfer_workspace (owner, confirm),
respond_to_invitation (preview / accept only by the invited address / decline). Domains: list_domains (DNS
records only for admins), add_domain, verify_domain, set_primary_domain, remove_domain (admins; confirm).
Account: list_api_tokens (never a secret), revoke_api_token, list_connected_apps, disconnect_app,
update_my_account, list_recent. Home: set_workspace_home (admins). Content: list_backlinks (only readable
pages), update_page_template / delete_page_template (whoever may manage it), delete_file_version (files env).
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from unittest import mock

from bson import ObjectId

from tests._access_env import AccessWorld
from tests._files_env import FilesTestCase, sha
from app.mcp import schema
from app.mcp import tools as mcp_tools
from app.services import domain as domain_service

NEW = ("create_workspace", "delete_workspace", "transfer_workspace", "respond_to_invitation", "list_domains",
       "add_domain", "verify_domain", "set_primary_domain", "remove_domain", "list_api_tokens", "revoke_api_token",
       "list_connected_apps", "disconnect_app", "update_my_account", "list_recent", "list_backlinks",
       "delete_file_version", "update_page_template", "delete_page_template", "set_workspace_home")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _Calls:
    async def call(self, who: str, name: str, args: dict, *, write: bool = True) -> dict:
        status, res = await self.mcp_call(await self.mcp_token(who, write=write), name, args)
        self.assertEqual(status, 200)
        return res

    def ok(self, res: dict, name: str | None = None) -> dict:
        self.assertFalse(res.get("isError"), res)
        sc = res["structuredContent"]
        if name:
            self.assertIsNone(schema.validate(mcp_tools.BY_NAME[name].output_schema, sc), name)
        return sc

    def refused(self, res: dict, text: str) -> None:
        self.assertTrue(res.get("isError"), res)
        self.assertIn(text, res["content"][0]["text"])

    async def read_only_403(self, who: str, name: str, args: dict) -> None:
        status, _ = await self.mcp_call(await self.mcp_token(who, write=False), name, args)
        self.assertEqual(status, 403, name)


class Catalogue(_Calls, AccessWorld):
    def test_new_tools_registered_with_scopes(self):
        by = mcp_tools.BY_NAME
        self.assertEqual(len(mcp_tools.TOOLS), 224)
        for n in NEW:
            self.assertIn(n, by)
        reads = {"list_domains", "list_api_tokens", "list_connected_apps", "list_recent", "list_backlinks"}
        for n in NEW:
            self.assertEqual(by[n].scope, "documents:read" if n in reads else "documents:write", n)
            self.assertEqual(by[n].writes, n not in reads, n)
        # Destructive ones say so and need confirm: true.
        for n in ("delete_workspace", "transfer_workspace", "remove_domain", "revoke_api_token", "disconnect_app",
                  "delete_file_version", "delete_page_template"):
            self.assertTrue(by[n].annotations["destructiveHint"], n)
            self.assertIn("confirm", by[n].input_schema["required"], n)


class Workspaces(_Calls, AccessWorld):
    async def test_create_workspace(self):
        await self.read_only_403("stranger", "create_workspace", {"name": "New Co"})
        self.refused(await self.call("stranger", "create_workspace", {"name": "   "}), "name")
        sc = self.ok(await self.call("stranger", "create_workspace", {"name": "New Co"}), "create_workspace")
        self.assertEqual((sc["name"], sc["your_role"]), ("New Co", "owner"))
        m = await self.db["memberships"].find_one({"workspace_id": sc["workspace_id"], "user_id": self.uid["stranger"]})
        self.assertEqual(m["role"], "owner")
        with mock.patch("app.services.workspace.MAX_WORKSPACES_PER_USER", 1):
            self.refused(await self.call("stranger", "create_workspace", {"name": "Second"}), "at most 1")

    async def test_delete_workspace_owner_only_with_confirm_and_name(self):
        W = self.ws["W1"]
        self.refused(await self.call("wa", "delete_workspace", {"workspace": W, "confirm": True, "confirm_name": "Acme"}),
                     "Only the workspace owner")
        self.refused(await self.call("wo", "delete_workspace", {"workspace": W, "confirm": False, "confirm_name": "Acme"}),
                     "confirm: true")
        self.refused(await self.call("wo", "delete_workspace", {"workspace": W, "confirm": True, "confirm_name": "Acme Inc"}),
                     "name")
        self.assertIsNotNone(await self.db["workspaces"].find_one({"_id": ObjectId(W)}))
        d = await self.mkdoc("W", owner="owner")
        sc = self.ok(await self.call("wo", "delete_workspace", {"workspace": W, "confirm": True, "confirm_name": "Acme"}),
                     "delete_workspace")
        self.assertTrue(sc["deleted"])
        self.assertIsNone(await self.db["workspaces"].find_one({"_id": ObjectId(W)}))
        # Documents are released to their owners, never deleted.
        self.assertIsNotNone(await self.doc(d["slug"]))

    async def test_transfer_workspace(self):
        W = self.ws["W1"]
        self.refused(await self.call("wa", "transfer_workspace", {"workspace": W, "person": self.email["wm"], "confirm": True}),
                     "Only the workspace owner")
        self.refused(await self.call("wo", "transfer_workspace", {"workspace": W, "person": self.email["wm"], "confirm": False}),
                     "confirm: true")
        self.refused(await self.call("wo", "transfer_workspace", {"workspace": W, "person": "nobody@x.test", "confirm": True}),
                     "No member")
        sc = self.ok(await self.call("wo", "transfer_workspace", {"workspace": W, "person": self.email["wm"], "confirm": True}),
                     "transfer_workspace")
        self.assertEqual(sc["owner"]["id"], self.uid["wm"])
        ws = await self.db["workspaces"].find_one({"_id": ObjectId(W)})
        self.assertEqual(ws["owner_id"], self.uid["wm"])
        old = await self.db["memberships"].find_one({"workspace_id": W, "user_id": self.uid["wo"]})
        self.assertEqual(old["role"], "admin")

    async def _invite(self, email: str) -> str:
        from app.services import invitation as invite_service

        token = secrets.token_urlsafe(32)
        await self.db["invitations"].insert_one({
            "workspace_id": self.ws["W1"], "email": email, "role": "member", "status": "pending",
            "token_hash": invite_service._hash(token), "invited_by_name": "WO",
            "created_at": _now(), "expires_at": _now() + timedelta(days=7)})
        return token

    async def test_respond_to_invitation(self):
        token = await self._invite(self.email["invitee"])
        link = f"https://markdrop.in/invite/{token}"
        sc = self.ok(await self.call("invitee", "respond_to_invitation", {"invitation": link}), "respond_to_invitation")
        self.assertEqual((sc["workspace_name"], sc["status"], sc["email_matches"]), ("Acme", "pending", True))
        # Only the invited address accepts (the service's rule).
        self.refused(await self.call("stranger", "respond_to_invitation", {"invitation": link, "action": "accept"}),
                     "was sent to")
        self.refused(await self.call("invitee", "respond_to_invitation", {"invitation": "https://markdrop.in/invite/nope-nope-1"}),
                     "isn't valid")
        sc = self.ok(await self.call("invitee", "respond_to_invitation", {"invitation": link, "action": "accept"}),
                     "respond_to_invitation")
        self.assertEqual((sc["workspace_id"], sc["role"]), (self.ws["W1"], "member"))
        self.assertIsNotNone(await self.db["memberships"].find_one({"workspace_id": self.ws["W1"],
                                                                    "user_id": self.uid["invitee"]}))
        # Declining another one: the token is enough, like the website.
        t2 = await self._invite("someone@example.com")
        sc = self.ok(await self.call("stranger", "respond_to_invitation", {"invitation": t2, "action": "decline"}))
        self.assertEqual(sc["status"], "declined")
        self.assertEqual((await self.db["invitations"].find_one({"email": "someone@example.com"}))["status"], "declined")


class Domains(_Calls, AccessWorld):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.txt: dict[str, str] = {}

        async def detach(host):
            return True

        async def attach(host):
            return True, None

        for p in (mock.patch.object(domain_service, "check_txt",
                                    lambda host, token: (self.txt.get(host, "missing"), None if self.txt.get(host) == "ok" else "txt missing")),
                  mock.patch.object(domain_service, "check_routing", lambda host: ("ok", None)),
                  mock.patch.object(domain_service, "detach_from_hosting", detach),
                  mock.patch.object(domain_service, "_vercel_attach", attach)):
            p.start()
            self.addCleanup(p.stop)

    async def test_domains_lifecycle(self):
        W = self.ws["W1"]
        sc = self.ok(await self.call("wm", "list_domains", {"workspace": W}, write=False), "list_domains")
        self.assertFalse(sc["can_manage"])
        self.assertEqual([d["host"] for d in sc["domains"]], ["docs.acme.test"])
        self.assertIsNone(sc["domains"][0]["dns_records"])  # no verification token for members
        self.refused(await self.call("wm", "add_domain", {"workspace": W, "host": "help.acme.test"}), "admins and owner")
        sc = self.ok(await self.call("wa", "add_domain", {"workspace": W, "host": "help.acme.test"}), "add_domain")
        recs = sc["domain"]["dns_records"]
        self.assertIn("TXT", {r["type"] for r in recs})
        self.assertEqual(sc["domain"]["status"], "pending")
        sc = self.ok(await self.call("wa", "verify_domain", {"workspace": W, "domain": "help.acme.test"}), "verify_domain")
        self.assertNotEqual(sc["domain"]["status"], "verified")
        self.txt["help.acme.test"] = "ok"
        sc = self.ok(await self.call("wa", "verify_domain", {"workspace": W, "domain": "help.acme.test"}), "verify_domain")
        self.assertEqual(sc["domain"]["status"], "verified")
        self.refused(await self.call("wm", "set_primary_domain", {"workspace": W, "domain": "help.acme.test"}),
                     "admins and owner")
        sc = self.ok(await self.call("wa", "set_primary_domain", {"workspace": W, "domain": "help.acme.test"}),
                     "set_primary_domain")
        self.assertEqual(sc["primary"], "help.acme.test")
        self.refused(await self.call("wa", "remove_domain", {"workspace": W, "domain": "help.acme.test", "confirm": False}),
                     "confirm: true")
        self.refused(await self.call("wa", "remove_domain", {"workspace": W, "domain": "nope.acme.test", "confirm": True}),
                     "no domain")
        sc = self.ok(await self.call("wa", "remove_domain", {"workspace": W, "domain": "help.acme.test", "confirm": True}),
                     "remove_domain")
        self.assertEqual(sc["removed"], "help.acme.test")
        self.assertIsNone(await self.db["domains"].find_one({"host": "help.acme.test"}))


class Account(_Calls, AccessWorld):
    async def test_api_tokens_list_and_revoke(self):
        from app.services import api_token

        raw, _rec = await api_token.create_token(self.db, self.uid["wm"], "laptop script")
        res = await self.call("wm", "list_api_tokens", {}, write=False)
        sc = self.ok(res, "list_api_tokens")
        self.assertEqual([t["name"] for t in sc["tokens"]], ["laptop script"])
        self.assertNotIn(raw, json.dumps(res))  # never the secret
        self.refused(await self.call("wa", "revoke_api_token", {"token": "laptop script", "confirm": True}), "No API token")
        self.refused(await self.call("wm", "revoke_api_token", {"token": "laptop script", "confirm": False}), "confirm: true")
        await self.read_only_403("wm", "revoke_api_token", {"token": "laptop script", "confirm": True})
        sc = self.ok(await self.call("wm", "revoke_api_token", {"token": "laptop script", "confirm": True}), "revoke_api_token")
        self.assertTrue(sc["revoked"])
        self.assertEqual(await api_token.list_tokens(self.db, self.uid["wm"]), [])

    async def test_connected_apps(self):
        await self.mcp_token("wm")
        for cid, name in (("test-client", "Test client"), ("other-app", "Other App")):
            await self.db["oauth_grants"].update_one(
                {"user_id": self.uid["wm"], "client_id": cid},
                {"$set": {"client_name": name, "scopes": ["documents:read"], "created_at": _now()}}, upsert=True)
        sc = self.ok(await self.call("wm", "list_connected_apps", {}, write=False), "list_connected_apps")
        self.assertEqual({a["name"]: a["this_app"] for a in sc["apps"]}, {"Test client": True, "Other App": False})
        self.refused(await self.call("wm", "disconnect_app", {"app": "Nope", "confirm": True}), "No connected app")
        self.refused(await self.call("wm", "disconnect_app", {"app": "Other App", "confirm": False}), "confirm: true")
        sc = self.ok(await self.call("wm", "disconnect_app", {"app": "Other App", "confirm": True}), "disconnect_app")
        self.assertEqual((sc["client_id"], sc["this_app"]), ("other-app", False))
        self.assertIsNone(await self.db["oauth_grants"].find_one({"client_id": "other-app"}))

    async def test_update_my_account(self):
        await self.read_only_403("wm", "update_my_account", {"name": "Wendy"})
        self.refused(await self.call("wm", "update_my_account", {}), "Nothing to change")
        sc = self.ok(await self.call("wm", "update_my_account", {"name": "Wendy M", "analytics_digest": "off",
                                                                 "signoff_emails": "daily"}), "update_my_account")
        self.assertEqual((sc["name"], sc["analytics_digest"], sc["signoff_emails"]), ("Wendy M", "off", "daily"))
        row = await self.db["users"].find_one({"_id": ObjectId(self.uid["wm"])})
        self.assertEqual((row["name"], row["analytics_digest"]), ("Wendy M", "off"))
        # Only their own account: someone else's row is untouched.
        self.assertEqual((await self.db["users"].find_one({"_id": ObjectId(self.uid["wa"])}))["name"], "WA")

    async def test_list_recent_only_what_they_can_open(self):
        mine = await self.mkdoc("W", owner="owner")
        private = await self.mkdoc("P", owner="owner", grants=False)
        for d in (mine, private):
            await self.db["recent_views"].insert_one({"user_id": self.uid["wm"], "doc_id": str(d["_id"]),
                                                      "viewed_at": _now()})
        sc = self.ok(await self.call("wm", "list_recent", {}, write=False), "list_recent")
        self.assertEqual([i["slug"] for i in sc["items"]], [mine["slug"]])
        sc = self.ok(await self.call("stranger", "list_recent", {}, write=False))
        self.assertEqual(sc["items"], [])


class HomeAndContent(_Calls, AccessWorld):
    async def test_set_workspace_home_admins_only(self):
        W = self.ws["W1"]
        self.refused(await self.call("wm", "set_workspace_home", {"workspace": W, "preset": "writer"}), "admins")
        sc = self.ok(await self.call("wa", "set_workspace_home", {"workspace": W, "preset": "writer"}), "set_workspace_home")
        self.assertTrue(sc["has_workspace_default"])
        self.assertTrue(sc["main"] or sc["side"])
        got = self.ok(await self.call("wm", "get_dashboard", {"workspace": W}, write=False))
        self.assertEqual(got["source"], "workspace")
        sc = self.ok(await self.call("wa", "set_workspace_home", {"workspace": W, "clear": True}))
        self.assertFalse(sc["has_workspace_default"])

    async def test_list_backlinks_only_readable(self):
        target = await self.mkdoc("W", owner="owner")
        seen = await self.mkdoc("W", owner="owner")
        hidden = await self.mkdoc("P", owner="owner", grants=False)
        for src in (seen, hidden):
            await self.db["page_links"].insert_one({"from_doc": str(src["_id"]), "to_slug": target["slug"], "kind": "link"})
        sc = self.ok(await self.call("wm", "list_backlinks", {"document": target["slug"]}, write=False), "list_backlinks")
        self.assertEqual([b["slug"] for b in sc["backlinks"]], [seen["slug"]])
        sc = self.ok(await self.call("owner", "list_backlinks", {"document": target["slug"]}, write=False))
        self.assertEqual({b["slug"] for b in sc["backlinks"]}, {seen["slug"], hidden["slug"]})
        self.assertTrue((await self.call("stranger", "list_backlinks", {"document": hidden["slug"]}, write=False))["isError"])

    async def test_page_templates_update_and_delete(self):
        page = self.ok(await self.call("wm", "create_page", {"title": "Weekly", "content": "# Weekly\n\nNotes"}))
        t = self.ok(await self.call("wm", "save_page_as_template", {"document": page["slug"], "name": "Weekly notes",
                                                                    "scope": "personal"}))
        tid = t["id"]
        self.refused(await self.call("wa", "update_page_template", {"template": tid, "name": "Mine now"}), "not found")
        self.refused(await self.call("wm", "update_page_template", {"template": tid}), "Nothing to change")
        sc = self.ok(await self.call("wm", "update_page_template", {"template": tid, "name": "Weekly sync",
                                                                    "description": "For Mondays"}), "update_page_template")
        self.assertEqual((sc["name"], sc["description"]), ("Weekly sync", "For Mondays"))
        self.refused(await self.call("wa", "delete_page_template", {"template": tid, "confirm": True}), "not found")
        self.refused(await self.call("wm", "delete_page_template", {"template": tid, "confirm": False}), "confirm: true")
        sc = self.ok(await self.call("wm", "delete_page_template", {"template": tid, "confirm": True}), "delete_page_template")
        self.assertTrue(sc["deleted"])
        self.assertIsNone(await self.db["documents"].find_one({"_id": ObjectId(tid)}))
        self.assertIsNotNone(await self.doc(page["slug"]))  # the page it came from stays


class FileVersions(FilesTestCase):
    """delete_file_version through the handler (the files env has real uploads and versions)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from app.services import user as user_service

        user = await user_service.get_user_by_id(self.db, self.user_id)
        other = await user_service.get_user_by_id(self.db, self.other_id)
        self.ctx = mcp_tools.Context(db=self.db, user=user, client_id="c", scopes=["documents:read", "documents:write"])
        self.other_ctx = mcp_tools.Context(db=self.db, user=other, client_id="c", scopes=["documents:read", "documents:write"])

    async def tool(self, name: str, ctx=None, **args):
        t = mcp_tools.BY_NAME[name]
        problem = schema.validate(t.input_schema, args)
        if problem:
            raise mcp_tools.ToolError(problem)
        return await t.handler(ctx or self.ctx, args)

    async def err(self, name: str, ctx=None, **args) -> str:
        with self.assertRaises(mcp_tools.ToolError) as cm:
            await self.tool(name, ctx, **args)
        return str(cm.exception)

    async def upload(self, data: bytes, **extra) -> dict:
        _t, out = await self.tool("create_upload", file_name="demo.mp4", size_bytes=len(data), content_type="video/mp4",
                                  sha256=sha(data), **extra)
        parts = await self.send_parts(out["upload_id"], data)
        _t, res = await self.tool("complete_upload", upload_id=out["upload_id"], parts=parts)
        return res

    async def test_delete_file_version(self):
        slug = (await self.upload(b"one" * 500))["slug"]
        await self.upload(b"two" * 500, target_slug=slug)
        self.assertIn("only", (await self.err("delete_file_version", ctx=self.other_ctx, document=slug, version=1,
                                              confirm=True)).lower())
        self.assertIn("confirm: true", await self.err("delete_file_version", document=slug, version=1, confirm=False))
        self.assertIn("current", await self.err("delete_file_version", document=slug, version=2, confirm=True))
        _t, out = await self.tool("delete_file_version", document=slug, version=1, confirm=True)
        self.assertIsNone(schema.validate(mcp_tools.BY_NAME["delete_file_version"].output_schema, out))
        self.assertEqual(out["deleted_version"], 1)
        _t, vs = await self.tool("list_file_versions", document=slug)
        self.assertEqual([v["version"] for v in vs["versions"]], [2])
