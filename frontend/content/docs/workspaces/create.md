---
title: Create a workspace
description: A workspace holds your team, folders, domains and branding. Create one, add files and invite people.
updated: 2026-11-02
keywords: [workspace, team, organization, new workspace]
---

A workspace is a shared home for a team's documents and files. It holds the people you invite, the folders you file things into, your own domains like `docs.acme.com`, and your logo and colours.

Documents you publish outside a workspace keep working exactly as they do now. Nothing moves into a workspace until you put it there.

::video{id="series-06-workspaces-and-domains" title="A shared library for your team, on your own domain" duration="1:16"}

:::note[Before you start]
You need a Markdrop account. You can own up to 10 workspaces, and be a member of others that people invite you to.
:::

## Create it

::::steps
### Open New workspace
Open the workspace menu at the top of the sidebar (your workspace's name) and choose **New workspace**. It takes you to [Settings › Workspaces](https://markdrop.in/settings/workspaces); choose the **New workspace** button there.

### Name it
Type a **Name**, like `Acme`, and choose **Create workspace**. Names can be up to 80 characters, and you can change the name later.

::clip{src="/docs-assets/workspaces/create/new-workspace" alt="Choosing New workspace in the workspace menu at the top of the sidebar, then the New workspace button on Settings › Workspaces, typing Acme Labs and choosing Create workspace; the new workspace opens with its Get set up checklist."}

### Follow Get set up
The new workspace opens with a **Get set up** checklist for admins: name your workspace, invite your team, add your first file, and (optional) use your own domain. Each step ticks itself off when it's done. Choose **Hide this checklist** to hide it; it stays hidden on that device. It shows only while the workspace is new (its first 14 days, with fewer than 3 items) and until the first three steps are done.

![A new workspace's Get set up checklist at 1 of 4 done: Name your workspace ticked, Invite your team with Invite, Add your first file with Upload, and Use your own domain with Set up, beside the Drop files here area.](/docs-assets/workspaces/create/get-set-up.webp)
::::

You are the workspace's **Owner**. Only the owner can delete it.

## Add things to it

Open the workspace and choose **New**:

![The Acme workspace with the New menu open: New document, Upload, New folder and Add existing…](/docs-assets/workspaces/create/workspace-new-menu.webp)

| Choice | What it does |
| --- | --- |
| **New document** | Write Markdown straight into the workspace or the folder you're in. |
| **Upload** | Add videos, PDFs, pages and documents. You can also drop files onto the workspace. |
| **New folder** | Make a folder here. See [Folders](/workspaces/folders). |
| **Add existing…** | File something you already published. |

When you add existing items, you choose **Who can open them**:

- **Keep as they are**: each item keeps its own setting. An item open to "Only people added" stays that way, even inside the workspace.
- **Acme team** (your workspace's name): anyone in the workspace can open them after signing in. Nobody else can, link or not.

New items start with the workspace's default. You set that with [Privacy](/workspaces/privacy).

## Invite your team

Admins invite people. Choose **Share** at the top of the workspace, or open the workspace's settings and choose **Invite people** on the **People** tab. See [Members and roles](/workspaces/members-and-roles).

## Leave or delete a workspace

Both live in the workspace's settings, on the **Advanced** tab.

- **Leave workspace** is for everyone except the owner, who doesn't see it. Choose **Leave Acme…** (with your workspace's name) and confirm. You lose access right away. Files you added stay in the workspace, and you still own them. To come back, an admin has to invite you again.
- **Delete workspace** is for the owner only. Choose **Delete Acme…** and type the workspace's name to confirm.

Deleting a workspace removes its members, folders and domains. It doesn't delete anyone's files: each file goes back to the person who owns it, with the same link and analytics. Anything that was open to the team becomes "Only people added", and your domain stops serving.

:::warning
Deleting a workspace can't be undone. If you only want to stop serving your domain for a while, detach the domain instead. See [Put your workspace on your own domain](/workspaces/custom-domain#take-a-domain-off-the-air).
:::

## From your AI assistant

With the [hosted MCP server](/ai/hosted-mcp), an AI app can do this for you: `create_workspace` creates one, `respond_to_invitation` opens, accepts or declines an invitation link, and the owner can `delete_workspace` or `transfer_workspace`. Deleting and transferring only happen after the app asks you and calls again with `confirm: true`; deleting also needs the workspace's exact name. See [MCP tools](/ai/tools#workspaces-and-folders).

## Next steps

::::cards
:::card[Invite people]{href="/workspaces/members-and-roles" icon="user"}
Choose who can view, who can edit, and who runs the workspace.
:::
:::card[Choose who can open things]{href="/workspaces/privacy" icon="lock"}
Pick Open, Team or Locked for the whole workspace.
:::
:::card[Use your own domain]{href="/workspaces/custom-domain" icon="globe"}
Serve the workspace from an address like docs.acme.com.
:::
::::
