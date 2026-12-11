"""/mcp transport and JSON-RPC: both protocol eras, header validation, origin
checks, auth challenges and scope enforcement."""

from __future__ import annotations

import base64
import unittest

from tests._mcp_env import RESOURCE, McpTestCase

MODERN = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
}


class Transport(McpTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        _, tokens = await self.connect()
        self.token = tokens["access_token"]

    async def modern(self, method: str, params: dict | None = None, *, headers: dict | None = None,
                     meta: dict | None = None):
        p = {**(params or {}), "_meta": meta if meta is not None else META}
        h = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
        if method == "tools/call":
            h["Mcp-Name"] = p.get("name", "")
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        return await self.rpc(self.token, method, p, headers=h)

    # ── auth ──

    async def test_unauthenticated_challenge(self):
        r = await self.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(r.status_code, 401)
        challenge = r.headers["www-authenticate"]
        self.assertTrue(challenge.startswith("Bearer "))
        self.assertIn('resource_metadata="https://api.markdrop.in/.well-known/oauth-protected-resource/mcp"', challenge)
        self.assertIn('scope="documents:read documents:write"', challenge)
        self.assertNotIn("error=", challenge)
        r = await self.rpc("mdat_bogus", "ping")
        self.assertEqual(r.status_code, 401)
        self.assertIn('error="invalid_token"', r.headers["www-authenticate"])

    async def test_read_only_token_cannot_write(self):
        _, tokens = await self.connect(scope="documents:read")
        r = await self.rpc(tokens["access_token"], "tools/call",
                           {"name": "publish_document", "arguments": {"markdown": "# hi"}}, id_=7)
        self.assertEqual(r.status_code, 403)
        self.assertIn('error="insufficient_scope"', r.headers["www-authenticate"])
        self.assertIn('scope="documents:write"', r.headers["www-authenticate"])
        self.assertEqual(r.json()["id"], 7)
        self.assertEqual(await self.db["documents"].count_documents({}), 0)
        r = await self.rpc(tokens["access_token"], "tools/call", {"name": "list_documents", "arguments": {}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["result"]["isError"])

    async def test_write_only_token_cannot_read(self):
        _, tokens = await self.connect(scope="documents:write")
        r = await self.rpc(tokens["access_token"], "tools/call", {"name": "list_documents", "arguments": {}})
        self.assertEqual(r.status_code, 403)
        self.assertIn('scope="documents:read"', r.headers["www-authenticate"])

    async def test_origin(self):
        r = await self.rpc(self.token, "ping", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        for ok in ("https://claude.ai", "https://chatgpt.com", "http://localhost:6274", "https://markdrop.in"):
            r = await self.rpc(self.token, "ping", headers={"Origin": ok})
            self.assertEqual(r.status_code, 200, ok)

    # ── handshake era ──

    async def test_initialize_negotiation(self):
        for asked, expected in (("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"),
                                ("2025-03-26", "2025-03-26"), ("2099-01-01", "2025-11-25"),
                                ("2026-07-28", "2025-11-25")):
            r = await self.rpc(self.token, "initialize", {
                "protocolVersion": asked, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("mcp-session-id", r.headers)
            self.assertEqual(r.headers["content-type"], "application/json")
            result = r.json()["result"]
            self.assertEqual(result["protocolVersion"], expected, asked)
            self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
            self.assertEqual(result["serverInfo"]["name"], "markdrop")
            self.assertEqual(result["serverInfo"]["title"], "Markdrop")
            self.assertIn("publish_document", result["instructions"])

    async def test_notifications_get_202(self):
        r = await self.http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                                 headers={"Authorization": f"Bearer {self.token}", "Mcp-Session-Id": "abc"})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.content, b"")

    async def test_get_and_delete_are_405(self):
        self.assertEqual((await self.http.get("/mcp")).status_code, 405)
        self.assertEqual((await self.http.delete("/mcp")).status_code, 405)

    async def test_tools_list(self):
        r = await self.rpc(self.token, "tools/list")
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
        self.assertEqual(set(tools), {
            "publish_document", "publish_page", "update_document", "get_document", "list_documents",
            "set_access", "delete_document", "restore_document", "list_trash", "get_document_stats", "get_document_analytics", "search", "fetch",
            # Analytics AI per document (services/analytics_ai_doc.py).
            "analyze_document_engagement",
            # Global search's AI mode (services/search_ai.py); Ask's live suggestions.
            "ask_documents", "ask_suggestions",
            # Analytics AI on the analytics home (services/analytics_ai_home.py).
            "analytics_story", "ask_analytics", "content_gaps",
            "list_shares", "get_share_status", "create_upload", "complete_upload", "get_upload_status",
            # Many uploads at once (create_uploads / complete_uploads; page images: app/mcp/upload_batch_tools.py).
            "create_uploads", "complete_uploads", "create_page_image_uploads", "complete_page_image_uploads",
            "get_file_info", "list_file_versions", "restore_file_version",
            # Who's viewing (live presence).
            "get_viewers", "set_presence",
            # Who viewed, and what each view did (services/doc_views.py).
            "get_document_viewers", "get_view_timeline", "get_analytics_settings", "set_analytics_settings",
            # Workspaces for agents (workspaces v2, P6).
            "list_workspaces", "list_folders", "list_workspace_items", "add_to_workspace",
            "remove_from_workspace", "create_folder", "move_to_folder", "list_workspace_members",
            # Rename, move and delete folders (app/mcp/folder_tools.py).
            "rename_folder", "move_folder", "move_folder_to_team", "delete_folder",
            # Pages (block editor, sub-pages, embeds, page images).
            "create_page", "get_page", "update_page", "append_blocks", "replace_section", "insert_embed",
            # Small edits: one block, one table row (services/page_blocks.py).
            "replace_block", "insert_after_block", "delete_block", "update_table_row",
            "list_page_templates", "list_subpages", "move_page", "upload_page_image", "set_page_properties",
            # Page AI (services/pages_ai.py).
            "translate_page", "summarize_page", "suggest_page_meta",
            # A page's version history.
            "list_page_versions", "get_page_version", "restore_page_version",
            "export_page",
            "save_page_as_template", "set_folder_default_template",
            "create_page_image_upload", "complete_page_image_upload", "copy_page_asset",
            # A document's link (old links redirect).
            "set_slug",
            "duplicate_page",
            # Notifications, and sharing with named people.
            "list_notifications", "mark_notifications_read", "share_with_people",
            # Comments (app/mcp/comment_tools.py).
            "list_comments", "get_thread", "add_comment", "reply_comment", "resolve_comment", "reopen_comment",
            "assign_thread", "react_comment", "set_comment_settings",
            "suggest_edit", "accept_suggestion", "summarize_discussion",
            # More comment tools: edit / delete a message, what's waiting on you, decide a suggestion, a thread
            # to Jira, your comment notifications.
            "edit_comment", "delete_comment", "list_waiting_on_me", "reject_suggestion", "withdraw_suggestion",
            "thread_to_jira", "get_comment_notifications", "set_comment_notifications",
            # Comment analytics (app/mcp/comment_insights_tools.py, Track C).
            "comment_insights",
            # Sign-off blocks in pages.
            "list_signoffs", "sign_off",
            # Typed page properties and folder table/board views.
            "set_folder_properties", "list_folder_pages",
            # Access requests (request edit access, the owner's list, approve / decline).
            "request_edit_access", "list_access_requests", "decide_access_request",
            # Meetings (import a call, list / read meetings, ask them, automatic import status).
            "import_meeting", "list_meetings", "get_meeting", "ask_meetings", "meetings_connection", "check_meetings_now",
            "import_meetings_bulk", "organize_meetings", "rename_meeting_speaker",
            # Meeting memory for writing (decisions, action items… related to a topic or a page).
            "meeting_context",
            # Markdrop for Slack: the connection, and posting a meeting to its channel.
            "slack_status", "post_meeting_to_slack",
            # Team memory: who is doing what (the board, a person, a project).
            "list_team", "get_person_profile", "get_project_status",
            # Jira Cloud: the connection, issues from items (draft / create / link), listing, moving.
            "jira_status", "create_jira_issue", "link_jira_issue", "list_jira_issues", "transition_jira_issue",
            # Jira inside pages (mcp/jira_page_tools.py).
            "insert_jira", "update_jira_issue", "list_jira_transitions",
            # Team: your own status, focus note and lines; groups and the weekly summary (admins).
            "set_my_status", "set_focus_note", "hide_team_line", "correct_team_line", "mark_team_item_done",
            "list_team_groups", "save_team_group", "delete_team_group", "send_weekly_summary_now",
            # Teams inside a workspace (mcp/teams_tools.py).
            "list_teams", "get_team", "get_team_brief", "list_projects", "create_team", "update_team",
            "add_team_members", "remove_team_members", "move_to_team", "share_to_team", "edit_team_brief",
            "create_project", "route_meeting", "list_favorites", "set_favorite", "my_todos", "team_todos", "tick_todo", "refresh_my_todos",
            # Team backlogs (mcp/backlog_tools.py).
            "team_backlog", "update_backlog_item", "set_backlog_priorities", "refresh_team_backlog", "get_dashboard", "set_dashboard",
            # Zoom (mcp/zoom_tools.py).
            "zoom_status", "import_zoom_meetings", "zoom_review",
            # Import from Notion (mcp/notion_tools.py).
            "import_notion", "get_notion_import", "notion_status", "notion_sync",
            # HubSpot (mcp/hubspot_tools.py).
            "hubspot_status", "hubspot_match", "log_to_hubspot", "hubspot_tasks",
            "hubspot_suggestions", "hubspot_account", "hubspot_pipeline", "hubspot_notifications",
            "hubspot_list_deals", "hubspot_deal_folder", "hubspot_sync_deals",
            # Folder access (mcp/folder_access_tools.py).
            "get_folder_access", "set_folder_access", "share_folder",
            # Running a workspace and auditing access (mcp/workspace_admin_tools.py); meetings and teams admin.
            "get_workspace", "update_workspace", "invite_to_workspace", "update_workspace_member", "get_document_access",
            "update_meeting", "delete_meeting", "update_project", "delete_team",
            # Workspace setup, invitation links and domains (mcp/workspace_setup_tools.py).
            "create_workspace", "delete_workspace", "transfer_workspace", "respond_to_invitation", "list_domains",
            "add_domain", "verify_domain", "set_primary_domain", "remove_domain", "set_workspace_home",
            # The account (mcp/account_tools.py) and content housekeeping (mcp/content_extra_tools.py).
            "list_api_tokens", "revoke_api_token", "list_connected_apps", "disconnect_app", "update_my_account",
            "list_recent", "list_backlinks", "delete_file_version", "update_page_template", "delete_page_template",
        # A video's captions (search and Ask read it by minute).
        "set_captions", "list_items", "person_card", "team_overview", "likely_done", "dismiss_likely_done",
        "what_changed", "who_knows"})
        for t in tools.values():
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertEqual(t["outputSchema"]["type"], "object")
            ann = t["annotations"]
            self.assertFalse(ann["openWorldHint"])
            self.assertEqual(set(ann), {"title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"})
        self.assertTrue(tools["delete_document"]["annotations"]["destructiveHint"])
        self.assertTrue(tools["delete_folder"]["annotations"]["destructiveHint"])
        self.assertTrue(tools["get_document"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["publish_document"]["annotations"]["readOnlyHint"])

    async def test_empty_lists_and_unknown_method(self):
        self.assertEqual((await self.rpc(self.token, "resources/list")).json()["result"], {"resources": []})
        self.assertEqual((await self.rpc(self.token, "prompts/list")).json()["result"], {"prompts": []})
        r = await self.rpc(self.token, "sampling/whatever")
        self.assertEqual(r.json()["error"]["code"], -32601)

    async def test_malformed(self):
        r = await self.http.post("/mcp", content=b"{nope", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], -32700)
        r = await self.http.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                                 headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(r.json()["error"]["code"], -32600)

    async def test_bad_version_header_on_handshake_request(self):
        r = await self.rpc(self.token, "tools/list", headers={"MCP-Protocol-Version": "1999-01-01"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], -32022)

    async def test_unknown_tool(self):
        r = await self.rpc(self.token, "tools/call", {"name": "nope", "arguments": {}})
        self.assertEqual(r.json()["error"]["code"], -32602)

    # ── envelope era ──

    async def test_discover(self):
        r = await self.modern("server/discover")
        self.assertEqual(r.status_code, 200, r.text)
        result = r.json()["result"]
        self.assertEqual(result["resultType"], "complete")
        self.assertIn(MODERN, result["supportedVersions"])
        self.assertIn("2025-11-25", result["supportedVersions"])
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "markdrop")
        self.assertIn("instructions", result)
        self.assertEqual((result["cacheScope"], result["ttlMs"]), ("public", 300000))

    async def test_modern_tools_list_and_call(self):
        r = await self.modern("tools/list")
        self.assertEqual(r.json()["result"]["resultType"], "complete")
        self.assertEqual(len(r.json()["result"]["tools"]), 224)
        r = await self.modern("tools/call", {"name": "list_documents", "arguments": {}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["result"]["resultType"], "complete")
        encoded = "=?base64?" + base64.b64encode(b"list_documents").decode() + "?="
        r = await self.modern("tools/call", {"name": "list_documents", "arguments": {}},
                              headers={"Mcp-Name": encoded})
        self.assertEqual(r.status_code, 200, r.text)

    async def test_header_mismatches(self):
        cases = [
            ("tools/list", {}, {"MCP-Protocol-Version": None}),
            ("tools/list", {}, {"MCP-Protocol-Version": "2025-11-25"}),
            ("tools/list", {}, {"Mcp-Method": "tools/call"}),
            ("tools/list", {}, {"Mcp-Method": None}),
            ("tools/call", {"name": "list_documents", "arguments": {}}, {"Mcp-Name": "search"}),
            ("tools/call", {"name": "list_documents", "arguments": {}}, {"Mcp-Name": None}),
            ("tools/call", {"name": "list_documents", "arguments": {}}, {"Mcp-Name": "=?base64?!!!?="}),
        ]
        for method, params, headers in cases:
            r = await self.modern(method, params, headers=headers)
            self.assertEqual(r.status_code, 400, (method, headers))
            self.assertEqual(r.json()["error"]["code"], -32020, (method, headers))

    async def test_unsupported_modern_version(self):
        meta = {**META, "io.modelcontextprotocol/protocolVersion": "2030-01-01"}
        r = await self.modern("tools/list", meta=meta, headers={"MCP-Protocol-Version": "2030-01-01"})
        self.assertEqual(r.status_code, 400)
        err = r.json()["error"]
        self.assertEqual(err["code"], -32022)
        self.assertEqual(err["data"]["requested"], "2030-01-01")
        self.assertIn(MODERN, err["data"]["supported"])

    async def test_modern_unknown_method_is_404(self):
        r = await self.modern("nope/nothing")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], -32601)

    async def test_modern_missing_capabilities(self):
        meta = {"io.modelcontextprotocol/protocolVersion": MODERN}
        r = await self.modern("tools/list", meta=meta)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], -32602)

    async def test_modern_notification_202(self):
        r = await self.http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/cancelled",
                                               "params": {"_meta": META}},
                                 headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(r.status_code, 202)

    async def test_resource_constant(self):
        self.assertEqual(RESOURCE, "https://api.markdrop.in/mcp")


if __name__ == "__main__":
    unittest.main()
