"""End-to-end test of the Figma → AEM connector push, against fake Adobe sign-in, AEM connector and Figma servers.

Runs the real export_tool.py and aem_mcp.py code. Nothing reaches Adobe, AEM or Figma, and it works in a
temporary home folder, so your ~/Desktop/Figma Exports and ~/.breakpoint_export_config.json are never touched.

    python3 tests/test_aem_push.py      (needs Flask, like export_tool.py)
"""
import atexit, base64, hashlib, json, os, re, shutil, socket, stat, struct, sys, tempfile, threading, time, urllib.parse, urllib.request, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="aem-push-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
# export_tool.py works out its folders from the home folder when it's imported, so point it at TMP first.
os.environ["HOME"] = str(TMP)
tempfile.tempdir = str(TMP)  # export_tool clears <tmp>/webp_export_tool_previews on import

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

CALLBACK_PORT = free_port()

def make_png(w, h):
    raw = b"".join(b"\x00" + b"\x80\x40\x20" * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")

NODE_SIZES = {"1:2": (96, 54), "3:4": (108, 108), "5:6": (50, 50), "7:8": (40, 30), "I10:1;2:3": (20, 20)}
STATE = {"challenge": None, "codes": {}, "tokens": set(), "revoked": [], "dam": {"/content/dam/country/uk/en/sandbox/figma/Existing-Asset.png"},
         "imports": [], "fetches": [], "jobs": {}, "figma_calls": [], "tool_calls": [], "sessions": set(), "refreshes": 0}
AUTHOR = "https://author-p123727-e1214609.adobeaemcloud.com"
FOLDER = "/content/dam/country/uk/en/sandbox/figma"

def jwt(email):
    seg = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{seg({'alg': 'none'})}.{seg({'email': email, 'n': os.urandom(4).hex()})}.sig"

class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/oauth/authorize":
            STATE["challenge"] = q["code_challenge"]
            assert q["resource"] == os.environ["AEM_MCP_URL"] and q["code_challenge_method"] == "S256"
            code = os.urandom(6).hex()
            STATE["codes"][code] = q["client_id"]
            loc = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
            return self.send(302, b"", "text/plain", {"Location": loc})
        if url.path.startswith("/v1/images/"):
            STATE["figma_calls"].append({"key": url.path.split("/")[-1], **q, "token": self.headers.get("X-Figma-Token")})
            if self.headers.get("X-Figma-Token") != "figd_test":
                return self.send(403, {"status": 403, "err": "Invalid token"})
            assert q["format"] == "png" and q["use_absolute_bounds"] == "true"
            images = {}
            for nid in q["ids"].split(","):
                images[nid] = None if nid == "7:8" else f"{BASE}/render/{urllib.parse.quote(nid)}.png?scale={q['scale']}"
            return self.send(200, {"err": None, "images": images})
        if url.path.startswith("/render/"):
            nid = urllib.parse.unquote(url.path[len("/render/"):-4])
            w, h = NODE_SIZES[nid]
            s = float(q["scale"])
            png = make_png(round(w * s), round(h * s))
            STATE["fetches"].append({"node": nid, "ua": self.headers.get("User-Agent"), "range": self.headers.get("Range")})
            if self.headers.get("Range"):
                return self.send(206, png[:64], "image/png", {"Content-Range": f"bytes 0-63/{len(png)}"})
            return self.send(200, png, "image/png")
        self.send(404)

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        raw = self.body()
        if url.path == "/register":
            reg = json.loads(raw)
            assert reg["redirect_uris"] == [f"http://localhost:{CALLBACK_PORT}/auth/callback"]
            return self.send(201, {"client_id": "cid-123", "client_secret": "csecret-456"})
        if url.path == "/oauth/token":
            f = dict(urllib.parse.parse_qsl(raw.decode()))
            assert f["client_secret"] == "csecret-456" and f["resource"] == os.environ["AEM_MCP_URL"]
            if f["grant_type"] == "authorization_code":
                assert f["code"] in STATE["codes"]
                expect = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                assert expect == STATE["challenge"], "PKCE verifier mismatch"
            else:
                assert f["grant_type"] == "refresh_token" and f["refresh_token"].startswith("rt-")
                STATE["refreshes"] += 1
            tok = jwt("designer@example.com")
            STATE["tokens"].add(tok)
            return self.send(200, {"access_token": tok, "refresh_token": "rt-" + os.urandom(4).hex(), "expires_in": 3600})
        if url.path == "/oauth/revoke":
            STATE["revoked"].append(dict(urllib.parse.parse_qsl(raw.decode()))["token_type_hint"])
            return self.send(200)
        if url.path == "/mcp":
            auth = self.headers.get("Authorization", "")
            if auth[7:] not in STATE["tokens"]:
                return self.send(401, {"error": "unauthorized"})
            msg = json.loads(raw)
            if msg["method"] == "initialize":
                sid = os.urandom(4).hex()
                STATE["sessions"].add(sid)
                return self.send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                                 headers={"Mcp-Session-Id": sid})
            if self.headers.get("Mcp-Session-Id") not in STATE["sessions"]:
                return self.send(400, {"error": "no session"})
            if "id" not in msg:
                return self.send(202)
            if msg["method"] == "tools/list":
                tools = [
                    {"name": "search-aem-assets", "inputSchema": {"properties": {"aemUrl": {}, "match": {}, "termFilters": {}, "limit": {}, "cursor": {}}}},
                    {"name": "import-aem-asset", "inputSchema": {"properties": {"authorUrl": {}, "folder": {}, "fileName": {}, "url": {}, "mimeType": {}, "fileSize": {}}}},
                    {"name": "get-aem-asset-import-status", "inputSchema": {"properties": {"authorUrl": {}, "jobId": {}}}},
                    {"name": "get-all-aem-author-environments", "inputSchema": {"properties": {}}},
                    {"name": "publish-aem-content", "inputSchema": {"properties": {}}},
                ]
                return self.send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": tools}})
            if msg["method"] == "tools/call":
                result = self.tool(msg["params"]["name"], msg["params"]["arguments"])
                sse = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})}\n\n".encode()
                return self.send(200, sse, "text/event-stream")
        self.send(404)

    def tool(self, name, args):
        STATE["tool_calls"].append(name)
        text = lambda t: {"content": [{"type": "text", "text": t}]}
        if name == "search-aem-assets":
            folder = next(f["value"] for f in args["termFilters"] if f["key"].endswith("repo:ancestors"))
            names = next(f["value"] for f in args["termFilters"] if f["key"].endswith("repo:name"))
            hits = [{"repositoryMetadata": {"repo:path": p, "repo:name": p.rsplit("/", 1)[1]}} for p in sorted(STATE["dam"])
                    if p.startswith(folder + "/") and p.rsplit("/", 1)[1] in names]
            if not hits:
                return text("Found 0 asset(s).\nResponse:\n" + json.dumps({"hits": {"results": []}}))
            return text(f"Found {len(hits)} asset(s).\nResults:\n" + json.dumps({"hits": {"results": hits}}))
        if name == "import-aem-asset":
            assert args["authorUrl"] == AUTHOR and args["folder"] == FOLDER
            STATE["imports"].append(args)
            # AEM downloads the link itself, without a browser User-Agent.
            req = urllib.request.Request(args["url"], headers={"User-Agent": ""})
            data = urllib.request.urlopen(req).read()
            assert data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) == args["fileSize"], (len(data), args["fileSize"])
            STATE["dam"].add(f"{args['folder']}/{args['fileName']}")
            if "flaky" in args["fileName"].lower():
                return {"isError": True, "content": [{"type": "text", "text": "NETWORK_ERROR Failed to parse JSON response body <!DOCTYPE html><html>502</html>"}]}
            job = f"job-{len(STATE['imports'])}"
            STATE["jobs"][job] = 0
            return text(json.dumps({"status": 202, "data": {"id": job, "state": "PROCESSING"}}))
        if name == "get-aem-asset-import-status":
            STATE["jobs"][args["jobId"]] += 1
            if STATE["jobs"][args["jobId"]] < 2:
                return text(json.dumps({"data": {"state": "PROCESSING", "progress": {"total": 1}}}))
            return text(json.dumps({"data": {"state": "COMPLETED", "progress": {"total": 1, "imported": 1, "failed": 0, "skipped": 0}}}))
        if name == "get-all-aem-author-environments":
            return text(json.dumps({"environments": [
                {"name": "oneaudi-emea-prod", "authorUrl": "https://author-p123727-e1214567.adobeaemcloud.com"},
                {"name": "oneaudi-emea-stage", "authorUrl": AUTHOR},
                {"name": "oneaudi-emea-dev", "authorUrl": "https://author-p123727-e1214547.adobeaemcloud.com"}]}))
        raise AssertionError(f"unexpected tool {name}")

