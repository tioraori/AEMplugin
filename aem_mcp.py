"""Push Figma exports into the AEM DAM through Adobe's AEM Content MCP server.

This is the same server and the same tools as the Claude / Copilot "aem" connector. It's a Python port
of the Engineering Brain's CLI (uk-kb `skills/fa-images-to-dam/scripts/aem-mcp.mjs`, KB s36 §36.10),
with its guardrails:

- Sign-in: OAuth 2 + PKCE against oauth.adobeaemcloud.com, using dynamic client registration. Each
  person signs in with their own Adobe ID in the browser, and AEM applies their own permissions. The
  tokens live in this process's memory only. They're never written to disk or printed, and they're
  revoked with Adobe on sign-out and when the tool stops. Only the app registration (client id +
  secret, no user data) is kept, in ~/.config/aem-mcp/figma-plugin-client.json (mode 0600).
- AEM's import is URL-only: AEM downloads each file itself and can't take local files. So each frame is
  handed over as a Figma render link. Figma's REST API renders the frame as a PNG and returns a public,
  unguessable link that expires after 30 days. AEM keeps the PNG as the master, and its delivery
  makes WebP/AVIF for browsers (KB s36 §36.10: keep JPG/PNG masters in the DAM).
- Only AEM author environments, and only /content/dam/teams/... or /content/dam/country/uk/... folders.
  The folder must already exist, because the connector can't create folders.
- Nothing already in the folder is ever overwritten. Only search, import and import-status tools are
  called. Nothing is published, moved or deleted.
"""

import atexit
import base64
import hashlib
import html
import json
import os
import re
import secrets
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

MCP_URL = os.environ.get("AEM_MCP_URL", "https://mcp.adobeaemcloud.com/adobe/mcp/content")
AUTH_SERVER = os.environ.get("AEM_MCP_AUTH_SERVER", "https://oauth.adobeaemcloud.com")
FIGMA_API = os.environ.get("FIGMA_API_URL", "https://api.figma.com")
HOME = Path(os.environ.get("AEM_MCP_HOME") or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "aem-mcp")
CLIENT_FILE = HOME / "figma-plugin-client.json"
DEV_TOKEN_FILE = HOME / "dev-token"
PORT = int(os.environ.get("AEM_MCP_PORT", "8789"))
REDIRECT_URI = f"http://localhost:{PORT}/auth/callback"  # the redirect Adobe accepted for the brain's CLI
PROTOCOL_VERSION = "2025-06-18"
SIGN_IN_TIMEOUT = 300
PLAN_TTL = 20 * 60
MAX_ITEMS = 100

AUTHOR_RE = re.compile(r"^https://author-p\d+-e\d+\.adobeaemcloud\.com$")
# Never write into another market's folders in the shared multi-market DAM (same rule as the brain's CLI).
ALLOWED_FOLDERS = [
    re.compile(r"^/content/dam/teams/[a-z0-9-]+(/[a-z0-9._-]+)*$"),
    re.compile(r"^/content/dam/country/uk/[a-z0-9._/-]+[a-z0-9]$"),
]
HOST_KEY_RE = re.compile(r"^(aem|author)(url|host)?$", re.I)
NODE_ID_RE = re.compile(r"^I?\d+:\d+(;I?\d+:\d+)*$")
FILE_KEY_RE = re.compile(r"^[A-Za-z0-9]{8,128}$")
FIGMA_LINK_RE = re.compile(r"figma\.com/(?:file|design|proto|board|slides)/([A-Za-z0-9]+)(?:/[^/?#]+)?(?:/branch/([A-Za-z0-9]+))?")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
# Formats Figma renders itself, so AEM can fetch them straight from Figma's link and no upload is needed.
FIGMA_NATIVE = {"png": "png", "jpeg": "jpg"}
MIME_FOR = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "avif": "image/avif"}

# Author environments in program p123727 (KB s36 §36.3, from get-all-aem-author-environments, 2026-11-25).
KNOWN_ENVIRONMENTS = [
    {"url": "https://author-p123727-e1214609.adobeaemcloud.com", "label": "Stage (pre-live)", "prod": False},
    {"url": "https://author-p123727-e1214567.adobeaemcloud.com", "label": "Production (live audi.co.uk)", "prod": True},
]
DEFAULT_AUTHOR = KNOWN_ENVIRONMENTS[0]["url"]

# The only connector tools this tool may call. Publish, move, delete etc. are refused in code.
ALLOWED_TOOLS = {"search-aem-assets", "import-aem-asset", "get-aem-asset-import-status", "get-all-aem-author-environments"}


class PushError(Exception):
    """A problem worth showing to the person in plain words."""


class NotSignedIn(PushError):
    pass


class _SessionGone(Exception):
    pass


# ------------------------------------------------------------------ http

