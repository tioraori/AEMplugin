# Testing the AEM push

The Export tab pushes approved frames into an AEM DAM folder through the AEM connector (Adobe's AEM
Content MCP server), signed in with your own Adobe ID. There are two ways to test it:

1. **Automated test.** Fast, offline, and safe to run any time.
2. **Real test in Figma.** This writes to AEM, so use a test folder.

## 1. Automated test (no Figma or AEM needed)

```bash
python3 tests/test_aem_push.py
```

It needs Flask, like `export_tool.py` does. It runs the real `export_tool.py` and `aem_mcp.py` code
against fake Adobe sign-in, AEM connector and Figma servers. It works in a temporary home folder, so your
`~/Desktop/Figma Exports` and `~/.breakpoint_export_config.json` are never touched, and nothing reaches
Adobe, AEM or Figma.

It checks:

- web pages and other machines can't call the export tool, including `/serve-file`
- sign-in works: PKCE, the app registration, the browser callback, token refresh, and sign-out
  revoking both tokens
- the app registration on disk holds no tokens and is readable only by you (mode 0600)
- folders outside `country/uk` or `teams`, hosts other than AEM authors, and bad Figma tokens are refused
- the check writes nothing to AEM, skips files already in the folder, and flags rounded corners,
  frames Figma can't render, and two files with the same AEM name
- the push imports only the new files, passes the PNG type and size, and gives an AEM link for each
- an import that answers with an HTML error but still lands counts as done
- only the search, import and import-status tools are ever called

It ends with `43/43 passed` and exits with code 1 if any check fails.

## 2. Real test in Figma

### Before you start

- **Adobe ID** with AEM author access in the `@volkswagengroup` org.
- **Network access** to Adobe's connector. This should print `401`, which means it's reachable and
  wants a sign-in. A timeout means the network or VPN is blocking it.
  ```bash
  curl -s -o /dev/null -w "%{http_code}\n" -X POST https://mcp.adobeaemcloud.com/adobe/mcp/content
  ```
- **Figma access token.** Go to Figma → Settings → Security → Personal access tokens. Tick only
  **File content: Read**, and give it a short expiry.
- **A test folder that already exists.** The connector can't create folders. Use the brain's verified
  test folder, which is on the **Production** author:
  `/content/dam/country/uk/en/sandbox/test-automation-aem-mcp-server/assets`. You can also use a Stage
  folder the Content team agrees to.

### Steps

1. Start the export tool:
   ```bash
   python3 export_tool.py
   ```
2. In Figma, run the plugin again (Plugins → Development → Breakpoint Formatter). `manifest.json`
   changed, so an already-open plugin window won't pick it up.
3. Send some frames to the tool: Formatter tab → **Send to Tool**, or Export tab →
   **From Figma selection**. Frames exported before this change don't record their Figma frame and
   show as "Not linked to a Figma frame", so send them again.
4. In the Export tab's **AEM** panel:
   1. Click **Sign in with Adobe ID** and finish the sign-in in the browser. The panel shows your email.
   2. Pick the environment. For the sandbox folder above, pick **Production** and check the orange
      warning appears.
   3. Type the folder.
   4. Paste the Figma token and click **Save**. If the panel asks for the file link, paste it from
      Share → Copy link.
   5. Tick one or two files, then click **Check approved for AEM**.
5. Read the list. Each file is **NEW**, **SKIP** (already in the folder) or **✗** with a reason. Nothing
   has been written to AEM yet.
6. Click **Push**. Each file gets a ✓ and links to its AEM page.

### What to check

- [ ] The files appear in AEM under the folder link. Processing can take about 15 minutes.
- [ ] The asset is a PNG at the same pixel size as the local export.
- [ ] Clicking **Check** again on the same files shows **SKIP**. Nothing is overwritten.
- [ ] A folder with capitals or spaces, or outside `country/uk` or `teams`, is flagged before you can
      check.
- [ ] **Sign out of AEM** works, and the next check asks you to sign in again.
- [ ] Nothing was published. Imports stay on author.

The plugin never deletes anything, so remove your test files in AEM Assets if you don't want them kept.

## If something goes wrong

| What you see | Why, and what to do |
| --- | --- |
| The plugin can't reach the tool, and the tool's console shows `[blocked] … from origin …` | The tool only answers the Figma plugin and its own page. If Figma sends a different origin, start the tool with `EXPORT_TOOL_ALLOWED_ORIGINS=<that origin>`, and tell the developer. |
| "Can't listen on http://localhost:8789" | Something else uses the sign-in port. Close it, or start the tool with `AEM_MCP_PORT=<free port>`. |
| "Adobe refused to register this tool" | The VW Adobe org may restrict MCP clients. Ask the Adobe admin, or contact aemcs-mcp-feedback@adobe.com. |
| "Figma rejected the access token" | The token is wrong or expired, or lacks **File content: Read**. Click **Forget** and save a new one. |
| The panel asks for the Figma file link | Figma didn't give the plugin the file key. Paste the link once; it's kept in the file. |
| "Not linked to a Figma frame" | The file was exported before this change, or wasn't exported from Figma. Send it from Figma again. |
| "This AEM connector version can't name the files" | Adobe changed the import tool's arguments. Nothing was imported. Tell the developer. |
| 401 or 403 after signing in | Your Adobe ID can't reach that environment or folder. Request the AEM product profile. |
| AEM shows **Process failed** on an asset | AEM's own processing after the upload failed, not the push. The original is stored. See Engineering Brain KB s36 §36.8. |

Once a real push works, record what worked in the Engineering Brain (KB s06 §6.11 asks for this), so
the next team knows.