fake = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
BASE = f"http://127.0.0.1:{fake.server_address[1]}"
threading.Thread(target=fake.serve_forever, daemon=True).start()
os.environ.update({
    "AEM_MCP_URL": f"{BASE}/mcp", "AEM_MCP_AUTH_SERVER": BASE, "FIGMA_API_URL": BASE,
    "AEM_MCP_HOME": str(TMP / ".config" / "aem-mcp"), "AEM_MCP_PORT": str(CALLBACK_PORT),
    "AEM_MCP_ALLOW_LOCAL_SOURCES": "1",  # the fake Figma links are http://127.0.0.1, not https
})

sys.path.insert(0, str(REPO))
import aem_mcp  # noqa: E402
import export_tool  # noqa: E402

def browser(url):  # what the person's browser does: Adobe redirects back to the local callback
    threading.Thread(target=lambda: urllib.request.urlopen(url).read(), daemon=True).start()
aem_mcp._open_browser = browser

app = export_tool.app
c = app.test_client()
H = {"Origin": "null"}
def get(path, **kw): return c.get(path, base_url="http://localhost:5050", headers={**H, **kw.pop("headers", {})}, **kw)
def post(path, body=None, **kw): return c.post(path, base_url="http://localhost:5050", json=body or {}, headers={**H, **kw.pop("headers", {})}, **kw)