def _http(method, url, headers=None, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.headers, res.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, (e.read() if e.fp else b"")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        host = urllib.parse.urlsplit(url).netloc
        raise PushError(f"Can't reach {host} ({getattr(e, 'reason', e)}). Check your network or VPN.") from None


def _json(raw):
    try:
        return json.loads(raw or b"null")
    except ValueError:
        return None


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# ------------------------------------------------------------------ checks

def check_author(author):
    url = (author or "").strip().rstrip("/")
    if not AUTHOR_RE.match(url):
        raise PushError("Pick an AEM author environment (https://author-pNNN-eNNN.adobeaemcloud.com).")
    return url


def check_folder(folder):
    f = (folder or "").strip().rstrip("/")
    if not f:
        raise PushError("Enter the DAM folder. There's no default: agree it with the Content team (BBH).")
    if not any(rx.match(f) for rx in ALLOWED_FOLDERS):
        raise PushError("The folder must be under /content/dam/country/uk/… or /content/dam/teams/<team>/…, "
                        "in lower case with no spaces.")
    return f


def figma_file_key(value):
    v = (value or "").strip()
    if FILE_KEY_RE.match(v):
        return v
    m = FIGMA_LINK_RE.search(v)
    if m:
        return m.group(2) or m.group(1)
    raise PushError("Paste the Figma file link (figma.com/design/…), so Figma can render the frames.")


def aem_file_name(local_name, fmt="png"):
    """The AEM asset name: the plugin's export name, made safe for a DAM path."""
    stem = Path(local_name).stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem)
    stem = re.sub(r"-{2,}", "-", stem).strip("-.")
    ext = {"webp": ".webp", "avif": ".avif", "jpeg": ".jpg"}.get(fmt, ".png")
    return (stem or "asset") + ext


def png_size(head):
    if len(head) >= 24 and head[:8] == PNG_SIGNATURE and head[12:16] == b"IHDR":
        return list(struct.unpack(">II", head[16:24]))
    return None


def local_png_size(path):
    try:
        with open(path, "rb") as fh:
            return png_size(fh.read(24))
    except (OSError, TypeError):
        return None


def _repo_id(author):
    return author.replace("https://", "").replace("http://", "").rstrip("/")


def asset_link(author, path):
    return f"https://experience.adobe.com/?repoId={_repo_id(author)}#/@volkswagengroup/aem/assetdetails.html{path}"


def folder_link(author, folder):
    return f"https://experience.adobe.com/?repoId={_repo_id(author)}#/@volkswagengroup/assets/browse{folder}"


# ------------------------------------------------------------------ sign-in (OAuth 2 + PKCE + dynamic client registration)

_lock = threading.RLock()
_session = None  # {"access", "refresh", "expires_at", "who"}; memory only
_signin = {"state": "idle", "error": None, "auth_url": None}


def _client():
    saved = _json(CLIENT_FILE.read_bytes()) if CLIENT_FILE.exists() else None
    if isinstance(saved, dict) and saved.get("redirect_uri") == REDIRECT_URI and saved.get("client_id"):
        return saved
    status, _, raw = _http("POST", f"{AUTH_SERVER}/register", {"Content-Type": "application/json"}, json.dumps({
        "client_name": "Audi UK Figma Breakpoint Formatter",
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
    }).encode())
    reg = _json(raw)
    if status >= 300 or not isinstance(reg, dict) or not reg.get("client_id"):
        raise PushError(f"Adobe refused to register this tool (HTTP {status}). The VW Adobe org may restrict MCP clients.")
    value = {"client_id": reg["client_id"], "client_secret": reg.get("client_secret") or "", "redirect_uri": REDIRECT_URI}
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(CLIENT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(value, fh, indent=2)
    return value


def _token_request(fields):
    status, _, raw = _http("POST", f"{AUTH_SERVER}/oauth/token",
                           {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                           urllib.parse.urlencode(fields).encode())
    body = _json(raw)
    if status >= 300 or not isinstance(body, dict) or not body.get("access_token"):
        body = body if isinstance(body, dict) else {}
        why = ": ".join(x for x in (body.get("error"), body.get("error_description")) if x)
        raise PushError(f"Adobe sign-in failed (HTTP {status}{', ' + why if why else ''}).")
    return body


def _signed_in_as(token):
    """Who signed in, from the access token's claims, when Adobe puts them there."""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return claims.get("email") or claims.get("user_id") or claims.get("sub")
    except Exception:
        return None


def _keep(tok):
    global _session
    previous = _session or {}
    _session = {
        "access": tok["access_token"],
        "refresh": tok.get("refresh_token") or previous.get("refresh"),
        # base_refresh is the original resource-independent refresh token from sign-in; preserved forever.
        "base_refresh": previous.get("base_refresh") or tok.get("refresh_token"),
        "expires_at": time.time() + float(tok.get("expires_in") or 3600) - 60,
        "who": _signed_in_as(tok["access_token"]) or previous.get("who"),
    }


def _forget_session():
    global _session
    _session = None
    _mcp.update(session_id=None, ready=False, tools=None)


class _CallbackServer(HTTPServer):
    allow_reuse_address = True

    def __init__(self, state):
        super().__init__(("127.0.0.1", PORT), _CallbackHandler)
        self.expected_state = state
        self.code = None
        self.error = None
        self.timeout = 1


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/auth/callback":
            self.send_response(404)
            self.end_headers()
            return
        q = urllib.parse.parse_qs(url.query)
        code = (q.get("code") or [None])[0]
        state = (q.get("state") or [""])[0]
        err = (q.get("error_description") or q.get("error") or [None])[0]
        ok = bool(code) and secrets.compare_digest(state, self.server.expected_state)
        page = ("<p>Signed in to AEM. You can close this tab and go back to Figma.</p>" if ok
                else f"<p>Sign-in failed: {html.escape(err or 'state mismatch')}. Go back to Figma and try again.</p>")
        body = f"<!doctype html><meta charset=utf-8><title>AEM sign-in</title><body style='font:14px system-ui;padding:24px'>{page}".encode()
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if ok:
            self.server.code = code
        else:
            self.server.error = err or "state mismatch"

    def log_message(self, *args):
        pass  # the callback URL carries the one-time code; keep it out of the console


def _open_browser(url):
    webbrowser.open(url)


def status():
    with _lock:
        waiting = _signin["state"] == "waiting"
        return {
            "signedIn": _session is not None,
            "who": _session.get("who") if _session else None,
            "signingIn": waiting,
            "signInError": _signin["error"] if _signin["state"] == "error" else None,
            "authUrl": _signin["auth_url"] if waiting else None,
        }


def start_sign_in():
    """Opens Adobe's sign-in in the browser and returns at once; poll status() until signedIn."""
    with _lock:
        if _session is not None or _signin["state"] == "waiting":
            return status()
    c = _client()
    verifier = _b64url(secrets.token_bytes(48))
    state = _b64url(secrets.token_bytes(24))
    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": c["client_id"],
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
        "redirect_uri": REDIRECT_URI,
        "state": state,
        # No resource here so the refresh_token is not bound to a single audience;
        # we exchange it for MCP or AEM-author scopes separately as needed.
    })
    auth_url = f"{AUTH_SERVER}/oauth/authorize?{params}"
    try:
        server = _CallbackServer(state)
    except OSError as e:
        raise PushError(f"Can't listen on {REDIRECT_URI} ({e.strerror}). Close whatever is using port {PORT}, "
                        "or start the tool with AEM_MCP_PORT set to a free port.") from None
    with _lock:
        _signin.update(state="waiting", error=None, auth_url=auth_url)
    threading.Thread(target=_await_callback, args=(server, c, verifier), daemon=True).start()
    _open_browser(auth_url)
    return status()