results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

# --- guard
r = c.get("/aem/status", base_url="http://localhost:5050", headers={"Origin": "https://evil.example"})
check("web page origin is refused", r.status_code == 403)
r = c.get("/serve-file?path=/etc/hosts", base_url="http://localhost:5050", headers={"Origin": "https://evil.example"})
check("web page can't read local files via /serve-file", r.status_code == 403)
r = c.get("/aem/status", base_url="http://rebind.example:5050")
check("DNS-rebinding host is refused", r.status_code == 403)
r = c.get("/aem/status", base_url="http://localhost:5050")
check("same-origin request without Origin is allowed", r.status_code == 200)

# --- status before sign-in
s = get("/aem/status").get_json()
check("starts signed out", s["signedIn"] is False and s["defaultAuthor"] == AUTHOR, s)
check("known environments listed, stage first", [e["prod"] for e in s["environments"]] == [False, True], s["environments"])

# --- exports arrive from the plugin, with their Figma frames
png = lambda w, h: base64.b64encode(make_png(w, h)).decode()
post("/clear-figma-exports")
r = post("/receive-from-figma", {"cellName": "A6-Range-Hero-16-9-1", "pngBase64": png(192, 108), "nodeId": "1:2", "scale": 2})
check("receive-from-figma ok", r.status_code == 200 and "error" not in r.get_json(), r.get_json())
post("/receive-figma-asset", {"name": "A6 Range Tile 1-1-1", "pngBase64": png(100, 100), "nodeId": "3:4", "scale": 1, "rounded": True})
post("/receive-figma-asset", {"name": "Existing-Asset", "pngBase64": png(50, 50), "nodeId": "5:6", "scale": 1})
post("/receive-figma-asset", {"name": "Hidden-Frame", "pngBase64": png(40, 30), "nodeId": "7:8", "scale": 1})
post("/receive-figma-asset", {"name": "Flaky-Upload", "pngBase64": png(20, 20), "nodeId": "I10:1;2:3", "scale": 1})
post("/receive-figma-asset", {"name": "No-Frame", "pngBase64": png(10, 10)})
files = [f["name"] for f in get("/load-figma-exports").get_json()["files"]]
check("exports on disk, sidecar hidden from the list", len(files) == 6 and not any(f.startswith(".") for f in files), files)
sources = json.loads((export_tool.FIGMA_INCOMING_DIR / ".figma-sources.json").read_text())
check("sidecar maps exports to Figma frames", sources.get("A6-Range-Hero-16-9-1", {}).get("nodeId") == "1:2"
      and sources["A6-Range-Tile-1-1-1"]["rounded"] is True, sources)

items = [{"name": n} for n in files] + [{"name": "Poster-Video.mp4", "nodeId": "1:2", "isVideo": True}]
plan_req = {"author": AUTHOR, "folder": FOLDER, "fileKey": "https://www.figma.com/design/AbCdEf123456/My-File?node-id=1-2",
            "figmaToken": "figd_test", "items": items[:-1]}

# --- check before sign-in
d = post("/aem/plan", plan_req).get_json()
check("check needs sign-in first", d.get("needsSignIn") is True, d)

# --- sign in (PKCE + dynamic client registration)
d = post("/aem/sign-in").get_json()
check("sign-in starts and gives a fallback link", d.get("signingIn") and d.get("authUrl", "").startswith(BASE + "/oauth/authorize"), d)
for _ in range(50):
    s = get("/aem/status").get_json()
    if s["signedIn"]:
        break
    time.sleep(0.1)
check("signed in via browser callback", s["signedIn"] and s["who"] == "designer@example.com", s)
cf = Path(os.environ["AEM_MCP_HOME"]) / "figma-plugin-client.json"
mode = stat.S_IMODE(cf.stat().st_mode)
saved = json.loads(cf.read_text())
check("only the app registration is on disk (0600, no tokens)", mode == 0o600 and set(saved) == {"client_id", "client_secret", "redirect_uri"}, (oct(mode), saved))

envs = get("/aem/environments").get_json()["environments"]
check("live environments: stage, prod, then dev", [re.search(r"e\d+", e["url"].split("-")[2]).group(0) for e in envs] == ["e1214609", "e1214567", "e1214547"]
      and envs[2]["label"] == "oneaudi-emea-dev", envs)

# --- guardrails on the check
bad = post("/aem/plan", {**plan_req, "folder": "/content/dam/country/de/de/x"}).get_json()
check("other markets' folders refused", "country/uk" in bad.get("error", ""), bad)
bad = post("/aem/plan", {**plan_req, "author": "https://evil.example.com"}).get_json()
check("non-author hosts refused", "author" in bad.get("error", "").lower(), bad)
bad = post("/aem/plan", {**plan_req, "figmaToken": "wrong"}).get_json()
check("bad Figma token explained", "token" in bad.get("error", "").lower(), bad)

# --- the check itself (nothing written)
dam_before = set(STATE["dam"])
plan = post("/aem/plan", plan_req).get_json()
check("check ok", "error" not in plan, plan)
by = {i["name"]: i for i in plan["items"]}
check("hero: new, as PNG", by["A6-Range-Hero-16-9-1.png"]["action"] == "import" and by["A6-Range-Hero-16-9-1.png"]["fileName"] == "A6-Range-Hero-16-9-1.png", by["A6-Range-Hero-16-9-1.png"])
check("hero rendered at the export scale", by["A6-Range-Hero-16-9-1.png"]["dims"] == [192, 108] and not by["A6-Range-Hero-16-9-1.png"]["warn"], by["A6-Range-Hero-16-9-1.png"])
check("rounded-corner frame flagged", "rounded" in (by["A6-Range-Tile-1-1-1.png"]["warn"] or ""), by["A6-Range-Tile-1-1-1.png"])
check("existing asset skipped, never overwritten", by["Existing-Asset.png"]["action"] == "skip", by["Existing-Asset.png"])
check("frame Figma can't render is an error", by["Hidden-Frame.png"]["action"] == "error", by["Hidden-Frame.png"])
check("export without a frame is an error", by["No-Frame.png"]["action"] == "error", by["No-Frame.png"])
check("instance sub-layer ids accepted", by["Flaky-Upload.png"]["action"] == "import", by["Flaky-Upload.png"])
check("check wrote nothing to AEM", STATE["dam"] == dam_before and not STATE["imports"])
check("Figma got the file key from the link and the scale per frame",
      {(f["key"], f["scale"]) for f in STATE["figma_calls"] if f["token"] == "figd_test"} == {("AbCdEf123456", "2"), ("AbCdEf123456", "1")}, STATE["figma_calls"])