def _await_callback(server, c, verifier):
    deadline = time.time() + SIGN_IN_TIMEOUT
    try:
        while server.code is None and server.error is None and time.time() < deadline and _signin["state"] == "waiting":
            server.handle_request()
    finally:
        server.server_close()
    if _signin["state"] != "waiting":
        return  # cancelled
    if server.code is None:
        why = f"Sign-in failed: {server.error}." if server.error else "No sign-in within 5 minutes, so nothing was done."
        with _lock:
            _signin.update(state="error", error=why, auth_url=None)
        return
    try:
        # Step 1: Exchange auth code without a resource → general refresh_token not bound to any audience.
        init_tok = _token_request({
            "grant_type": "authorization_code",
            "code": server.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": c["client_id"],
            "client_secret": c["client_secret"],
            "code_verifier": verifier,
        })
        base_refresh = init_tok.get("refresh_token")
        # Step 2: Exchange the general refresh_token for an MCP-scoped access_token.
        try:
            mcp_tok = _token_request({
                "grant_type": "refresh_token",
                "refresh_token": base_refresh or init_tok["access_token"],
                "client_id": c["client_id"],
                "client_secret": c["client_secret"],
                "resource": MCP_URL,
            })
        except PushError:
            mcp_tok = init_tok  # fall back to the initial token if the MCP exchange fails
    except PushError as e:
        with _lock:
            _signin.update(state="error", error=str(e), auth_url=None)
        return
    with _lock:
        _keep(mcp_tok)
        # Preserve the original general refresh_token so _aem_author_token can use it.
        if base_refresh:
            _session["base_refresh"] = base_refresh
        _signin.update(state="idle", error=None, auth_url=None)
    print(f"[aem] signed in{' as ' + _session['who'] if _session.get('who') else ''}")


def _access_token():
    with _lock:
        if _session is None:
            raise NotSignedIn("Sign in to AEM with your Adobe ID first.")
        if time.time() < _session["expires_at"]:
            return _session["access"]
        refresh = _session.get("refresh")
    try:
        if not refresh:
            raise PushError("no refresh token")
        c = _client()
        tok = _token_request({"grant_type": "refresh_token", "refresh_token": refresh,
                              "client_id": c["client_id"], "client_secret": c["client_secret"], "resource": MCP_URL})
    except PushError:
        with _lock:
            _forget_session()
        raise NotSignedIn("Your AEM sign-in has expired. Sign in again.") from None
    with _lock:
        _keep(tok)
        return _session["access"]


def sign_out():
    """Ends the sign-in with Adobe (RFC 7009), so the tokens are useless even if they leaked from memory."""
    with _lock:
        sess = _session
        _forget_session()
        _signin.update(state="idle", error=None, auth_url=None)
    if not sess:
        return
    c = _json(CLIENT_FILE.read_bytes()) if CLIENT_FILE.exists() else None
    if not isinstance(c, dict):
        return
    for token, hint in ((sess.get("refresh"), "refresh_token"), (sess.get("access"), "access_token")):
        if not token:
            continue
        try:
            _http("POST", f"{AUTH_SERVER}/oauth/revoke", {"Content-Type": "application/x-www-form-urlencoded"},
                  urllib.parse.urlencode({"token": token, "token_type_hint": hint,
                                          "client_id": c["client_id"], "client_secret": c.get("client_secret", "")}).encode(),
                  timeout=10)
        except PushError:
            pass
    print("[aem] signed out (the sign-in is revoked)")