check("links probed like AEM (no User-Agent, first bytes only)", all(f["ua"] == "" and f["range"] == "bytes=0-63" for f in STATE["fetches"]), STATE["fetches"][:2])
check("no Figma link leaks to the UI", "/render/" not in json.dumps(plan) and "url" not in plan["items"][0], plan["items"][0].keys())

dup = post("/aem/plan", {**plan_req, "items": [{"name": "A6-Range-Hero-16-9-1.png"}, {"name": "A6-Range-Hero-16-9-1.webp", "nodeId": "3:4"}]}).get_json()
check("two files with the same AEM name refused", [i["action"] for i in dup["items"]] == ["import", "error"], dup)

# --- push
d = post("/aem/push", {"planId": plan["planId"]}).get_json()
check("push starts", d.get("state") == "running", d)
check("second push of the same check refused", "already" in post("/aem/push", {"planId": plan["planId"]}).get_json().get("error", ""))
for _ in range(200):
    st = get(f"/aem/push-status?planId={plan['planId']}").get_json()
    if st["state"] == "finished":
        break
    time.sleep(0.25)
by = {i["name"]: i for i in st["items"]}
check("push finished", st["state"] == "finished", st)
check("hero imported with an AEM link", by["A6-Range-Hero-16-9-1.png"]["state"] == "done"
      and by["A6-Range-Hero-16-9-1.png"]["link"] == f"{AUTHOR}/ui#/aem/assetdetails.html{FOLDER}/A6-Range-Hero-16-9-1.png", by["A6-Range-Hero-16-9-1.png"])
check("HTML error but asset landed → done (KB s36 §36.8)", by["Flaky-Upload.png"]["state"] == "done", by["Flaky-Upload.png"])
names = sorted(i["fileName"] for i in STATE["imports"])
check("exactly the new files imported", names == ["A6-Range-Hero-16-9-1.png", "A6-Range-Tile-1-1-1.png", "Flaky-Upload.png"], names)
check("import passes name, PNG type and size", all(i["mimeType"] == "image/png" and i["fileSize"] > 0 for i in STATE["imports"]))
check("only allowed tools called", set(STATE["tool_calls"]) <= aem_mcp.ALLOWED_TOOLS, set(STATE["tool_calls"]))
try:
    aem_mcp.call_tool("publish-aem-content", {})
    check("publish tool refused in code", False)
except aem_mcp.PushError:
    check("publish tool refused in code", True)
cfg = json.loads((Path.home() / ".breakpoint_export_config.json").read_text())
check("folder and environment remembered", cfg["aem_config"]["aem_folder"] == FOLDER and cfg["aem_config"]["aem_author"] == AUTHOR, cfg)

# --- token refresh, then sign out (revoked)
aem_mcp._session["expires_at"] = 0
get("/aem/environments")
check("expired token refreshed", STATE["refreshes"] == 1)
s = post("/aem/sign-out").get_json()
check("signed out, both tokens revoked", s["signedIn"] is False and sorted(STATE["revoked"]) == ["access_token", "refresh_token"], (s, STATE["revoked"]))
check("after sign-out the check needs sign-in again", post("/aem/plan", plan_req).get_json().get("needsSignIn") is True)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