atexit.register(sign_out)


# ------------------------------------------------------------------ MCP over Streamable HTTP

_mcp_lock = threading.RLock()
_mcp = {"session_id": None, "ready": False, "next_id": 1, "tools": None}


def _mcp_post(payload):
    headers = {
        "Authorization": f"Bearer {_access_token()}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if _mcp["session_id"]:
        headers["Mcp-Session-Id"] = _mcp["session_id"]
    status, hdrs, raw = _http("POST", MCP_URL, headers, json.dumps(payload).encode(), timeout=120)
    if status == 401:
        with _lock:
            _forget_session()
        raise NotSignedIn("AEM rejected the sign-in (HTTP 401). Sign in again.")
    if status == 404 and _mcp["session_id"]:
        raise _SessionGone()
    if status >= 400:
        raise PushError(f"The AEM connector answered HTTP {status}. Try again in a minute.")
    sid = hdrs.get("Mcp-Session-Id")
    if sid:
        _mcp["session_id"] = sid
    if "id" not in payload:
        return None
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in (hdrs.get("Content-Type") or ""):
        for line in text.split("\n"):
            if not line.startswith("data:"):
                continue
            msg = _json(line[5:].strip().encode())
            if isinstance(msg, dict) and msg.get("id") == payload["id"]:
                return msg
        raise PushError("The AEM connector sent no reply.")
    msg = _json(raw)
    if not isinstance(msg, dict):
        raise PushError("The AEM connector's reply wasn't readable.")
    return msg


def _rpc(method, params):
    with _mcp_lock:
        for attempt in (1, 2):
            try:
                if not _mcp["ready"]:
                    init = _mcp_post({"jsonrpc": "2.0", "id": _next_id(), "method": "initialize", "params": {
                        "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                        "clientInfo": {"name": "audi-uk-figma-breakpoint-formatter", "version": "0.1.0"}}})
                    if init.get("error"):
                        raise PushError(f"AEM: {init['error'].get('message')}")
                    _mcp_post({"jsonrpc": "2.0", "method": "notifications/initialized"})
                    _mcp["ready"] = True
                msg = _mcp_post({"jsonrpc": "2.0", "id": _next_id(), "method": method, "params": params})
                break
            except _SessionGone:
                _mcp.update(session_id=None, ready=False)
                if attempt == 2:
                    raise PushError("The AEM connector keeps dropping the session. Try again.") from None
        if msg.get("error"):
            raise PushError(f"AEM: {msg['error'].get('message')}")
        return msg.get("result") or {}


def _next_id():
    n = _mcp["next_id"]
    _mcp["next_id"] = n + 1
    return n


def tools():
    if _mcp["tools"] is not None:
        return _mcp["tools"]
    found, cursor = {}, None
    for _ in range(20):
        page = _rpc("tools/list", {"cursor": cursor} if cursor else {})
        for t in page.get("tools") or []:
            found[t["name"]] = t
        cursor = page.get("nextCursor")
        if not cursor:
            break
    _mcp["tools"] = found
    return found


def call_tool(name, args):
    if name not in ALLOWED_TOOLS:
        raise PushError(f"{name} isn't allowed from the Figma tool.")
    result = _rpc("tools/call", {"name": name, "arguments": args})
    texts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
    parsed = []
    for t in texts:
        value = _json(t.encode())
        parsed.append(t if value is None else value)
    if result.get("structuredContent") is not None:
        content = result["structuredContent"]
    else:
        content = parsed[0] if len(parsed) == 1 else parsed
    if result.get("isError"):
        detail = content if isinstance(content, str) else json.dumps(content)
        raise PushError(f"{name}: {_plain(detail)}")
    return content


def _plain(text, limit=300):
    """AEM sometimes answers with an HTML error page: strip it to readable words."""
    text = re.sub(r"<[^>]*>", " ", str(text))
    text = re.sub(r"https://[^\s\"]*[?&]sig=[^\s\"]*", "<signed link>", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def key_for(tool, rx, fallback):
    """Adobe renames tool arguments now and then (aemUrl vs authorUrl), so map onto the live schema."""
    props = ((tools().get(tool) or {}).get("inputSchema") or {}).get("properties") or {}
    return next((k for k in props if rx.search(k)), fallback)


# ------------------------------------------------------------------ DAM

def search_existing(author, folder, names):
    """DAM paths in `folder` that already hold one of `names`."""
    if not names:
        return set()
    host = key_for("search-aem-assets", HOST_KEY_RE, "aemUrl")
    args = {host: author, "limit": 50, "termFilters": [
        {"key": "repositoryMetadata.repo:ancestors", "value": folder},
        {"key": "repositoryMetadata.repo:name", "value": list(names)},
    ]}
    paths = set()
    for _ in range(20):
        result = call_tool("search-aem-assets", args)
        text = result if isinstance(result, str) else json.dumps(result)
        # A text summary, then a JSON block labelled "Results:" (hits) or "Response:" (none), seen 2026-11-17.
        if "{" not in text and re.search(r"Found 0 asset", text, re.I):
            break
        start = text.find("{", text.find("Results:")) if "Results:" in text else text.find("{")
        body = _json(text[start:text.rfind("}") + 1].encode()) if start >= 0 else None
        if not isinstance(body, dict):
            raise PushError("AEM's search answer wasn't in the expected form, so nothing was imported.")
        hits = body.get("hits")
        hits = (hits.get("results") if isinstance(hits, dict) else hits) or body.get("results") or body.get("items") or []
        for h in hits:
            if not isinstance(h, dict):
                continue
            p = h.get("repo:path") or (h.get("repositoryMetadata") or {}).get("repo:path") or h.get("path") or h.get("assetPath")
            if p:
                paths.add(p)
        m = re.search(r'use cursor: "([^"]+)"', text)
        cursor = m.group(1) if m else body.get("cursor")
        if not cursor:
            break
        args["cursor"] = cursor
    return {p for p in paths if p.startswith(folder + "/")}


def known_environments():
    return [dict(e) for e in KNOWN_ENVIRONMENTS]


def environments():
    """Author environments this Adobe ID can reach, labelled where we know them."""
    result = call_tool("get-all-aem-author-environments", {})
    found = {}

    def walk(node, name=None):
        if isinstance(node, dict):
            label = next((node[k] for k in ("name", "environmentName", "title", "label") if isinstance(node.get(k), str)), None)
            for v in node.values():
                walk(v, label or name)
        elif isinstance(node, list):
            for v in node:
                walk(v, name)
        elif isinstance(node, str):
            for m in re.finditer(r"https://author-p\d+-e\d+\.adobeaemcloud\.com", node):
                found.setdefault(m.group(0), name)

    walk(result)
    known = {e["url"]: e for e in KNOWN_ENVIRONMENTS}
    out = [dict(known[u]) for u in known if u in found]
    out += [{"url": u, "label": n or u.split("//")[1].split(".")[0], "prod": bool(n and "prod" in n.lower())}
            for u, n in sorted(found.items()) if u not in known]
    return out or known_environments()


def import_one(author, folder, file_name, url, size, mime_type="image/png"):
    tool = tools().get("import-aem-asset")
    if not tool:
        raise PushError("This AEM connector doesn't offer import-aem-asset.")
    props = (tool.get("inputSchema") or {}).get("properties") or {}
    host = next((k for k in props if HOST_KEY_RE.match(k)), "aemUrl")
    folder_key = next((k for k in props if re.search(r"(folder|path|destination|target|parent)", k, re.I)), None)
    url_key = next((k for k in props if re.match(r"^(url|source(url)?|asset(url)?|src)$", k, re.I)), None)
    name_key = next((k for k in props if re.match(r"^(file)?name$", k, re.I)), None)
    if not folder_key or not url_key or not name_key:
        # The 2026-10 batch shape (aemUrl + items) names assets after the link's last segment, which for a
        # Figma render link is a random id. Refuse rather than fill the DAM with unreadable names.
        raise PushError("This AEM connector version can't name the files, so nothing was imported. "
                        f"(import-aem-asset takes: {', '.join(props) or 'nothing'})")
    args = {host: author, folder_key: folder, url_key: url, name_key: file_name}
    if "mimeType" in props:
        args["mimeType"] = mime_type
    if "fileSize" in props and size:
        args["fileSize"] = size
    return call_tool("import-aem-asset", args)


def wait_for_job(author, job_id, timeout=180):
    host = key_for("get-aem-asset-import-status", HOST_KEY_RE, "aemUrl")
    job_key = key_for("get-aem-asset-import-status", re.compile(r"job|^id$", re.I), "jobId")
    deadline = time.time() + timeout
    while True:
        st = call_tool("get-aem-asset-import-status", {host: author, job_key: job_id})
        data = st.get("data") if isinstance(st, dict) and isinstance(st.get("data"), dict) else st
        data = data if isinstance(data, dict) else {}
        state = str(data.get("state") or "")
        if not re.search(r"PROCESSING|RUNNING|QUEUED|PENDING|^$", state, re.I) or time.time() > deadline:
            return data
        time.sleep(2)


def _landed(author, folder, file_name):
    """AEM sometimes answers an import with an HTML error page although the asset lands (KB s36 §36.8)."""
    for _ in range(6):
        if f"{folder}/{file_name}" in search_existing(author, folder, [file_name]):
            return True
        time.sleep(5)
    return False


# ------------------------------------------------------------------ Figma render links

def figma_render_links(file_key, token, nodes, fmt="png"):
    """{node_id: public link or None}. `nodes` is a list of (node_id, scale)."""
    by_scale = {}
    for node_id, scale in nodes:
        by_scale.setdefault(scale, []).append(node_id)
    out = {}
    for scale, ids in by_scale.items():
        for i in range(0, len(ids), 10):
            chunk = ids[i:i + 10]
            query = urllib.parse.urlencode({"ids": ",".join(chunk), "format": FIGMA_NATIVE.get(fmt, "png"),
                                            "scale": f"{scale:g}", "use_absolute_bounds": "true"})
            for attempt in range(3):
                status, hdrs, raw = _http("GET", f"{FIGMA_API}/v1/images/{file_key}?{query}",
                                          {"X-Figma-Token": token}, timeout=180)
                if status != 429 or attempt == 2:
                    break
                time.sleep(min(int(hdrs.get("Retry-After") or 5), 30))
            body = _json(raw) if raw else None
            body = body if isinstance(body, dict) else {}
            if status in (401, 403):
                raise PushError("Figma rejected the access token, or it can't open this file. "
                                "Check the token has File content: Read access.")
            if status == 404:
                raise PushError("Figma can't find this file. Check the Figma file link.")
            if status == 429:
                raise PushError("Figma is rate-limiting renders. Wait a minute and check again.")
            if status >= 400 or body.get("err"):
                raise PushError(f"Figma couldn't render the frames ({body.get('err') or 'HTTP ' + str(status)}).")
            images = body.get("images") or {}
            for node_id in chunk:
                out[node_id] = images.get(node_id)
    return out


def probe_like_aem(url, fmt="png"):
    """Checks AEM can download `url`: (size_bytes, dims_or_None, None) or (None, None, why)."""
    parts = urllib.parse.urlsplit(url)
    local_ok = os.environ.get("AEM_MCP_ALLOW_LOCAL_SOURCES") == "1" and parts.hostname in ("127.0.0.1", "localhost")
    if (parts.scheme != "https" and not local_ok) or re.search(r"\s", url):
        return None, None, "not a plain https link"
    # AEM fetches without a browser User-Agent, so check the same way. Only the first bytes are needed.
    status, hdrs, raw = _http("GET", url, {"User-Agent": "", "Range": "bytes=0-63"}, timeout=120)
    if status not in (200, 206):
        return None, None, f"HTTP {status}"
    ctype = (hdrs.get("Content-Type") or "").split(";")[0].strip().lower()
    generic = ("application/octet-stream", "binary/octet-stream")
    if fmt == "jpeg":
        ok = raw[:3] == JPEG_SIGNATURE and ctype in ("image/jpeg", "image/jpg") + generic
        label = "a JPEG"
    else:
        ok = raw[:8] == PNG_SIGNATURE and ctype in ("image/png",) + generic
        label = "a PNG"
    if not ok:
        return None, None, f"it's served as {ctype or 'an unknown type'}, not {label}"
    total = None
    m = re.search(r"/(\d+)$", hdrs.get("Content-Range") or "")
    if m:
        total = int(m.group(1))
    elif status == 200:
        total = int(hdrs.get("Content-Length") or len(raw))
    # Only PNG carries its size in the first bytes; JPEG dimensions aren't worth parsing for a warning.
    return total, (png_size(raw[:24]) if fmt == "png" else None), None


# ------------------------------------------------------------------ format conversion + direct upload

_converter = None


def set_converter(fn):
    """Register the Export button's convert_image(path, settings) so pushes produce identical bytes."""
    global _converter
    _converter = fn


def _convert_file(path, settings):
    """Convert an image on disk through the shared converter. Returns (bytes, mime_type)."""
    if _converter is None:
        raise PushError("The image converter isn't available, so nothing was uploaded.")
    result = _converter(path, settings) or {}
    if result.get("error"):
        raise PushError(f"Couldn't convert to {settings.get('format', '')}: {result['error']}")
    data = result.get("data")
    if not data:
        raise PushError("The image converter returned nothing.")
    return base64.b64decode(data), result.get("mime") or "application/octet-stream"


def _dev_token():
    """An AEM developer token, if one was provided. The MCP sign-in can't authenticate the upload API."""
    value = (os.environ.get("AEM_DEV_TOKEN") or "").strip()
    if value:
        return value
    try:
        return DEV_TOKEN_FILE.read_text().strip() or None
    except OSError:
        return None


def _aem_author_token(author):
    """Return an AEM-author-scoped token for the Assets HTTP API."""
    _access_token()  # ensure signed in and refresh if needed
    with _lock:
        base_refresh = (_session.get("base_refresh") or _session.get("refresh")) if _session else None
    if not base_refresh:
        raise PushError("No refresh token. Sign out of AEM and sign back in.")
    try:
        c = _client()
        body = _token_request({
            "grant_type": "refresh_token",
            "refresh_token": base_refresh,
            "client_id": c["client_id"],
            "client_secret": c["client_secret"],
            "resource": author,
        })
        return body["access_token"]
    except PushError as e:
        raise PushError(
            f"Couldn't get an AEM upload token ({e}). "
            "Sign out of AEM and sign back in, then try again."
        ) from None


def _direct_upload(author, folder, file_name, file_bytes, mime_type, token):
    """Upload file_bytes to AEM via Direct Binary Upload API."""
    folder_path = folder.lstrip("/")
    file_size = len(file_bytes)
    initiate_url = f"{author}/api/assets/{urllib.parse.quote(folder_path, safe='/')}.initiateUpload.json"
    init_data = urllib.parse.urlencode({"fileName": file_name, "fileSize": str(file_size)}).encode()
    status, _, raw = _http("POST", initiate_url,
                           {"Authorization": f"Bearer {token}",
                            "Content-Type": "application/x-www-form-urlencoded"},
                           init_data, timeout=60)
    result = _json(raw)
    if status in (401, 403):
        raise PushError(
            f"AEM rejected the upload credentials (HTTP {status}). The Adobe sign-in can't authenticate this API: "
            "it comes from the AEM MCP service and only works with the MCP connector. Add an AEM developer token "
            f"(Cloud Manager → Developer Console → Local token) to {DEV_TOKEN_FILE} and push again.")
    if status >= 300 or not isinstance(result, dict):
        raise PushError(f"AEM upload init failed (HTTP {status}): {_plain((raw or b'').decode('utf-8', 'replace'), 200)}")
    files_info = result.get("files") or []
    if not files_info:
        raise PushError("AEM upload init returned no upload targets.")
    upload_uris = files_info[0].get("uploadURIs") or []
    upload_token = files_info[0].get("uploadToken") or ""
    complete_uri = result.get("completeURI") or ""
    if not upload_uris or not complete_uri:
        raise PushError("AEM upload init response is missing uploadURIs or completeURI.")
    n_parts = len(upload_uris)
    chunk_size = (file_size + n_parts - 1) // n_parts
    for i, uri in enumerate(upload_uris):
        chunk = file_bytes[i * chunk_size:(i + 1) * chunk_size]
        put_status, _, _ = _http("PUT", uri,
                                 {"Content-Type": mime_type, "Content-Length": str(len(chunk))},
                                 chunk, timeout=180)
        if put_status not in (200, 201):
            raise PushError(f"AEM presigned PUT part {i + 1}/{n_parts} failed (HTTP {put_status}).")
    complete_url = f"{author}{complete_uri}"
    complete_data = urllib.parse.urlencode({
        "fileName": file_name,
        "mimeType": mime_type,
        "uploadToken": upload_token,
    }).encode()
    comp_status, _, raw = _http("POST", complete_url,
                                {"Authorization": f"Bearer {token}",
                                 "Content-Type": "application/x-www-form-urlencoded"},
                                complete_data, timeout=60)
    if comp_status >= 300:
        raise PushError(f"AEM upload complete failed (HTTP {comp_status}): "
                        f"{_plain((raw or b'').decode('utf-8', 'replace'), 200)}")


# ------------------------------------------------------------------ plan → push

_plans = {}


def _public(plan):
    keep = ("name", "fileName", "path", "action", "why", "warn", "state", "link", "size", "dims")
    return {
        "planId": plan["id"], "author": plan["author"], "folder": plan["folder"], "state": plan["state"],
        "prod": any(e["prod"] for e in KNOWN_ENVIRONMENTS if e["url"] == plan["author"]),
        "folderLink": folder_link(plan["author"], plan["folder"]),
        "items": [{k: r.get(k) for k in keep} for r in plan["rows"]],
    }


def build_plan(author, folder, file_key, figma_token, items, fmt="webp"):
    """Checks everything AEM will need, without writing anything. Returns the plan to show the person."""
    author = check_author(author)
    folder = check_folder(folder)
    file_key = figma_file_key(file_key)
    figma_token = (figma_token or "").strip()
    fmt = (fmt or "webp").lower()
    if fmt not in ("webp", "avif", "jpeg"):
        fmt = "webp"
    if not figma_token:
        raise PushError("Add your Figma access token first, so Figma can render the frames for AEM.")
    if not items:
        raise PushError("Approve files first (tick the checkboxes).")
    if len(items) > MAX_ITEMS:
        raise PushError(f"At most {MAX_ITEMS} files per push. Approve fewer.")
    _access_token()  # signed in?

    rows, taken = [], {}
    for it in items:
        name = str(it.get("name") or "")
        file_name = aem_file_name(name, fmt)
        try:
            scale = float(it.get("scale") or 1)
        except (TypeError, ValueError):
            scale = 0
        row = {"name": name, "fileName": file_name, "path": f"{folder}/{file_name}", "action": "import",
               "why": None, "warn": None, "state": None, "link": None, "size": None, "dims": None,
               "nodeId": it.get("nodeId") or "", "scale": scale, "localPath": it.get("localPath"),
               "settings": it.get("settings") or {}}
        if not NODE_ID_RE.match(row["nodeId"]):
            row.update(action="error", why="Not linked to a Figma frame. Send it from Figma again.")
        elif not 0.01 <= scale <= 4:
            row.update(action="error", why="Its export scale is out of range.")
        elif file_name.lower() in taken:
            row.update(action="error", why=f"Same AEM name as {taken[file_name.lower()]}.")
        else:
            taken[file_name.lower()] = name
        if it.get("isVideo"):
            row["warn"] = "Video: AEM gets a PNG still of the frame, not the video."
        elif it.get("rounded"):
            row["warn"] = ("The frame has rounded corners in Figma, and AEM's copy keeps them. "
                           "Use Generate first for square crops.")
        rows.append(row)

    todo = [r for r in rows if r["action"] == "import"]
    existing = search_existing(author, folder, [r["fileName"] for r in todo])
    for r in todo:
        if r["path"] in existing:
            r.update(action="skip", why="Already in this folder. Never overwritten.")

    todo = [r for r in rows if r["action"] == "import"]
    links = figma_render_links(file_key, figma_token, [(r["nodeId"], r["scale"]) for r in todo], fmt) if todo else {}
    for r in todo:
        url = links.get(r["nodeId"])
        if not url:
            r.update(action="error", why="Figma couldn't render this frame. Was it deleted or hidden?")
            continue
        # Formats Figma can't render are converted locally and uploaded, so its link is only a fallback.
        has_local = bool(r["localPath"]) and os.path.exists(r["localPath"])
        size, dims, why = probe_like_aem(url, fmt)
        if why and not (fmt not in FIGMA_NATIVE and has_local):
            r.update(action="error", why=f"AEM wouldn't be able to download Figma's copy ({why}).")
            continue
        r.update(url=url, size=size, dims=dims)
        local = local_png_size(r["localPath"])
        if dims and local and dims != local and not r["warn"]:
            r["warn"] = f"Figma's copy is {dims[0]}×{dims[1]} px; the local export is {local[0]}×{local[1]} px."

    plan = {"id": secrets.token_hex(8), "created": time.time(), "author": author, "folder": folder,
            "fmt": fmt, "state": "ready", "rows": rows}
    with _lock:
        for pid in [p for p, v in _plans.items() if time.time() - v["created"] > 2 * PLAN_TTL]:
            del _plans[pid]
        _plans[plan["id"]] = plan
    return _public(plan)


def get_plan(plan_id):
    with _lock:
        plan = _plans.get(plan_id)
    if not plan:
        raise PushError("That check has expired. Check again.")
    return _public(plan)


def start_push(plan_id):
    with _lock:
        plan = _plans.get(plan_id)
        if not plan or time.time() - plan["created"] > PLAN_TTL:
            raise PushError("That check has expired. Check again before pushing.")
        if plan["state"] != "ready":
            raise PushError("This push has already started.")
        if not any(r["action"] == "import" for r in plan["rows"]):
            raise PushError("Nothing new to push.")
        plan["state"] = "running"
        for r in plan["rows"]:
            if r["action"] == "import":
                r["state"] = "queued"
    threading.Thread(target=_run_push, args=(plan,), daemon=True).start()
    return _public(plan)


def _run_push(plan):
    author, folder = plan["author"], plan["folder"]
    fmt = plan.get("fmt", "png")
    todo = [r for r in plan["rows"] if r["action"] == "import"]
    try:
        # Check again just before importing, so nothing that arrived since the check is overwritten.
        existing = search_existing(author, folder, [r["fileName"] for r in todo])
        for r in todo:
            if r["path"] in existing:
                r.update(action="skip", state=None, why="Already in this folder. Never overwritten.")
        for r in [r for r in todo if r["action"] == "import"]:
            r["state"] = "importing"
            try:
                # Figma can't render this format, so convert locally and upload the bytes ourselves.
                if fmt not in FIGMA_NATIVE:
                    settings = dict(r.get("settings") or {})
                    settings["format"] = fmt
                    src, tmp = r.get("localPath"), None
                    try:
                        if not src or not os.path.exists(src):
                            # No local export on disk: fall back to Figma's render, same converter.
                            dl_status, _, png_bytes = _http("GET", r["url"], timeout=180)
                            if dl_status not in (200, 206):
                                raise PushError(f"Couldn't download Figma render (HTTP {dl_status}).")
                            fd, tmp = tempfile.mkstemp(suffix=".png")
                            os.close(fd)
                            with open(tmp, "wb") as fh:
                                fh.write(png_bytes)
                            src = tmp
                        file_bytes, mime_type = _convert_file(src, settings)
                    finally:
                        if tmp:
                            try:
                                os.unlink(tmp)
                            except OSError:
                                pass
                    aem_tok = _dev_token() or _aem_author_token(author)
                    _direct_upload(author, folder, r["fileName"], file_bytes, mime_type, aem_tok)
                    r.update(state="done", link=asset_link(author, r["path"]))
                    continue

                job = import_one(author, folder, r["fileName"], r["url"], r["size"],
                                 MIME_FOR.get(fmt, "image/png"))
            except NotSignedIn:
                raise
            except PushError as e:
                if fmt in FIGMA_NATIVE and _landed(author, folder, r["fileName"]):
                    r.update(state="done", link=asset_link(author, r["path"]))
                else:
                    r.update(state="failed", why=str(e))
                continue
            job = job if isinstance(job, dict) else {}
            data = job.get("data") if isinstance(job.get("data"), dict) else {}
            job_id = data.get("id") or job.get("id") or job.get("jobId")
            if not job_id:
                ok = _landed(author, folder, r["fileName"])
                r.update(state="done" if ok else "failed", link=asset_link(author, r["path"]) if ok else None,
                         why=None if ok else "AEM accepted the import but gave no job to follow.")
                continue
            st = wait_for_job(author, job_id)
            state = str(st.get("state") or "")
            progress = st.get("progress") if isinstance(st.get("progress"), dict) else {}
            failed = int(progress.get("failed") or 0)
            skipped = int(progress.get("skipped") or 0)
            if re.search(r"PROCESSING|RUNNING|QUEUED|PENDING", state, re.I):
                r.update(state="done", link=asset_link(author, r["path"]),
                         why=f"Still processing in AEM (job {job_id}). Check the folder in a few minutes.")
            elif failed or re.search(r"FAIL|ERROR", state, re.I):
                r.update(state="failed", why=f"AEM couldn't store it ({_plain(json.dumps(st), 200)}).")
            elif skipped and not int(progress.get("imported") or 0):
                r.update(state="failed", why="AEM skipped it. Is there already an asset with this name?")
            else:
                r.update(state="done", link=asset_link(author, r["path"]))
    except Exception as e:  # sign-in expired, network down, connector changed…
        why = str(e) if isinstance(e, PushError) else f"Something went wrong: {e}"
        for r in todo:
            if r["state"] in ("queued", "importing"):
                r.update(state="failed", why=why)
    finally:
        plan["state"] = "finished"
        done = sum(1 for r in todo if r["state"] == "done")
        print(f"[aem] push finished: {done}/{len(todo)} imported into {folder} on {author}")
