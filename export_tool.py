import os
import json
import uuid
import base64
import shutil
import subprocess
import tempfile
import threading
import traceback
import webbrowser
from pathlib import Path
from threading import Timer
from flask import Flask, request, jsonify, render_template_string, send_file, abort
try:
    import requests as _requests_lib
except ImportError:
    _requests_lib = None

import aem_mcp

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 512 * 1024 * 1024  # 512 MB — needed for video uploads

@app.after_request
def add_cors(response):
    response.headers['Access-Control-Allow-Origin']  = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    return response

@app.route('/<path:p>', methods=['OPTIONS'])
def options_handler(p):
    return '', 204

# Only the Figma plugin (its iframe has a null origin) and this tool's own page may call the server.
# Without this, any web page open in the browser could read local files through /serve-file, or push
# into AEM as whoever is signed in. Add origins with EXPORT_TOOL_ALLOWED_ORIGINS (comma-separated).
PORT = int(os.environ.get("EXPORT_TOOL_PORT", "5050"))
_ALLOWED_HOSTS   = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
_ALLOWED_ORIGINS = {"null", f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"} | {
    o.strip() for o in os.environ.get("EXPORT_TOOL_ALLOWED_ORIGINS", "").split(",") if o.strip()}

@app.before_request
def only_local_callers():
    origin = request.headers.get("Origin")
    if request.host not in _ALLOWED_HOSTS or (origin is not None and origin not in _ALLOWED_ORIGINS):
        print(f"[blocked] {request.method} {request.path} from origin {origin!r}, host {request.host!r}")
        return jsonify({"error": "This tool only answers the Figma plugin and its own page."}), 403

CWEBP_PATH  = "/opt/homebrew/bin/cwebp"
FFMPEG_PATH = "/opt/homebrew/bin/ffmpeg"
FFPROBE_PATH= "/opt/homebrew/bin/ffprobe"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".webm", ".wmv"}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS

# Temp dir for video preview clips — cleared on startup
TEMP_DIR          = Path(tempfile.gettempdir()) / "webp_export_tool_previews"
FIGMA_INCOMING_DIR = Path.home() / "Desktop" / "Figma Exports"
# Which Figma frame each export came from (file stem → node id, export scale), so the AEM push can ask
# Figma to render the same frame. Lives with the exports and is cleared with them.
FIGMA_SOURCES_FILE = FIGMA_INCOMING_DIR / ".figma-sources.json"
_figma_sources_lock = threading.Lock()
shutil.rmtree(TEMP_DIR, ignore_errors=True)
TEMP_DIR.mkdir(parents=True, exist_ok=True)

VIDEO_PRESETS = ["ultrafast","superfast","veryfast","faster","fast","medium","slow"]

# ---------------------------------------------------------------------------
# Video assets folder — user configures once; persisted across server restarts
# ---------------------------------------------------------------------------
CONFIG_FILE = Path.home() / ".breakpoint_export_config.json"

def _load_config():
    try:
        return json.loads(CONFIG_FILE.read_text())
    except Exception:
        return {}

def _save_config(data):
    try:
        existing = _load_config()
        existing.update(data)
        CONFIG_FILE.write_text(json.dumps(existing, indent=2))
    except Exception:
        pass

_cfg = _load_config()
video_assets_folder = _cfg.get("video_assets_folder") or None
# hash → absolute file path; keyed "video_links" in config file
video_links: dict = _cfg.get("video_links") or {}
# AEM connection settings (URL and folder only — credentials stay in plugin memory)
aem_config: dict = _cfg.get("aem_config") or {}
# Figma nodeId → absolute source file path; persists forever (node IDs don't change)
node_links: dict  = _cfg.get("node_links") or {}

def _figma_sources() -> dict:
    try:
        data = json.loads(FIGMA_SOURCES_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _record_figma_source(file_name: str, data: dict):
    node_id = data.get("nodeId")
    if not isinstance(node_id, str) or not node_id or len(node_id) > 200:
        return
    try:
        scale = float(data.get("scale") or 1)
    except (TypeError, ValueError):
        scale = 1
    with _figma_sources_lock:
        sources = _figma_sources()
        sources[Path(file_name).stem] = {"nodeId": node_id, "scale": scale, "rounded": bool(data.get("rounded"))}
        try:
            FIGMA_SOURCES_FILE.write_text(json.dumps(sources, indent=1))
        except Exception:
            pass

def quality_to_crf(q):
    """Map 0-100 quality to CRF 51-18 (lower CRF = better quality)."""
    return round(51 - (q / 100) * 33)

# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------
HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Media Export Tool</title>
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  :root {
    --bg: #0f0f0f; --panel: #1a1a1a; --panel2: #222; --border: #2a2a2a;
    --text: #e0e0e0; --text-dim: #777; --accent: #4a9eff; --accent-dim: #1a3a5a;
    --mono: 'SF Mono','Fira Code','Consolas',monospace; --sidebar: 260px;
  }
  body { background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; font-size:13px; height:100vh; display:flex; flex-direction:column; overflow:hidden; }
  #app { display:flex; flex:1; overflow:hidden; }

  /* SIDEBAR */
  #sidebar { width:var(--sidebar); min-width:var(--sidebar); background:var(--panel); border-right:1px solid var(--border); display:flex; flex-direction:column; overflow:hidden; }
  #sidebar-header { padding:12px; border-bottom:1px solid var(--border); }
  #output-input { width:100%; background:var(--panel2); border:1px solid var(--border); border-radius:4px; color:var(--text); padding:6px 8px; font-size:12px; }
  #file-list { flex:1; overflow-y:auto; padding:4px 0; }
  #file-list::-webkit-scrollbar { width:4px; }
  #file-list::-webkit-scrollbar-thumb { background:#333; border-radius:2px; }
  .file-item { padding:7px 12px; cursor:pointer; display:flex; align-items:center; gap:6px; border-left:2px solid transparent; transition:background 0.1s; }
  .file-item:hover { background:#222; }
  .file-item.active { background:var(--accent-dim); border-left-color:var(--accent); }
  .file-item .check { color:#4caf50; font-size:11px; min-width:14px; cursor:pointer; border-radius:3px; text-align:center; padding:1px 2px; }
  .file-item .check:hover { background:rgba(76,175,80,0.15); }
  .file-item .check.unchecked { color:var(--border); }
  .file-item .check.unchecked:hover { color:#4caf50; background:rgba(76,175,80,0.1); }
  #approve-all-wrap { padding:6px 12px; border-top:1px solid var(--border); }
  .file-item .ftype { font-size:9px; color:var(--text-dim); background:#2a2a2a; border-radius:2px; padding:1px 4px; white-space:nowrap; }
  .file-item .fname { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; cursor:text; }
  .file-item .fsize { font-family:var(--mono); font-size:10px; color:var(--text-dim); white-space:nowrap; }
  .aem-badge { font-size:9px; border-radius:2px; padding:1px 4px; white-space:nowrap; flex-shrink:0; font-family:var(--mono); }
  .aem-badge.ok { color:#4caf50; }
  .aem-badge.fail { color:#ff6b6b; }
  .aem-badge.uploading { color:var(--text-dim); animation:pulse 1s ease-in-out infinite; }
  @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.3} }
  .fname-input { flex:1; background:transparent; border:none; border-bottom:1px solid var(--accent); color:var(--text); padding:0 2px; font-size:12px; outline:none; min-width:0; cursor:text; }
  #sidebar-footer { padding:10px 12px; border-top:1px solid var(--border); display:flex; flex-direction:column; gap:6px; }
  #output-label { font-size:11px; color:var(--text-dim); }
  .output-row { display:flex; gap:6px; }
  .output-row #output-input { flex:1; }

  /* BUTTONS */
  .btn { background:var(--panel2); border:1px solid var(--border); border-radius:4px; color:var(--text); padding:6px 10px; font-size:12px; cursor:pointer; transition:background 0.15s,border-color 0.15s; white-space:nowrap; }
  .btn:hover { background:#2e2e2e; border-color:#444; }
  .btn.primary { background:var(--accent-dim); border-color:var(--accent); color:#fff; }
  .btn.primary:hover { background:#1e4a7a; }
  .btn.full { width:100%; text-align:center; }
  .btn.success { background:#1a3a1a; border-color:#4caf50; color:#4caf50; }
  .btn.success:hover { background:#1f4a1f; }
  .btn:disabled { opacity:0.4; cursor:default; pointer-events:none; }

  /* MAIN */
  #main { flex:1; display:flex; flex-direction:column; overflow:hidden; }
  #media-area { flex:1; display:flex; overflow:hidden; position:relative; min-height:0; }
  .media-panel { flex:1; display:flex; flex-direction:column; overflow:hidden; position:relative; min-width:0; }
  .media-panel + .media-panel { border-left:1px solid var(--border); }
  .media-label { padding:6px 12px; background:var(--panel); border-bottom:1px solid var(--border); display:flex; align-items:center; gap:8px; font-family:var(--mono); font-size:11px; color:var(--text-dim); min-height:30px; flex-shrink:0; }
  .media-label .lname { color:var(--text); }
  .media-container { flex:1; overflow:hidden; display:flex; align-items:center; justify-content:center; background:#0a0a0a; position:relative; min-height:0; }
  .media-container img { max-width:100%; max-height:100%; object-fit:contain; display:block; pointer-events:none; user-select:none; cursor:crosshair; }
  .media-container video { max-width:100%; max-height:100%; object-fit:contain; display:block; outline:none; }

  #saving-badge { position:absolute; left:50%; top:12px; transform:translateX(-50%); background:rgba(0,0,0,0.8); border:1px solid var(--border); border-radius:6px; padding:4px 12px; font-family:var(--mono); font-size:13px; color:#4caf50; pointer-events:none; white-space:nowrap; z-index:5; }
  #saving-badge.warn { color:#ff9800; }

  /* MAGNIFIER */
  #magnifier { position:fixed; display:none; pointer-events:none; z-index:1000; border:1.5px solid rgba(255,255,255,0.2); border-radius:5px; box-shadow:0 4px 24px rgba(0,0,0,0.7); overflow:hidden; background:#000; flex-direction:column; }
  #magnifier.visible { display:flex; }
  #mag-panels { display:flex; }
  #mag-divider { width:1px; background:rgba(255,255,255,0.2); flex-shrink:0; }
  #mag-labels { display:flex; background:rgba(0,0,0,0.6); }
  .mag-label { flex:1; text-align:center; font-family:var(--mono); font-size:9px; color:rgba(255,255,255,0.45); padding:2px 0; letter-spacing:0.05em; }
  .mag-label + .mag-label { border-left:1px solid rgba(255,255,255,0.1); }

  /* VIDEO TRANSPORT */
  #video-bar { display:flex; align-items:center; gap:10px; padding:8px 14px; background:var(--panel); border-top:1px solid var(--border); flex-shrink:0; }
  #vid-play-btn { background:var(--panel2); border:1px solid var(--border); border-radius:50%; color:var(--text); width:30px; height:30px; font-size:12px; cursor:pointer; display:flex; align-items:center; justify-content:center; flex-shrink:0; transition:background 0.1s; }
  #vid-play-btn:hover { background:#2e2e2e; }
  #vid-scrubber-wrap { flex:1; }
  #vid-scrubber-wrap input[type=range] { width:100%; }

  /* NAV */
  #nav-bar { display:flex; align-items:center; justify-content:center; gap:16px; padding:8px; background:var(--panel); border-top:1px solid var(--border); flex-shrink:0; }
  .nav-arrow { background:var(--panel2); border:1px solid var(--border); border-radius:4px; color:var(--text); width:32px; height:32px; font-size:16px; cursor:pointer; display:flex; align-items:center; justify-content:center; transition:background 0.1s; }
  .nav-arrow:hover { background:#2e2e2e; }
  .nav-arrow:disabled { opacity:0.3; cursor:default; }
  #nav-counter { font-family:var(--mono); font-size:12px; color:var(--text-dim); min-width:60px; text-align:center; }

  /* CONTROLS */
  #controls-bar { background:var(--panel); border-top:1px solid var(--border); padding:10px 16px; display:flex; align-items:center; gap:16px; flex-wrap:wrap; flex-shrink:0; }
  .ctrl-group { display:flex; align-items:center; gap:8px; }
  .ctrl-label { font-size:11px; color:var(--text-dim); white-space:nowrap; }
  .ctrl-sep { width:1px; height:20px; background:var(--border); }
  .ctrl-spacer { flex:1; }
  .toggle { position:relative; width:36px; height:20px; }
  .toggle input { opacity:0; width:0; height:0; }
  .toggle-slider { position:absolute; inset:0; background:#333; border-radius:10px; cursor:pointer; transition:background 0.2s; }
  .toggle-slider::before { content:''; position:absolute; width:14px; height:14px; left:3px; top:3px; background:#888; border-radius:50%; transition:transform 0.2s,background 0.2s; }
  .toggle input:checked + .toggle-slider { background:var(--accent-dim); }
  .toggle input:checked + .toggle-slider::before { transform:translateX(16px); background:var(--accent); }
  input[type=range] { -webkit-appearance:none; width:100px; height:4px; background:#333; border-radius:2px; outline:none; cursor:pointer; }
  input[type=range]::-webkit-slider-thumb { -webkit-appearance:none; width:14px; height:14px; background:var(--accent); border-radius:50%; cursor:pointer; }
  input[type=range]:disabled { opacity:0.3; cursor:default; }
  .range-val { font-family:var(--mono); font-size:11px; color:var(--text); min-width:20px; }
  .seg { display:flex; background:#111; border:1px solid var(--border); border-radius:4px; overflow:hidden; }
  .seg-opt { padding:4px 10px; font-size:11px; cursor:pointer; color:var(--text-dim); border:none; background:transparent; transition:background 0.1s,color 0.1s; }
  .seg-opt.active { background:var(--accent-dim); color:#fff; }

  /* ERROR / MODAL / SPINNER */
  #error-banner { background:#3a0000; border-bottom:1px solid #660000; color:#ff6b6b; padding:10px 16px; font-size:12px; display:none; flex-shrink:0; }
  #modal-overlay { position:fixed; inset:0; background:rgba(0,0,0,0.75); display:none; align-items:center; justify-content:center; z-index:2000; }
  #modal-overlay.open { display:flex; }
  #modal { background:var(--panel); border:1px solid var(--border); border-radius:8px; max-width:800px; width:92%; max-height:80vh; display:flex; flex-direction:column; overflow:hidden; }
  #modal-header { padding:14px 18px; border-bottom:1px solid var(--border); display:flex; align-items:center; justify-content:space-between; }
  #modal-title { font-size:14px; font-weight:600; }
  #modal-body { overflow-y:auto; padding:16px 18px; }
  #modal-footer { padding:12px 18px; border-top:1px solid var(--border); display:flex; justify-content:flex-end; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th { text-align:left; padding:6px 8px; font-family:var(--mono); font-size:10px; color:var(--text-dim); border-bottom:1px solid var(--border); white-space:nowrap; }
  td { padding:6px 8px; border-bottom:1px solid #1e1e1e; font-family:var(--mono); font-size:11px; }
  tr.fail td { color:#ff6b6b; background:rgba(255,0,0,0.05); }
  .spinner { display:inline-block; width:14px; height:14px; border:2px solid #333; border-top-color:var(--accent); border-radius:50%; animation:spin 0.6s linear infinite; vertical-align:middle; }
  @keyframes spin { to { transform:rotate(360deg); } }
  #empty-state { flex:1; display:flex; align-items:center; justify-content:center; color:var(--text-dim); font-size:13px; }
  .warn-label { font-size:10px; color:#ff9800; font-family:var(--mono); }

  /* DRAG & DROP */
  #sidebar.drag-over #sidebar-header { background:#1a2a3a; border-bottom-color:var(--accent); }
  #drop-overlay { position:absolute; inset:0; display:none; align-items:center; justify-content:center; flex-direction:column; gap:10px; background:rgba(26,58,90,0.55); border:2px dashed var(--accent); border-radius:4px; pointer-events:none; z-index:20; color:var(--accent); font-size:14px; font-weight:500; }
  #drop-overlay.visible { display:flex; }
</style>
</head>
<body>
<div id="error-banner"></div>
<div id="app">

  <!-- SIDEBAR -->
  <div id="sidebar">
    <div id="sidebar-header">
      <button class="btn full" id="load-btn" onclick="openMedia()">Open Files or Folder…</button>
      <button class="btn full" style="margin-top:6px" onclick="loadFigmaExports()">Load Figma Exports</button>
      <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:10px">
        <div style="font-size:10px;color:var(--text-dim);margin-bottom:6px;text-transform:uppercase;letter-spacing:0.4px">AEM Upload</div>
        <input id="aem-url" type="text" placeholder="http://aem-host/api/assets" style="width:100%;background:var(--panel2);border:1px solid var(--border);border-radius:4px;color:var(--text);padding:5px 7px;font-size:11px;margin-bottom:4px" />
        <input id="aem-folder" type="text" placeholder="DAM folder, e.g. /content/dam/brand" style="width:100%;background:var(--panel2);border:1px solid var(--border);border-radius:4px;color:var(--text);padding:5px 7px;font-size:11px;margin-bottom:4px" />
        <div style="display:flex;gap:0;margin-bottom:4px;background:#111;border:1px solid var(--border);border-radius:4px;overflow:hidden">
          <button id="auth-tab-basic" onclick="setAuthTab('basic')" style="flex:1;padding:4px;font-size:10px;border:none;cursor:pointer;background:var(--accent-dim);color:#fff">Basic</button>
          <button id="auth-tab-bearer" onclick="setAuthTab('bearer')" style="flex:1;padding:4px;font-size:10px;border:none;cursor:pointer;background:transparent;color:var(--text-dim)">Bearer Token</button>
        </div>
        <div id="auth-basic" style="display:flex;gap:4px;margin-bottom:6px">
          <input id="aem-user" type="text" placeholder="Username" style="flex:1;background:var(--panel2);border:1px solid var(--border);border-radius:4px;color:var(--text);padding:5px 7px;font-size:11px" />
          <input id="aem-pass" type="password" placeholder="Password" style="flex:1;background:var(--panel2);border:1px solid var(--border);border-radius:4px;color:var(--text);padding:5px 7px;font-size:11px" />
        </div>
        <div id="auth-bearer" style="display:none;margin-bottom:6px">
          <textarea id="aem-token" placeholder="Paste Bearer token (from Cloud Manager or Developer Console)" style="width:100%;height:64px;background:var(--panel2);border:1px solid var(--border);border-radius:4px;color:var(--text);padding:5px 7px;font-size:10px;font-family:var(--mono);resize:none"></textarea>
          <div style="font-size:9px;color:var(--text-dim);margin-top:2px">Cloud Manager → environment → Local dev access token, or Adobe Developer Console service account token.</div>
        </div>
        <button class="btn full" id="aem-push-btn" onclick="pushToAEM()" style="background:#1a3a2a;border-color:#4caf50;color:#4caf50">Push Approved to AEM</button>
        <div id="aem-status" style="font-size:10px;color:var(--text-dim);margin-top:5px;word-break:break-word"></div>
      </div>
    </div>
    <div id="file-list"></div>
    <div id="approve-all-wrap">
      <button class="btn full" id="approve-all-btn" onclick="approveAll()">Approve All</button>
    </div>
    <div id="sidebar-footer">
      <div id="output-label">Export output folder</div>
      <div class="output-row">
        <input id="output-input" type="text" placeholder="/path/to/output" />
        <button class="btn" title="Browse for folder" onclick="browseFolder('output-input')">&#128193;</button>
      </div>
      <button class="btn full primary" id="export-btn" onclick="exportApproved()" disabled>Export Approved</button>
    </div>
  </div>

  <!-- MAIN -->
  <div id="main">
    <div id="media-area">
      <div id="drop-overlay">
        <svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5">
          <path d="M3 7a2 2 0 012-2h3.5L10 7h9a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z"/>
          <line x1="12" y1="11" x2="12" y2="17"/><polyline points="9 14 12 11 15 14"/>
        </svg>
        Drop files or a folder
      </div>
      <div id="empty-state">Drop PNG/video files or a folder, or use the sidebar</div>

      <!-- Original panel -->
      <div class="media-panel" id="orig-panel" style="display:none">
        <div class="media-label">
          <span>ORIGINAL</span>
          <span class="lname" id="orig-name">—</span>
          <span id="orig-size" style="font-family:var(--mono)">—</span>
        </div>
        <div class="media-container" id="orig-container">
          <img id="orig-img" src="" alt="original" style="display:none" />
          <video id="orig-vid" muted loop style="display:none"></video>
        </div>
      </div>

      <div id="saving-badge" style="display:none">↓ 0%</div>

      <!-- Preview panel -->
      <div class="media-panel" id="prev-panel" style="display:none">
        <div class="media-label">
          <span id="prev-label-type">PREVIEW</span>
          <span class="lname" id="prev-name">—</span>
          <span id="prev-size" style="font-family:var(--mono)">—</span>
          <span id="prev-warn" class="warn-label"></span>
          <span id="prev-spinner" style="display:none"><span class="spinner"></span></span>
        </div>
        <div class="media-container" id="prev-container">
          <img id="prev-img" src="" alt="preview" style="display:none" />
          <video id="prev-vid" muted loop style="display:none"></video>
        </div>
      </div>
    </div>

    <!-- VIDEO TRANSPORT (shown only for video files) -->
    <div id="video-bar" style="display:none">
      <button id="vid-play-btn" onclick="toggleVideoPlayback()">&#9654;</button>
      <div id="vid-scrubber-wrap">
        <input type="range" id="vid-scrubber" min="0" max="1000" value="0" step="1"
               oninput="onScrub(this.value)" />
      </div>
      <span id="vid-time" style="font-family:var(--mono);font-size:11px;color:var(--text-dim);white-space:nowrap">0:00 / 0:00</span>
    </div>

    <!-- NAV -->
    <div id="nav-bar" style="display:none">
      <button class="nav-arrow" id="btn-prev" onclick="navigate(-1)">&#8592;</button>
      <span id="nav-counter">1 / 1</span>
      <button class="nav-arrow" id="btn-next" onclick="navigate(1)">&#8594;</button>
    </div>

    <!-- CONTROLS -->
    <div id="controls-bar" style="display:none">
      <!-- Image-only controls -->
      <div class="ctrl-group" id="ctrl-lossless-group">
        <span class="ctrl-label">Lossless</span>
        <label class="toggle">
          <input type="checkbox" id="ctrl-lossless" onchange="onSettingsChange()" />
          <span class="toggle-slider"></span>
        </label>
      </div>

      <!-- Shared: Quality -->
      <div class="ctrl-group">
        <span class="ctrl-label">Quality</span>
        <input type="range" id="ctrl-quality" min="0" max="100" value="80"
               oninput="document.getElementById('val-quality').textContent=this.value"
               onchange="onSettingsChange()" />
        <span class="range-val" id="val-quality">80</span>
      </div>

      <!-- Shared: Effort -->
      <div class="ctrl-group">
        <span class="ctrl-label" id="effort-label">Compression effort</span>
        <input type="range" id="ctrl-effort" min="0" max="6" value="4"
               oninput="document.getElementById('val-effort').textContent=this.value"
               onchange="onSettingsChange()" />
        <span class="range-val" id="val-effort">4</span>
      </div>

      <!-- Image-only: Desktop/Mobile -->
      <div class="ctrl-group" id="ctrl-target-group">
        <span class="ctrl-label">Target</span>
        <div class="seg" id="seg-target">
          <button class="seg-opt active" data-val="desktop" onclick="setTarget('desktop')">Desktop</button>
          <button class="seg-opt" data-val="mobile" onclick="setTarget('mobile')">Mobile</button>
        </div>
      </div>

      <!-- Video-only: Audio -->
      <div class="ctrl-group" id="ctrl-audio-group" style="display:none">
        <span class="ctrl-label">Audio</span>
        <label class="toggle">
          <input type="checkbox" id="ctrl-audio" checked onchange="onSettingsChange()" />
          <span class="toggle-slider"></span>
        </label>
      </div>

      <div class="ctrl-spacer"></div>
      <button class="btn" onclick="applyToAll()">Apply edit to all</button>
      <button class="btn primary" id="approve-btn" onclick="approveAndAdvance()">Approve</button>
    </div>
  </div>
</div>

<div id="magnifier">
  <div id="mag-panels">
    <canvas id="mag-orig" width="200" height="200"></canvas>
    <div id="mag-divider"></div>
    <canvas id="mag-prev" width="200" height="200"></canvas>
  </div>
  <div id="mag-labels">
    <span class="mag-label">ORIGINAL</span>
    <span class="mag-label">PREVIEW</span>
  </div>
</div>

<div id="modal-overlay">
  <div id="modal">
    <div id="modal-header"><span id="modal-title">Export Summary</span></div>
    <div id="modal-body">
      <table>
        <thead><tr>
          <th>Filename</th><th>Type</th><th>Original</th><th>Exported</th>
          <th>Saving</th><th>Quality</th><th>Status</th>
        </tr></thead>
        <tbody id="summary-body"></tbody>
      </table>
    </div>
    <div id="modal-footer"><button class="btn primary" onclick="closeModal()">Close</button></div>
  </div>
</div>

<script>
// ---- STATE ----
const state = {
  files: [], settings: {}, approved: new Set(),
  currentIdx: -1, folderPath: '',
  previewDebounce: null, previewCache: {},
  aemStatus: {},
};

function isVideo(f) { return f && f.fileType === 'video'; }
function currentFile() { return state.files[state.currentIdx] || null; }

function defaultSettings(fileType = 'image', target = 'desktop') {
  if (fileType === 'video') return { quality: target === 'mobile' ? 60 : 75, effort: 4, audio: true, target };
  return { lossless: false, quality: target === 'mobile' ? 65 : 80, effort: 4, target };
}

function fmtBytes(b) {
  if (b == null) return '—';
  if (b < 1024) return b + ' B';
  if (b < 1024*1024) return (b/1024).toFixed(1) + ' KB';
  return (b/(1024*1024)).toFixed(2) + ' MB';
}

function showError(msg) {
  const el = document.getElementById('error-banner');
  if (msg) { el.textContent = msg; el.style.display = 'block'; }
  else { el.style.display = 'none'; }
}

function settingsKey(name, s) {
  return JSON.stringify({name, ...s});
}

// ---- LOAD ----
function applyLoadedFiles(files, suggestedOutput) {
  state.files = files;
  state.settings = {};
  state.approved.clear();
  state.previewCache = {};
  state.aemStatus = {};
  state.files.forEach(f => { state.settings[f.name] = defaultSettings(f.fileType); });
  renderFileList();
  if (state.files.length > 0) {
    selectItem(0);
    document.getElementById('nav-bar').style.display = '';
    document.getElementById('controls-bar').style.display = '';
    document.getElementById('export-btn').disabled = false;
    if (!document.getElementById('output-input').value && suggestedOutput)
      document.getElementById('output-input').value = suggestedOutput;
  }
}

async function loadFigmaExports() {
  showError('');
  try {
    const res  = await fetch('/load-figma-exports');
    const data = await res.json();
    if (data.error) { showError(data.error); return; }
    state.folderPath = data.folder_path || '';
    applyLoadedFiles(data.files, data.suggested_output);
    // Auto-approve all files on load so they're ready for export/AEM push.
    approveAll();
  } catch(e) { showError('Failed to load Figma exports: ' + e.message); }
}

async function openMedia() {
  showError('');
  const btn = document.getElementById('load-btn');
  btn.disabled = true; btn.textContent = 'Opening…';
  try {
    const res = await fetch('/browse-open');
    const data = await res.json();
    if (data.error) { showError(data.error); return; }
    if (!data.files || data.files.length === 0) return; // user cancelled
    state.folderPath = data.folder_path || '';
    applyLoadedFiles(data.files, data.suggested_output);
  } catch(e) { showError('Failed to open: ' + e.message); }
  finally { btn.disabled = false; btn.textContent = 'Open Files or Folder…'; }
}

async function loadDroppedFiles(paths) {
  state.folderPath = '';
  showError('');
  try {
    const res = await fetch('/load-files', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({files: paths})
    });
    const data = await res.json();
    if (data.error) { showError(data.error); return; }
    const firstDir = data.files[0].fullPath.replace(/\/[^/]+$/, '') + '/exported';
    applyLoadedFiles(data.files, firstDir);
  } catch(e) { showError('Failed to load files: ' + e.message); }
}

// ---- FILE LIST ----
function renderFileList() {
  const list = document.getElementById('file-list');
  list.innerHTML = '';
  const allApproved = state.files.length > 0 && state.files.every(f => state.approved.has(f.name));
  const btn = document.getElementById('approve-all-btn');
  if (btn) {
    btn.textContent = allApproved ? 'Deselect All' : 'Approve All';
    btn.className   = allApproved ? 'btn full success' : 'btn full';
  }
  state.files.forEach((f, i) => {
    const approved = state.approved.has(f.name);
    const aemSt = state.aemStatus[f.name];
    const aemBadge = aemSt === 'ok'        ? '<span class="aem-badge ok">↑✓</span>'
                   : aemSt === 'fail'      ? '<span class="aem-badge fail">↑✗</span>'
                   : aemSt === 'uploading' ? '<span class="aem-badge uploading">↑…</span>'
                   : '';
    const el = document.createElement('div');
    el.className = 'file-item' + (i === state.currentIdx ? ' active' : '');
    el.innerHTML = `
      <span class="check ${approved ? '' : 'unchecked'}" title="${approved ? 'Unapprove' : 'Approve'}">${approved ? '✓' : '○'}</span>
      <span class="ftype">${f.fileType === 'video' ? 'VID' : 'IMG'}</span>
      <span class="fname" title="Click to rename">${f.name}</span>
      <span class="fsize">${fmtBytes(f.origSizeBytes)}</span>
      ${aemBadge}`;
    el.querySelector('.check').addEventListener('click', e => {
      e.stopPropagation();
      if (state.approved.has(f.name)) state.approved.delete(f.name);
      else state.approved.add(f.name);
      state._approveAllActive = false;
      renderFileList();
    });
    el.querySelector('.fname').addEventListener('click', e => {
      e.stopPropagation();
      startRename(i, el.querySelector('.fname'));
    });
    el.onclick = () => selectItem(i);
    list.appendChild(el);
  });
}

function startRename(idx, fnameEl) {
  const f = state.files[idx];
  if (!f) return;
  const oldName = f.name;
  const inp = document.createElement('input');
  inp.type = 'text';
  inp.className = 'fname-input';
  inp.value = oldName;
  fnameEl.replaceWith(inp);
  inp.focus();
  inp.select();

  let committed = false;
  function commit() {
    if (committed) return;
    committed = true;
    const newName = inp.value.trim();
    if (newName && newName !== oldName) {
      f.name = newName;
      if (state.settings[oldName] !== undefined) {
        state.settings[newName] = state.settings[oldName];
        delete state.settings[oldName];
      }
      if (state.approved.has(oldName)) {
        state.approved.delete(oldName);
        state.approved.add(newName);
      }
      if (state.aemStatus[oldName] !== undefined) {
        state.aemStatus[newName] = state.aemStatus[oldName];
        delete state.aemStatus[oldName];
      }
    }
    renderFileList();
  }

  inp.addEventListener('blur', commit);
  inp.addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); inp.blur(); }
    if (e.key === 'Escape') { committed = true; renderFileList(); }
  });
}

// ---- SELECT / NAV ----
function selectItem(idx) {
  if (idx < 0 || idx >= state.files.length) return;
  state.currentIdx = idx;
  renderFileList();
  updateNavButtons();

  const f = state.files[idx];
  document.getElementById('orig-name').textContent = f.name;
  document.getElementById('orig-size').textContent = fmtBytes(f.origSizeBytes);
  document.getElementById('prev-name').textContent = f.name;
  document.getElementById('nav-counter').textContent = (idx+1) + ' / ' + state.files.length;

  const srcUrl = f.fullPath
    ? '/serve-file?path=' + encodeURIComponent(f.fullPath)
    : '/serve-file?folder=' + encodeURIComponent(state.folderPath) + '&name=' + encodeURIComponent(f.name);

  // Show correct media elements
  const origImg = document.getElementById('orig-img');
  const prevImg = document.getElementById('prev-img');

  if (isVideo(f)) {
    origImg.style.display = 'none'; origVidEl.style.display = '';
    prevImg.style.display = 'none'; prevVidEl.style.display = '';
    origVidEl.src = srcUrl; origVidEl.load();
    prevVidEl.src = ''; prevVidEl.load();
    document.getElementById('prev-label-type').textContent = 'MP4 PREVIEW (10s clip)';
    setVideoBarVisible(true);
  } else {
    origImg.style.display = ''; origVidEl.style.display = 'none';
    prevImg.style.display = ''; prevVidEl.style.display = 'none';
    origImg.src = srcUrl;
    prevImg.src = '';
    document.getElementById('prev-label-type').textContent = 'WEBP PREVIEW';
    setVideoBarVisible(false);
  }

  document.getElementById('prev-size').textContent = '—';
  document.getElementById('prev-warn').textContent = '';
  document.getElementById('saving-badge').textContent = '…';
  document.getElementById('empty-state').style.display = 'none';
  document.getElementById('orig-panel').style.display = '';
  document.getElementById('prev-panel').style.display = '';
  document.getElementById('saving-badge').style.display = '';

  loadCurrentSettings();
  requestPreview();
}

function navigate(dir) { selectItem(state.currentIdx + dir); }

function updateNavButtons() {
  document.getElementById('btn-prev').disabled = state.currentIdx <= 0;
  document.getElementById('btn-next').disabled = state.currentIdx >= state.files.length - 1;
}

// ---- SETTINGS ----
function loadCurrentSettings() {
  const f = currentFile(); if (!f) return;
  const s = state.settings[f.name];
  const vid = isVideo(f);

  // Show/hide controls
  document.getElementById('ctrl-lossless-group').style.display = vid ? 'none' : '';
  document.getElementById('ctrl-target-group').style.display   = vid ? 'none' : '';
  document.getElementById('ctrl-audio-group').style.display    = vid ? ''     : 'none';

  document.getElementById('ctrl-quality').value = s.quality;
  document.getElementById('val-quality').textContent = s.quality;
  document.getElementById('ctrl-effort').value  = s.effort;
  document.getElementById('val-effort').textContent  = s.effort;

  if (vid) {
    document.getElementById('ctrl-audio').checked = s.audio !== false;
  } else {
    document.getElementById('ctrl-lossless').checked = !!s.lossless;
    setTarget(s.target, false);
    updateQualityState();
  }
}

function readCurrentSettings() {
  const f = currentFile();
  const vid = isVideo(f);
  const q = parseInt(document.getElementById('ctrl-quality').value);
  const e = parseInt(document.getElementById('ctrl-effort').value);
  if (vid) return { quality: q, effort: e, audio: document.getElementById('ctrl-audio').checked, target: 'desktop' };
  return {
    lossless: document.getElementById('ctrl-lossless').checked,
    quality: q, effort: e,
    target: document.querySelector('.seg-opt.active').dataset.val,
  };
}

function updateQualityState() {
  document.getElementById('ctrl-quality').disabled = document.getElementById('ctrl-lossless').checked;
}

function setTarget(val, triggerChange = true) {
  document.querySelectorAll('.seg-opt').forEach(b => b.classList.toggle('active', b.dataset.val === val));
  if (triggerChange) onSettingsChange();
}

function onSettingsChange() {
  updateQualityState();
  const f = currentFile(); if (!f) return;
  state.settings[f.name] = readCurrentSettings();
  clearTimeout(state.previewDebounce);
  state.previewDebounce = setTimeout(requestPreview, 350);
}

// ---- PREVIEW ----
async function requestPreview() {
  const f = currentFile(); if (!f) return;
  if (isVideo(f)) await requestVideoPreview(f);
  else await requestImagePreview(f);
}

async function requestImagePreview(f) {
  const s = state.settings[f.name];
  const key = settingsKey(f.name, s);
  if (state.previewCache[key]) { applyImagePreview(state.previewCache[key], f.origSizeBytes); return; }

  document.getElementById('prev-spinner').style.display = '';
  document.getElementById('prev-warn').textContent = '';
  try {
    const res = await fetch('/preview-image', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ folder: state.folderPath, filename: f.name, fullPath: f.fullPath || null, settings: s })
    });
    const data = await res.json();
    if (data.error) { showError(data.error); return; }
    const entry = { dataUrl: 'data:image/webp;base64,' + data.data, size: data.size, warned: data.warned, qualityUsed: data.quality_used };
    state.previewCache[key] = entry;
    if (data.quality_used !== null && data.quality_used !== s.quality) {
      state.settings[f.name].quality = data.quality_used;
      document.getElementById('ctrl-quality').value = data.quality_used;
      document.getElementById('val-quality').textContent = data.quality_used;
    }
    applyImagePreview(entry, f.origSizeBytes);
  } catch(e) { showError('Preview error: ' + e.message); }
  finally { document.getElementById('prev-spinner').style.display = 'none'; }
}

function applyImagePreview(entry, origBytes) {
  document.getElementById('prev-img').src = entry.dataUrl;
  document.getElementById('prev-size').textContent = fmtBytes(entry.size);
  if (entry.warned) document.getElementById('prev-warn').textContent = '⚠ quality stepped down';
  updateSavingBadge(entry.size, origBytes, entry.warned);
}

async function requestVideoPreview(f) {
  const s = state.settings[f.name];
  const key = settingsKey(f.name, s);
  if (state.previewCache[key]) { applyVideoPreview(state.previewCache[key], f); return; }

  document.getElementById('prev-spinner').style.display = '';
  document.getElementById('prev-warn').textContent = '';
  document.getElementById('prev-size').textContent = '…';

  try {
    const res = await fetch('/preview-video', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ folder: state.folderPath, filename: f.name, fullPath: f.fullPath || null, settings: s })
    });
    const data = await res.json();
    if (data.error) { showError(data.error); return; }
    state.previewCache[key] = data;
    applyVideoPreview(data, f);
  } catch(e) { showError('Video preview error: ' + e.message); }
  finally { document.getElementById('prev-spinner').style.display = 'none'; }
}

function applyVideoPreview(data, f) {
  const vid = document.getElementById('prev-vid');
  const wasPlaying = !origVidEl.paused;
  const currentT   = origVidEl.currentTime;
  vid.src = '/temp-video/' + data.clip_id + '?t=' + Date.now();
  vid.load();
  vid.addEventListener('canplay', () => {
    vid.currentTime = Math.min(currentT, vid.duration || 0);
    if (wasPlaying) vid.play().catch(()=>{});
  }, { once: true });
  document.getElementById('prev-size').textContent = fmtBytes(data.clip_size) + ' (10s clip)';
  const estFull = data.duration > 0 ? Math.round(data.clip_size * (data.duration / Math.min(data.duration, 10))) : data.clip_size;
  updateSavingBadge(estFull, f.origSizeBytes, false);
}

function updateSavingBadge(newSize, origSize, warned) {
  const pct = Math.round((1 - newSize / origSize) * 100);
  const badge = document.getElementById('saving-badge');
  badge.textContent = (pct >= 0 ? '↓ ' : '↑ ') + Math.abs(pct) + '%';
  badge.className = warned ? 'warn' : '';
}

// ---- APPROVE ----
function approveAndAdvance() {
  const f = currentFile(); if (!f) return;
  state.approved.add(f.name);
  renderFileList();
  if (state.currentIdx < state.files.length - 1) navigate(1);
}

function approveAll() {
  const allApproved = state.files.length > 0 && state.files.every(f => state.approved.has(f.name));
  if (allApproved) {
    // Deselect: restore only the files that were approved before approve-all was clicked
    state.approved = new Set(state._preApproveAll || []);
    state._preApproveAll = null;
  } else {
    // Approve all: snapshot current approvals first
    state._preApproveAll = new Set(state.approved);
    state.files.forEach(f => state.approved.add(f.name));
  }
  renderFileList();
}

function applyToAll() {
  const s = readCurrentSettings();
  const f = currentFile();
  state.files.forEach(fi => {
    if (fi.fileType === f.fileType) state.settings[fi.name] = {...s};
  });
}

// ---- EXPORT ----
async function exportApproved() {
  const outputFolder = document.getElementById('output-input').value.trim();
  if (!outputFolder) { showError('Please set an export output folder.'); return; }
  if (state.approved.size === 0) { showError('No files approved for export.'); return; }
  showError('');

  const items = [];
  state.approved.forEach(name => {
    const f = state.files.find(x => x.name === name);
    items.push({ filename: name, fileType: f.fileType, fullPath: f ? (f.fullPath || null) : null, settings: state.settings[name] });
  });

  const btn = document.getElementById('export-btn');
  btn.disabled = true; btn.textContent = 'Exporting…';
  try {
    const res = await fetch('/export-all', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ folder: state.folderPath, output_folder: outputFolder, items })
    });
    const data = await res.json();
    if (data.error) { showError(data.error); return; }
    showExportModal(data.results);
  } catch(e) { showError('Export error: ' + e.message); }
  finally { btn.disabled = false; btn.textContent = 'Export Approved'; }
}

function showExportModal(results) {
  const tbody = document.getElementById('summary-body');
  tbody.innerHTML = '';
  results.forEach(r => {
    const tr = document.createElement('tr');
    tr.className = r.success ? 'ok' : 'fail';
    const pct = r.success ? Math.round((1 - r.exported_bytes / r.orig_bytes) * 100) + '%' : '—';
    const qual = r.lossless ? 'lossless' : (r.quality_used != null ? r.quality_used : '—');
    tr.innerHTML = `
      <td>${r.filename}</td><td>${r.file_type || '—'}</td>
      <td>${fmtBytes(r.orig_bytes)}</td>
      <td>${r.success ? fmtBytes(r.exported_bytes) : '—'}</td>
      <td>${pct}</td><td>${qual}</td>
      <td>${r.success ? (r.warned ? '⚠ quality stepped' : '✓') : '✗ ' + (r.error || 'failed')}</td>`;
    tbody.appendChild(tr);
  });
  document.getElementById('modal-overlay').classList.add('open');
}
function closeModal() { document.getElementById('modal-overlay').classList.remove('open'); }

// ---- BROWSE FOLDER ----
async function browseFolder() {
  try {
    const res = await fetch('/browse-folder');
    const data = await res.json();
    if (data.path) document.getElementById('output-input').value = data.path;
  } catch(e) { showError('Browse error: ' + e.message); }
}

// ---- MAGNIFIER (images only) ----
// ---- MAGNIFIER (dual: original + preview side by side) ----
const mag        = document.getElementById('magnifier');
const magOrigCtx = document.getElementById('mag-orig').getContext('2d');
const magPrevCtx = document.getElementById('mag-prev').getContext('2d');
const ZOOM = 2, MAG_SIZE = 200;

function drawMagCanvas(ctx, imgEl, normX, normY) {
  ctx.clearRect(0, 0, MAG_SIZE, MAG_SIZE);
  if (!imgEl || !imgEl.src || imgEl.naturalWidth === 0 || imgEl.style.display === 'none') return;
  const rect = imgEl.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  // Crop MAG_SIZE/ZOOM *display* pixels, converted to natural pixels for this image.
  // This gives true ZOOM-× magnification relative to the screen on both sides,
  // regardless of each image's natural resolution.
  const cw = (MAG_SIZE / ZOOM) * (imgEl.naturalWidth  / rect.width);
  const ch = (MAG_SIZE / ZOOM) * (imgEl.naturalHeight / rect.height);
  const sx = normX * imgEl.naturalWidth;
  const sy = normY * imgEl.naturalHeight;
  ctx.drawImage(imgEl, sx - cw/2, sy - ch/2, cw, ch, 0, 0, MAG_SIZE, MAG_SIZE);
}

function showMag(clientX, clientY, normX, normY) {
  const origImg = document.getElementById('orig-img');
  const prevImg = document.getElementById('prev-img');
  drawMagCanvas(magOrigCtx, origImg, normX, normY);
  drawMagCanvas(magPrevCtx, prevImg, normX, normY);

  // Total width = two canvases + 1px divider
  const magW = MAG_SIZE * 2 + 1;
  const magH = MAG_SIZE + 16; // +16 for label bar
  mag.classList.add('visible');
  // Always anchor to the LEFT of the cursor; only fall back right if clipped
  let lx = clientX - magW - 18;
  if (lx < 4) lx = clientX + 18;
  let ly = clientY + 18;
  if (ly + magH > window.innerHeight - 4) ly = clientY - magH - 18;
  mag.style.left = lx + 'px';
  mag.style.top  = ly + 'px';
}

function hideMag() { mag.classList.remove('visible'); }

function setupMag(cid, iid) {
  const container = document.getElementById(cid);
  const imgEl     = document.getElementById(iid);
  container.addEventListener('mousemove', e => {
    if (!imgEl.src || imgEl.naturalWidth === 0 || imgEl.style.display === 'none') { hideMag(); return; }
    const rect = imgEl.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    if (mx < 0 || my < 0 || mx > rect.width || my > rect.height) { hideMag(); return; }
    showMag(e.clientX, e.clientY, mx / rect.width, my / rect.height);
  });
  container.addEventListener('mouseleave', hideMag);
}
setupMag('orig-container', 'orig-img');
setupMag('prev-container', 'prev-img');

// ---- VIDEO SYNC ----
const origVidEl = document.getElementById('orig-vid');
const prevVidEl = document.getElementById('prev-vid');
let isSyncing = false;   // guard against event loops
let scrubbing = false;

function syncFrom(leader, follower) {
  if (isSyncing) return;
  isSyncing = true;
  if (Math.abs(follower.currentTime - leader.currentTime) > 0.25)
    follower.currentTime = leader.currentTime;
  isSyncing = false;
}

// Keep both in sync while playing
origVidEl.addEventListener('timeupdate', () => { syncFrom(origVidEl, prevVidEl); updateScrubber(origVidEl); });
prevVidEl.addEventListener('timeupdate', () => { syncFrom(prevVidEl, origVidEl); });

// Mirror play/pause across both
origVidEl.addEventListener('play',  () => { if (!isSyncing && prevVidEl.src) { isSyncing=true; prevVidEl.play().catch(()=>{}); isSyncing=false; } updatePlayBtn(false); });
origVidEl.addEventListener('pause', () => { if (!isSyncing) { isSyncing=true; prevVidEl.pause(); isSyncing=false; } updatePlayBtn(true); });
prevVidEl.addEventListener('play',  () => { if (!isSyncing && origVidEl.src) { isSyncing=true; origVidEl.play().catch(()=>{}); isSyncing=false; } });
prevVidEl.addEventListener('pause', () => { if (!isSyncing) { isSyncing=true; origVidEl.pause(); isSyncing=false; } });

// Update scrubber display
function updateScrubber(v) {
  if (scrubbing || !v.duration) return;
  const scrubber = document.getElementById('vid-scrubber');
  scrubber.value = Math.round((v.currentTime / v.duration) * 1000);
  document.getElementById('vid-time').textContent = fmtTime(v.currentTime) + ' / ' + fmtTime(v.duration);
}

function fmtTime(s) {
  if (!isFinite(s)) return '0:00';
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return m + ':' + String(sec).padStart(2, '0');
}

function onScrub(val) {
  scrubbing = true;
  const t = (val / 1000) * (origVidEl.duration || 0);
  origVidEl.currentTime = t;
  if (prevVidEl.src) prevVidEl.currentTime = t;
  if (origVidEl.duration)
    document.getElementById('vid-time').textContent = fmtTime(t) + ' / ' + fmtTime(origVidEl.duration);
  scrubbing = false;
}

function updatePlayBtn(paused) {
  document.getElementById('vid-play-btn').innerHTML = paused ? '&#9654;' : '&#9646;&#9646;';
}

function toggleVideoPlayback() {
  if (origVidEl.paused) {
    origVidEl.play().catch(()=>{});
  } else {
    origVidEl.pause();
  }
}

// Show/hide video bar when switching items
function setVideoBarVisible(visible) {
  document.getElementById('video-bar').style.display = visible ? '' : 'none';
  if (!visible) { origVidEl.pause(); prevVidEl.pause(); }
  else { updatePlayBtn(true); document.getElementById('vid-scrubber').value = 0; document.getElementById('vid-time').textContent = '0:00 / 0:00'; }
}

// ---- KEYBOARD ----
document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT') return;
  if (e.key === 'ArrowLeft') navigate(-1);
  if (e.key === 'ArrowRight') navigate(1);
});

// ---- DRAG & DROP ----
(function() {
  let dragCounter = 0;
  function onDragEnter(e) { e.preventDefault(); dragCounter++; document.getElementById('drop-overlay').classList.add('visible'); document.getElementById('sidebar').classList.add('drag-over'); }
  function onDragOver(e) { e.preventDefault(); e.dataTransfer.dropEffect='copy'; }
  function onDragLeave(e) { if (--dragCounter <= 0) { dragCounter=0; document.getElementById('drop-overlay').classList.remove('visible'); document.getElementById('sidebar').classList.remove('drag-over'); } }
  async function onDrop(e) {
    e.preventDefault(); dragCounter=0;
    document.getElementById('drop-overlay').classList.remove('visible');
    document.getElementById('sidebar').classList.remove('drag-over');
    const dtFiles = [...e.dataTransfer.files];
    const uriRaw = e.dataTransfer.getData('text/uri-list') || e.dataTransfer.getData('text/plain') || '';
    const uriPaths = uriRaw.split('\n').map(l=>l.trim()).filter(l=>l.startsWith('file://')&&!l.startsWith('#'))
      .map(l=>{ try{return decodeURIComponent(new URL(l).pathname);}catch(_){return null;} }).filter(Boolean);
    console.log('[drop] uriPaths:', uriPaths, '| dtFiles:', dtFiles.map(f=>f.name));
    if (uriPaths.length > 0) {
      const mediaExts = ['png','jpg','jpeg','webp','tiff','tif','bmp','gif','mp4','mov','avi','mkv','m4v','webm','wmv'];
      const mediaPaths = uriPaths.filter(p => mediaExts.includes(p.split('.').pop().toLowerCase()));
      if (mediaPaths.length > 0) {
        loadDroppedFiles(mediaPaths);
      } else if (uriPaths.length === 1) {
        // Single path with no recognised media extension — treat as a folder
        state.folderPath = uriPaths[0];
        showError('');
        try {
          const res = await fetch('/load-media', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({folder: uriPaths[0]}) });
          const data = await res.json();
          if (data.error) { showError(data.error); return; }
          applyLoadedFiles(data.files, uriPaths[0] + '/exported');
        } catch(e) { showError('Failed to load: ' + e.message); }
      } else {
        showError('Drop PNG/video files, or a single folder.');
      }
    } else {
      showError('Drag and drop is blocked by your browser. Please type or paste your folder path into the input above.');
    }
  }
  document.addEventListener('dragenter', onDragEnter);
  document.addEventListener('dragover',  onDragOver);
  document.addEventListener('dragleave', onDragLeave);
  document.addEventListener('drop',      onDrop);
})();

// ---- FIGMA AUTO-LOAD POLLING ----
(function() {
  var pollInterval = null;
  var lastCount = 0;

  function startPolling() {
    if (pollInterval) return;
    pollInterval = setInterval(async function() {
      try {
        var res  = await fetch('/figma-exports-status');
        var data = await res.json();
        if (data.ready && data.count !== lastCount) {
          lastCount = data.count;
          await loadFigmaExports();
        }
      } catch(e) {}
    }, 2000);
  }

  window.addEventListener('load', startPolling);
})();

// ---- AEM AUTH TAB ----
let _authTab = 'basic';
function setAuthTab(tab) {
  _authTab = tab;
  document.getElementById('auth-basic').style.display  = tab === 'basic'  ? '' : 'none';
  document.getElementById('auth-bearer').style.display = tab === 'bearer' ? '' : 'none';
  document.getElementById('auth-tab-basic').style.background  = tab === 'basic'  ? 'var(--accent-dim)' : 'transparent';
  document.getElementById('auth-tab-bearer').style.background = tab === 'bearer' ? 'var(--accent-dim)' : 'transparent';
  document.getElementById('auth-tab-basic').style.color  = tab === 'basic'  ? '#fff' : 'var(--text-dim)';
  document.getElementById('auth-tab-bearer').style.color = tab === 'bearer' ? '#fff' : 'var(--text-dim)';
}

// ---- AEM PUSH ----
async function pushToAEM() {
  const aemUrl    = document.getElementById('aem-url').value.trim();
  const aemFolder = document.getElementById('aem-folder').value.trim();
  const statusEl  = document.getElementById('aem-status');

  const aemUser  = _authTab === 'basic'  ? document.getElementById('aem-user').value.trim()  : '';
  const aemPass  = _authTab === 'basic'  ? document.getElementById('aem-pass').value          : '';
  const aemToken = _authTab === 'bearer' ? document.getElementById('aem-token').value.trim()  : '';

  if (!aemUrl)    { statusEl.style.color = '#ff9800'; statusEl.textContent = 'Enter the AEM API URL.'; return; }
  if (!aemFolder) { statusEl.style.color = '#ff9800'; statusEl.textContent = 'Enter the DAM folder path.'; return; }
  if (_authTab === 'basic'  && !aemUser)  { statusEl.style.color = '#ff9800'; statusEl.textContent = 'Enter AEM username.'; return; }
  if (_authTab === 'bearer' && !aemToken) { statusEl.style.color = '#ff9800'; statusEl.textContent = 'Paste a Bearer token.'; return; }
  if (state.approved.size === 0) { statusEl.style.color = '#ff9800'; statusEl.textContent = 'Approve files first.'; return; }

  const items = [];
  state.approved.forEach(name => {
    const f = state.files.find(x => x.name === name);
    if (f) items.push({ name, fullPath: f.fullPath || null, folder: state.folderPath, settings: state.settings[name] || {} });
  });

  // Mark all as uploading while the request is in flight
  items.forEach(item => { state.aemStatus[item.name] = 'uploading'; });
  renderFileList();

  const btn = document.getElementById('aem-push-btn');
  btn.disabled = true; btn.textContent = 'Pushing…';
  statusEl.style.color = 'var(--text-dim)'; statusEl.textContent = 'Converting and uploading ' + items.length + ' file(s) to AEM…';

  try {
    const res = await fetch('/push-to-aem', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ aem_url: aemUrl, aem_folder: aemFolder, username: aemUser, password: aemPass, bearer_token: aemToken, items })
    });
    const data = await res.json();
    if (data.error) {
      items.forEach(item => { state.aemStatus[item.name] = 'fail'; });
      renderFileList();
      statusEl.style.color = '#ff6b6b'; statusEl.textContent = '✗ ' + data.error;
    } else {
      data.results.forEach(r => { state.aemStatus[r.name] = r.success ? 'ok' : 'fail'; });
      renderFileList();
      const ok  = data.results.filter(r => r.success).length;
      const bad = data.results.length - ok;
      statusEl.style.color = bad ? '#ff9800' : '#4caf50';
      statusEl.textContent = '✓ ' + ok + ' uploaded as WebP' + (bad ? ', ' + bad + ' failed' : '') + '.';
    }
  } catch(e) {
    items.forEach(item => { state.aemStatus[item.name] = 'fail'; });
    renderFileList();
    statusEl.style.color = '#ff6b6b';
    statusEl.textContent = '✗ ' + e.message;
  } finally {
    btn.disabled = false; btn.textContent = 'Push Approved to AEM';
  }
}

// ---- STARTUP CHECK ----
window.addEventListener('load', async () => {
  const res = await fetch('/check');
  const data = await res.json();
  if (!data.cwebp_ok) showError('cwebp not found at /opt/homebrew/bin/cwebp — image export will fail. Run: brew install webp');
  if (!data.ffmpeg_ok) showError((document.getElementById('error-banner').textContent ? ' | ' : '') + 'ffmpeg not found at /opt/homebrew/bin/ffmpeg — video export will fail. Run: brew install ffmpeg');
  if (!data.cwebp_ok || !data.ffmpeg_ok) document.getElementById('load-btn').disabled = true;
});
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template_string(HTML)


@app.route("/check")
def check():
    def probe(path):
        try:
            r = subprocess.run([path, "-version"], capture_output=True, timeout=5)
            return r.returncode == 0
        except Exception:
            return False
    # ffmpeg uses -version not -version for exit 0; ffprobe too
    def probe_ff(path):
        try:
            r = subprocess.run([path, "-version"], capture_output=True, timeout=5)
            return r.returncode == 0
        except Exception:
            return False
    cwebp_ok  = probe(CWEBP_PATH)
    ffmpeg_ok = probe_ff(FFMPEG_PATH)
    def probe_avif():
        try:
            r = subprocess.run(
                [FFMPEG_PATH, "-y", "-f", "lavfi", "-i", "color=c=black:size=4x4:duration=0.1",
                 "-frames:v", "1", "-c:v", "libsvtav1", "/tmp/_probe_avif.avif"],
                capture_output=True, timeout=15)
            return r.returncode == 0
        except Exception:
            return False
    avif_ok = probe_avif()
    print(f"[check] cwebp={cwebp_ok} ffmpeg={ffmpeg_ok} avif={avif_ok}")
    return jsonify({"cwebp_ok": cwebp_ok, "ffmpeg_ok": ffmpeg_ok, "avif_ok": avif_ok})


@app.route("/serve-file")
def serve_file():
    import io
    abs_path = request.args.get("path", "")
    if abs_path:
        path = Path(abs_path)
    else:
        folder = request.args.get("folder", "")
        name   = request.args.get("name", "")
        path   = Path(folder) / name
    if not path.exists():
        abort(404)
    ext = path.suffix.lower()
    # Browsers can't render TIFF natively — convert to PNG via Pillow for display
    if ext in (".tiff", ".tif"):
        from PIL import Image
        img = Image.open(str(path))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return send_file(buf, mimetype="image/png")
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
                ".mp4": "video/mp4", ".mov": "video/mp4", ".avi": "video/x-msvideo",
                ".mkv": "video/x-matroska", ".m4v": "video/mp4",
                ".webm": "video/webm", ".wmv": "video/x-ms-wmv"}
    mime = mime_map.get(ext, "application/octet-stream")
    return send_file(str(path), mimetype=mime)


@app.route("/temp-video/<clip_id>")
def temp_video(clip_id):
    # Sanitise — only alphanumeric + hyphens
    safe_id = "".join(c for c in clip_id if c.isalnum() or c == "-")
    p = TEMP_DIR / (safe_id + ".mp4")
    if not p.exists():
        abort(404)
    return send_file(str(p), mimetype="video/mp4", conditional=True)


def file_entry(p: Path) -> dict:
    ext = p.suffix.lower()
    ft  = "video" if ext in VIDEO_EXTS else "image"
    return {"name": p.name, "origSizeBytes": p.stat().st_size, "fullPath": str(p), "fileType": ft}


@app.route("/load-media", methods=["POST"])
def load_media():
    data   = request.json
    folder = data.get("folder", "").strip()
    p      = Path(folder)
    if not p.exists() or not p.is_dir():
        return jsonify({"error": f"Folder not found: {folder}"})
    files = [file_entry(f) for f in sorted(p.iterdir()) if f.is_file() and f.suffix.lower() in MEDIA_EXTS]
    if not files:
        return jsonify({"error": "No supported image or video files found in that folder."})
    return jsonify({"files": files})


@app.route("/load-files", methods=["POST"])
def load_files():
    data  = request.json
    paths = data.get("files", [])
    files = []
    for fp in paths:
        p = Path(fp)
        if p.exists() and p.suffix.lower() in MEDIA_EXTS:
            files.append(file_entry(p))
    if not files:
        return jsonify({"error": "No valid PNG or video files found in the dropped items."})
    return jsonify({"files": files})


@app.route("/resolve-drop", methods=["POST"])
def resolve_drop():
    data  = request.json
    names = data.get("names", [])
    if not names:
        return jsonify({"error": "No filenames received."})
    home       = Path.home()
    candidates = [home / d for d in ["Desktop", "Downloads", "Documents", "Pictures", "Movies"]]
    extra      = []
    for c in candidates:
        try: extra += [p for p in c.iterdir() if p.is_dir()]
        except PermissionError: pass
    candidates += extra
    found = []
    for name in names:
        if Path(name).suffix.lower() not in MEDIA_EXTS:
            continue
        for directory in candidates:
            candidate = directory / name
            if candidate.exists():
                found.append(file_entry(candidate))
                break
    if not found:
        return jsonify({"error": "Could not locate dropped files. Use the folder path input instead."})
    suggested = str(Path(found[0]["fullPath"]).parent / "exported")
    return jsonify({"files": found, "suggested_output": suggested})


# ---------------------------------------------------------------------------
# IMAGE CONVERSION
# ---------------------------------------------------------------------------

def run_cwebp(input_path, output_path, settings):
    cmd = [CWEBP_PATH, "-metadata", "icc"]
    if settings.get("lossless"):
        cmd.append("-lossless")
    else:
        cmd.extend(["-q", str(int(settings.get("quality", 80)))])
    cmd.extend(["-m", str(int(settings.get("effort", 4)))])
    cmd.extend([input_path, "-o", output_path])
    return subprocess.run(cmd, capture_output=True, timeout=60)


def run_ffmpeg_image(input_path, output_path, quality, fmt):
    """Encode a still image to AVIF or JPEG via system ffmpeg."""
    cmd = [FFMPEG_PATH, "-y", "-i", input_path]
    if fmt == "avif":
        crf = max(1, round(63 - (quality / 100) * 62))
        cmd += ["-c:v", "libsvtav1", "-crf", str(crf), "-b:v", "0", output_path]
    elif fmt == "jpeg":
        qv = max(1, round(31 - (quality / 100) * 30))
        cmd += ["-c:v", "mjpeg", "-q:v", str(qv), output_path]
    return subprocess.run(cmd, capture_output=True, timeout=120)


def _run_ffmpeg_convert(input_path, suffix, mime, fmt, quality):
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp_path = tmp.name
    try:
        proc = run_ffmpeg_image(input_path, tmp_path, quality, fmt)
        if proc.returncode != 0:
            return {"error": proc.stderr.decode(errors="replace")[-300:]}
        raw = open(tmp_path, "rb").read()
        return {"data": base64.b64encode(raw).decode(), "size": len(raw),
                "warned": False, "quality_used": quality, "format": fmt, "mime": mime}
    finally:
        try: os.unlink(tmp_path)
        except OSError: pass


MOBILE_MAX_PX = 900

def maybe_resize_for_mobile(input_path, settings):
    """
    If target is 'mobile', resize the image so neither dimension exceeds
    MOBILE_MAX_PX, preserving aspect ratio with LANCZOS resampling.
    Returns (path_to_use, temp_path_to_clean_or_None).
    """
    if settings.get("target") != "mobile":
        return input_path, None
    try:
        from PIL import Image
        img = Image.open(input_path)
        w, h = img.size
        if w <= MOBILE_MAX_PX and h <= MOBILE_MAX_PX:
            return input_path, None          # already small enough
        img.thumbnail((MOBILE_MAX_PX, MOBILE_MAX_PX), Image.LANCZOS)
        # Write to a temp file in the same format cwebp can read
        suffix = Path(input_path).suffix.lower() or ".png"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as t:
            resized_path = t.name
        img.save(resized_path)
        return resized_path, resized_path
    except Exception as e:
        print(f"[resize] warning: {e} — using original")
        return input_path, None


def convert_image_with_limit(input_path, settings):
    s   = dict(settings)
    MB  = 1024 * 1024
    warned = False

    # Resize for mobile before encoding
    src_path, resize_tmp = maybe_resize_for_mobile(input_path, s)

    with tempfile.NamedTemporaryFile(suffix=".webp", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        for _ in range(35):
            proc = run_cwebp(src_path, tmp_path, s)
            if proc.returncode != 0:
                return {"error": proc.stderr.decode(errors="replace")}
            size = os.path.getsize(tmp_path)
            if size <= MB or s.get("lossless"):
                break
            q = int(s.get("quality", 80)) - 3
            if q < 0: warned = True; break
            s["quality"] = q; warned = True
        with open(tmp_path, "rb") as fh:
            raw = fh.read()
        return {"data": base64.b64encode(raw).decode(), "size": len(raw),
                "warned": warned, "quality_used": None if s.get("lossless") else int(s.get("quality", 80))}
    finally:
        try: os.unlink(tmp_path)
        except OSError: pass
        if resize_tmp:
            try: os.unlink(resize_tmp)
            except OSError: pass


def _fit_under(convert_fn, target_bytes):
    """Binary-search quality to produce output ≤ target_bytes."""
    lo, hi, best, last = 5, 100, None, None
    for _ in range(9):
        if lo > hi: break
        mid = (lo + hi) // 2
        result = convert_fn(mid)
        last = result
        if "error" in result: return result
        if result["size"] <= target_bytes:
            best = dict(result); best["quality_used"] = mid; lo = mid + 1
        else:
            hi = mid - 1
    if best: return best
    r = dict(last) if last else convert_fn(5)
    r["warned"] = True
    return r


def convert_image(input_path, settings):
    """Dispatch to WebP / AVIF / JPEG with optional fit-under-KB binary search."""
    fmt       = settings.get("format", "webp").lower()
    quality   = int(settings.get("quality", 80))
    target_kb = settings.get("target_kb")

    if fmt == "webp":
        if target_kb:
            result = _fit_under(
                lambda q: convert_image_with_limit(input_path, {**settings, "quality": q}),
                int(target_kb) * 1024
            )
        else:
            result = convert_image_with_limit(input_path, settings)
        if "error" not in result:
            result.setdefault("format", "webp")
            result.setdefault("mime", "image/webp")
        return result

    suffix = ".avif" if fmt == "avif" else ".jpg"
    mime   = "image/avif" if fmt == "avif" else "image/jpeg"
    if target_kb:
        return _fit_under(
            lambda q: _run_ffmpeg_convert(input_path, suffix, mime, fmt, q),
            int(target_kb) * 1024
        )
    return _run_ffmpeg_convert(input_path, suffix, mime, fmt, quality)


# The AEM push converts with this same function, so its uploads match the Export button byte for byte.
aem_mcp.set_converter(convert_image)


@app.route("/preview-image", methods=["POST"])
def preview_image():
    data       = request.json
    input_path = data.get("fullPath") or str(Path(data["folder"]) / data["filename"])
    if not os.path.exists(input_path):
        return jsonify({"error": f"File not found: {input_path}"})
    return jsonify(convert_image(input_path, data.get("settings", {})))


# ---------------------------------------------------------------------------
# VIDEO CONVERSION
# ---------------------------------------------------------------------------

def get_duration(input_path):
    """Return video duration in seconds via ffprobe, or 0 on failure."""
    try:
        r = subprocess.run(
            [FFPROBE_PATH, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", input_path],
            capture_output=True, timeout=15)
        return float(r.stdout.decode().strip())
    except Exception:
        return 0


def build_ffmpeg_cmd(input_path, output_path, settings, clip_seconds=None, preview_only=False):
    crf     = quality_to_crf(int(settings.get("quality", 75)))
    effort  = int(settings.get("effort", 4))
    preset  = VIDEO_PRESETS[max(0, min(6, effort))]
    audio   = settings.get("audio", True)

    cmd = [FFMPEG_PATH, "-y", "-i", input_path]
    if clip_seconds:
        cmd += ["-t", str(clip_seconds)]
    if preview_only:
        preset = "ultrafast"   # always fast for preview
    # Scale down to 1080p max height (never upscale); keep even width for libx264
    cmd += ["-vf", "scale=-2:min(ih\\,1080)"]
    cmd += ["-c:v", "libx264", "-crf", str(crf), "-preset", preset,
            "-movflags", "+faststart", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd.append(output_path)
    return cmd


@app.route("/preview-video", methods=["POST"])
def preview_video():
    data       = request.json
    input_path = data.get("fullPath") or str(Path(data.get("folder","")) / data.get("filename",""))
    if not os.path.exists(input_path):
        return jsonify({"error": f"File not found: {input_path}"})
    settings = data.get("settings", {})
    duration = get_duration(input_path)
    clip_secs = min(10, duration) if duration > 0 else 10

    clip_id  = str(uuid.uuid4())
    out_path = str(TEMP_DIR / (clip_id + ".mp4"))
    cmd = build_ffmpeg_cmd(input_path, out_path, settings, clip_seconds=clip_secs, preview_only=True)
    print(f"[preview-video] {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        if proc.returncode != 0:
            return jsonify({"error": proc.stderr.decode(errors="replace")[-500:]})
        clip_size = os.path.getsize(out_path)
        return jsonify({"clip_id": clip_id, "clip_size": clip_size, "duration": duration})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Video preview timed out."})
    except Exception as e:
        return jsonify({"error": str(e)})


# ---------------------------------------------------------------------------
# EXPORT ALL
# ---------------------------------------------------------------------------

@app.route("/export-all", methods=["POST"])
def export_all():
    data          = request.json
    folder        = data.get("folder", "")
    output_folder = data.get("output_folder", "")
    items         = data.get("items", [])

    out_dir = Path(output_folder)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return jsonify({"error": f"Cannot create output folder: {e}"})

    results = []
    for item in items:
        fname      = item["filename"]
        ft         = item.get("fileType", "image")
        settings   = item["settings"]
        input_path = item.get("fullPath") or str(Path(folder) / fname)
        orig_bytes = os.path.getsize(input_path) if os.path.exists(input_path) else 0

        try:
            if ft == "video":
                out_name   = Path(fname).stem + ".mp4"
                output_path= str(out_dir / out_name)
                duration   = get_duration(input_path)
                cmd = build_ffmpeg_cmd(input_path, output_path, settings)
                print(f"[export-video] {' '.join(cmd)}")
                proc = subprocess.run(cmd, capture_output=True, timeout=600)
                if proc.returncode != 0:
                    results.append({"filename": fname, "file_type": "video", "orig_bytes": orig_bytes,
                                    "success": False, "error": proc.stderr.decode(errors="replace")[-300:]})
                else:
                    exp_bytes = os.path.getsize(output_path)
                    results.append({"filename": fname, "file_type": "video", "orig_bytes": orig_bytes,
                                    "exported_bytes": exp_bytes, "quality_used": quality_to_crf(settings.get("quality",75)),
                                    "lossless": False, "warned": False, "success": True})
            else:
                _fmt = settings.get("format", "webp").lower()
                _ext = {"webp": ".webp", "avif": ".avif", "jpeg": ".jpg"}.get(_fmt, ".webp")
                output_path = str(out_dir / (Path(fname).stem + _ext))
                result = convert_image(input_path, settings)
                if "error" in result:
                    results.append({"filename": fname, "file_type": "image", "orig_bytes": orig_bytes,
                                    "success": False, "error": result["error"]})
                else:
                    with open(output_path, "wb") as fh:
                        fh.write(base64.b64decode(result["data"]))
                    results.append({"filename": fname, "file_type": "image", "orig_bytes": orig_bytes,
                                    "exported_bytes": result["size"], "quality_used": result["quality_used"],
                                    "lossless": settings.get("lossless", False), "warned": result["warned"], "success": True})
        except Exception as e:
            results.append({"filename": fname, "file_type": ft, "orig_bytes": orig_bytes,
                            "success": False, "error": str(e)})

    return jsonify({"results": results})


# ---------------------------------------------------------------------------
# FIGMA PLUGIN RECEIVER
# ---------------------------------------------------------------------------

@app.route("/receive-from-figma", methods=["POST"])
def receive_from_figma():
    data      = request.json
    cell_name = data.get("cellName", "unknown")
    png_b64   = data.get("pngBase64", "")

    if not png_b64:
        return jsonify({"error": "No image data received"})

    try:
        png_bytes = base64.b64decode(png_b64)
    except Exception as e:
        return jsonify({"error": f"Invalid base64: {e}"})

    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)

    safe_name = "".join(c for c in cell_name if c.isalnum() or c in "-_.")
    out_path  = FIGMA_INCOMING_DIR / (safe_name + ".png")
    out_path.write_bytes(png_bytes)
    _record_figma_source(out_path.name, data)

    png_kb = max(1, round(len(png_bytes) / 1024))
    print(f"[receive-from-figma] {safe_name}.png  {png_kb}KB saved")
    return jsonify({"webp_kb": png_kb, "saving_pct": 0})


figma_batch_ready = False

@app.route("/clear-figma-exports", methods=["POST"])
def clear_figma_exports():
    global figma_batch_ready
    figma_batch_ready = False
    if FIGMA_INCOMING_DIR.exists():
        shutil.rmtree(FIGMA_INCOMING_DIR)
    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    print("[clear-figma-exports] folder cleared for new batch")
    return jsonify({"ok": True})

@app.route("/figma-exports-complete", methods=["POST"])
def figma_exports_complete():
    global figma_batch_ready
    figma_batch_ready = True
    count = sum(1 for f in FIGMA_INCOMING_DIR.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXTS) if FIGMA_INCOMING_DIR.exists() else 0
    print(f"[figma-exports-complete] batch ready — {count} file(s)")
    return jsonify({"ok": True})

@app.route("/figma-exports-status")
def figma_exports_status():
    count = sum(1 for f in FIGMA_INCOMING_DIR.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXTS) if FIGMA_INCOMING_DIR.exists() else 0
    return jsonify({"ready": figma_batch_ready, "count": count})


def _detect_video_ext(raw: bytes) -> str | None:
    """Return '.mp4', '.webm', '.mov' if bytes look like a video, else None."""
    if len(raw) < 12:
        return None
    # WebM / MKV: starts with EBML marker
    if raw[:4] == b'\x1a\x45\xdf\xa3':
        return ".webm"
    # MP4 / MOV: 'ftyp' box at offset 4
    if raw[4:8] == b'ftyp':
        brand = raw[8:12]
        if brand in (b'qt  ', b'MSNV', b'msnv'):
            return ".mov"
        return ".mp4"
    # Some MP4s start with 'moov' or 'mdat' directly
    if raw[4:8] in (b'moov', b'mdat', b'free', b'wide'):
        return ".mp4"
    return None


@app.route("/receive-figma-asset", methods=["POST"])
def receive_figma_asset():
    """Accept an image or video from the plugin's 'scan from selection' flow.

    Body: { name: str, pngBase64: str, assetType?: 'image'|'video' }
    Returns: { name, fullPath, origSizeBytes, fileType }
    """
    data      = request.json or {}
    name      = data.get("name", "asset")
    raw_b64   = data.get("pngBase64", "")
    hint_type = data.get("assetType", "image")
    if not raw_b64:
        return jsonify({"error": "no image data"})
    try:
        raw_bytes = base64.b64decode(raw_b64)
    except Exception as e:
        return jsonify({"error": f"invalid base64: {e}"})

    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    safe_stem = "".join(c for c in name if c.isalnum() or c in "-_. ")
    safe_stem = safe_stem.strip().replace(" ", "-") or "asset"

    # Detect actual content type from magic bytes.
    # 'video_placeholder' means the plugin exported a PNG still of a video frame;
    # the actual video file will be uploaded separately by the user.
    video_ext = _detect_video_ext(raw_bytes)
    if video_ext:
        ext       = video_ext
        file_type = "video"
    elif hint_type == "video_placeholder":
        ext       = ".png"
        file_type = "video_placeholder"   # still frame; UI will prompt for source video
    else:
        ext       = ".png"
        file_type = "image"

    candidate = FIGMA_INCOMING_DIR / (safe_stem + ext)
    counter = 1
    while candidate.exists():
        candidate = FIGMA_INCOMING_DIR / (f"{safe_stem}-{counter}{ext}")
        counter += 1
    candidate.write_bytes(raw_bytes)
    _record_figma_source(candidate.name, data)
    print(f"[receive-figma-asset] {candidate.name}  {round(len(raw_bytes)/1024)}KB  ({file_type})")
    return jsonify({"name": candidate.name, "fullPath": str(candidate),
                    "origSizeBytes": len(raw_bytes), "fileType": file_type})


@app.route("/load-figma-exports")
def load_figma_exports():
    if not FIGMA_INCOMING_DIR.exists() or not any(FIGMA_INCOMING_DIR.iterdir()):
        return jsonify({"error": "No Figma exports yet — click Send to Tool in the plugin first."})
    files = [file_entry(f) for f in sorted(FIGMA_INCOMING_DIR.iterdir())
             if f.is_file() and f.suffix.lower() in MEDIA_EXTS]
    if not files:
        return jsonify({"error": "No files found in the Figma Exports folder."})
    return jsonify({
        "files": files,
        "folder_path": str(FIGMA_INCOMING_DIR),
        "suggested_output": str(FIGMA_INCOMING_DIR / "exported"),
    })


# ---------------------------------------------------------------------------
# AEM UPLOAD
# ---------------------------------------------------------------------------

@app.route("/get-aem-config")
def get_aem_config():
    return jsonify(aem_config)


@app.route("/save-aem-config", methods=["POST"])
def save_aem_config():
    global aem_config
    data = request.json or {}
    # Only persist non-secret fields; credentials are never stored server-side
    for key in ("aem_url", "aem_folder", "aem_author"):
        if key in data:
            aem_config[key] = data[key]
    _save_config({"aem_config": aem_config})
    return jsonify({"ok": True})


@app.route("/push-to-aem", methods=["POST"])
def push_to_aem():
    """
    Upload approved PNG files to AEM DAM via the Assets HTTP API.
    AEM endpoint: PUT {aem_url}/{aem_folder}/{filename}
    """
    if _requests_lib is None:
        return jsonify({"error": "Python 'requests' package not installed. Run: pip install requests"})

    req_lib = _requests_lib
    data         = request.json
    # aem_url falls back to saved config if not provided by caller
    aem_url      = (data.get("aem_url") or aem_config.get("aem_url") or "").rstrip("/")
    aem_folder   = (data.get("aem_folder") or "").strip()
    username     = data.get("username", "")
    password     = data.get("password", "")
    items        = data.get("items", [])

    if not aem_url:
        return jsonify({"error": "aem_url is required"})
    if not items:
        return jsonify({"error": "No files to upload"})

    # Ensure folder path starts with /
    if aem_folder and not aem_folder.startswith("/"):
        aem_folder = "/" + aem_folder

    results = []
    auth    = (username, password) if username and password else None
    extra_headers = {}

    for item in items:
        fname    = item.get("name", "")
        fpath    = item.get("fullPath") or str(Path(item.get("folder", "")) / fname)
        settings = item.get("settings", {})
        p = Path(fpath)

        if not p.exists():
            results.append({"name": fname, "success": False, "error": "File not found"})
            continue

        # Convert images to WebP; extract first frame from videos and upload as WebP
        if p.suffix.lower() in VIDEO_EXTS:
            # Extract first frame with ffmpeg → PNG → pass through convert_image
            frame_path = TEMP_DIR / (p.stem + "_frame.png")
            try:
                subprocess.run(
                    [FFMPEG_PATH, "-y", "-i", str(p), "-vframes", "1", "-q:v", "2", str(frame_path)],
                    capture_output=True, timeout=30, check=True
                )
            except Exception as fe:
                results.append({"name": fname, "success": False, "error": f"Frame extract failed: {fe}"})
                continue
            conv = convert_image(str(frame_path), settings)
            frame_path.unlink(missing_ok=True)
        else:
            conv = convert_image(str(p), settings)

        if "error" in conv:
            results.append({"name": fname, "success": False, "error": conv["error"]})
            continue
        upload_bytes = base64.b64decode(conv["data"])
        _cfmt = conv.get("format", "webp")
        _cext = {"webp": ".webp", "avif": ".avif", "jpeg": ".jpg"}.get(_cfmt, ".webp")
        upload_name  = Path(fname).stem + _cext
        content_type = conv.get("mime", "image/webp")

        asset_url = aem_url.rstrip("/") + aem_folder.rstrip("/") + "/" + upload_name

        try:
            resp = req_lib.put(
                asset_url,
                data=upload_bytes,
                auth=auth,
                headers={"Content-Type": content_type, **extra_headers},
                timeout=120,
            )
            if resp.status_code in (200, 201):
                results.append({"name": fname, "success": True, "status": resp.status_code})
            else:
                results.append({"name": fname, "success": False,
                                "error": f"HTTP {resp.status_code}: {resp.text[:200]}"})
        except Exception as e:
            results.append({"name": fname, "success": False, "error": str(e)})

    return jsonify({"results": results})


# ---------------------------------------------------------------------------
# AEM VIA THE AEM CONNECTOR (Adobe's AEM Content MCP server, Adobe ID sign-in)
# Flow: sign in → check (plan: nothing is written) → the person confirms → push → poll status.
# See aem_mcp.py for how it works and its guardrails.
# ---------------------------------------------------------------------------

def _aem_call(fn):
    try:
        return jsonify(fn())
    except aem_mcp.NotSignedIn as e:
        return jsonify({"error": str(e), "needsSignIn": True, **aem_mcp.status()})
    except aem_mcp.PushError as e:
        return jsonify({"error": str(e)})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Something went wrong in the export tool: {e}"})


@app.route("/aem/status")
def aem_status():
    def run():
        return {**aem_mcp.status(),
                "environments": aem_mcp.known_environments(),
                "defaultAuthor": aem_mcp.DEFAULT_AUTHOR,
                "savedAuthor": aem_config.get("aem_author") or "",
                "savedFolder": aem_config.get("aem_folder") or ""}
    return _aem_call(run)


@app.route("/aem/sign-in", methods=["POST"])
def aem_sign_in():
    return _aem_call(aem_mcp.start_sign_in)


@app.route("/aem/sign-out", methods=["POST"])
def aem_sign_out():
    def run():
        aem_mcp.sign_out()
        return aem_mcp.status()
    return _aem_call(run)


@app.route("/aem/environments")
def aem_environments():
    return _aem_call(lambda: {"environments": aem_mcp.environments()})


@app.route("/aem/tools")
def aem_tools():
    """What the AEM connector actually offers, to see whether any tool can take file content."""
    def run():
        return {"tools": [{"name": n,
                           "takes": sorted((t.get("inputSchema") or {}).get("properties") or {}),
                           "about": (t.get("description") or "")[:160]}
                          for n, t in sorted(aem_mcp.tools().items())]}
    return _aem_call(run)


def _incoming_file(name: str):
    """The export on disk for a file name from the plugin's list, or None. Never leaves the exports folder."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = FIGMA_INCOMING_DIR / name
    return p if p.is_file() else None


@app.route("/aem/plan", methods=["POST"])
def aem_plan():
    def run():
        data    = request.json or {}
        author  = (data.get("author") or "").strip()
        folder  = (data.get("folder") or "").strip()
        sources = _figma_sources()
        items   = []
        for it in data.get("items") or []:
            name   = str(it.get("name") or "")
            source = sources.get(Path(name).stem) or {}
            local  = _incoming_file(name)
            items.append({
                "name": name,
                # What the server recorded when the file arrived wins: the UI's map is only by name.
                "nodeId": source.get("nodeId") or it.get("nodeId") or "",
                "scale": source.get("scale") or it.get("scale") or 1,
                "rounded": source.get("rounded", False),
                "isVideo": bool(it.get("isVideo")),
                "localPath": str(local) if local else None,
                "settings": it.get("settings") or {},
            })
        plan = aem_mcp.build_plan(author, folder, data.get("fileKey"), data.get("figmaToken"), items,
                                  fmt=data.get("format", "webp"))
        aem_config.update({"aem_author": plan["author"], "aem_folder": plan["folder"]})
        _save_config({"aem_config": aem_config})
        return plan
    return _aem_call(run)


@app.route("/aem/push", methods=["POST"])
def aem_push():
    return _aem_call(lambda: aem_mcp.start_push((request.json or {}).get("planId") or ""))


@app.route("/aem/push-status")
def aem_push_status():
    return _aem_call(lambda: aem_mcp.get_plan(request.args.get("planId") or ""))


# ---------------------------------------------------------------------------
# BROWSE FOLDER
# ---------------------------------------------------------------------------

@app.route("/browse-open")
def browse_open():
    """
    Two-step AppleScript: ask Files or Folder, then open the right picker.
    Reliable because it uses the same mechanism as the working output-folder browse.
    """
    script = r"""
tell me to activate
try
    set choice to button returned of (display dialog "Open files or a folder?" ¬
        buttons {"Cancel", "Choose Folder", "Choose Files"} ¬
        default button "Choose Files" with icon note)

    if choice is "Choose Files" then
        set theFiles to choose file with prompt "Select images or videos" ¬
            with multiple selections allowed
        set out to "files" & linefeed
        repeat with f in theFiles
            set out to out & POSIX path of f & linefeed
        end repeat
        return out

    else if choice is "Choose Folder" then
        set theFolder to choose folder with prompt "Select a folder containing media"
        return "folder" & linefeed & POSIX path of theFolder
    end if

on error
    return "cancelled"
end try
"""
    try:
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=120)
        lines = [l.strip() for l in r.stdout.strip().splitlines() if l.strip()]

        if not lines or lines[0] == "cancelled":
            return jsonify({"files": [], "suggested_output": ""})

        mode    = lines[0]   # "files" or "folder"
        paths   = lines[1:]
        files   = []
        folder_path = ""
        suggested   = ""

        if mode == "folder" and paths:
            folder_path = paths[0].rstrip("/")
            suggested   = folder_path + "/exported"
            for f in sorted(Path(folder_path).iterdir()):
                if f.is_file() and f.suffix.lower() in MEDIA_EXTS:
                    files.append(file_entry(f))

        elif mode == "files":
            for p in paths:
                fp = Path(p)
                if fp.is_file() and fp.suffix.lower() in MEDIA_EXTS:
                    files.append(file_entry(fp))
            if files:
                suggested = str(Path(files[0]["fullPath"]).parent / "exported")

        if not files:
            return jsonify({"error": "No supported media files found in the selection."})

        return jsonify({"files": files, "folder_path": folder_path, "suggested_output": suggested})

    except Exception as e:
        return jsonify({"files": [], "error": str(e)})


@app.route("/browse-folder")
def browse_folder():
    script = 'tell me to activate\nset f to choose folder with prompt "Select export output folder"\nreturn POSIX path of f'
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=60)
        path = r.stdout.strip()
        if path:
            return jsonify({"path": path.rstrip("/")})
        return jsonify({"path": None})
    except Exception as e:
        return jsonify({"path": None, "error": str(e)})


@app.route("/get-video-folder")
def get_video_folder():
    return jsonify({"folder": video_assets_folder or ""})


@app.route("/set-video-folder")
def set_video_folder():
    global video_assets_folder
    script = (
        'tell me to activate\n'
        'set f to choose folder with prompt "Select the folder containing your video assets (MP4/MOV files)"\n'
        'return POSIX path of f'
    )
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
        path = r.stdout.strip().rstrip("/")
        if not path or not os.path.isdir(path):
            return jsonify({"cancelled": True})
        video_assets_folder = path
        _save_config({"video_assets_folder": path})
        print(f"[set-video-folder] {path}")
        return jsonify({"folder": path})
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/auto-find-video")
def auto_find_video():
    """Search the configured video assets folder for an MP4/MOV matching the
    given stem, copy it to FIGMA_INCOMING_DIR, and return the file entry."""
    stem = request.args.get("stem", "")
    if not video_assets_folder or not os.path.isdir(video_assets_folder):
        return jsonify({"error": "no_folder"})
    folder = Path(video_assets_folder)
    stem_lower = stem.lower().replace("-", " ").replace("_", " ")
    best = None
    best_score = -1
    for f in folder.iterdir():
        if not f.is_file() or f.suffix.lower() not in VIDEO_EXTS:
            continue
        name_lower = f.stem.lower().replace("-", " ").replace("_", " ")
        if name_lower == stem_lower:
            best = f; break          # exact match wins immediately
        # Partial: how many words from stem appear in the filename
        words = [w for w in stem_lower.split() if len(w) > 2]
        score = sum(1 for w in words if w in name_lower)
        if score > best_score:
            best_score = score; best = f
    if best is None or best_score == 0 and best is not None:
        # Only use partial match if at least one meaningful word matched
        return jsonify({"notFound": True})
    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    safe_stem = "".join(c for c in stem if c.isalnum() or c in "-_. ").strip().replace(" ", "-") or best.stem
    dest = FIGMA_INCOMING_DIR / (safe_stem + best.suffix.lower())
    counter = 1
    while dest.exists():
        dest = FIGMA_INCOMING_DIR / (f"{safe_stem}-{counter}{best.suffix.lower()}")
        counter += 1
    shutil.copy2(str(best), dest)
    size = dest.stat().st_size
    print(f"[auto-find-video] matched '{best.name}' → {dest.name}  {round(size/1024/1024,1)} MB")
    return jsonify({"name": dest.name, "fullPath": str(dest),
                    "origSizeBytes": size, "fileType": "video"})


@app.route("/list-videos-in-folder")
def list_videos_in_folder():
    """Return all video files in the configured folder, sorted by name."""
    if not video_assets_folder or not os.path.isdir(video_assets_folder):
        return jsonify({"error": "no_folder", "files": []})
    folder = Path(video_assets_folder)
    files = sorted([
        {"name": f.name, "path": str(f), "size": f.stat().st_size}
        for f in folder.iterdir()
        if f.is_file() and f.suffix.lower() in VIDEO_EXTS
    ], key=lambda x: x["name"])
    return jsonify({"files": files})


@app.route("/copy-nth-video", methods=["POST"])
def copy_nth_video():
    """Copy the Nth available (unused) video from the configured folder into
    FIGMA_INCOMING_DIR, naming it after the given stem."""
    data  = request.json or {}
    index = int(data.get("index", 0))
    stem  = data.get("stem", "video")
    used  = set(data.get("used", []))

    if not video_assets_folder or not os.path.isdir(video_assets_folder):
        return jsonify({"error": "no_folder"})

    folder = Path(video_assets_folder)
    available = sorted(
        [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTS and str(f) not in used],
        key=lambda f: f.name,
    )
    if index >= len(available):
        return jsonify({"error": "not enough videos in folder"})

    src = available[index]
    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    safe_stem = "".join(c for c in stem if c.isalnum() or c in "-_. ").strip().replace(" ", "-") or src.stem
    dest = FIGMA_INCOMING_DIR / (safe_stem + src.suffix.lower())
    counter = 1
    while dest.exists():
        dest = FIGMA_INCOMING_DIR / (f"{safe_stem}-{counter}{src.suffix.lower()}")
        counter += 1
    shutil.copy2(str(src), dest)
    size = dest.stat().st_size
    print(f"[copy-nth-video] #{index} '{src.name}' → {dest.name}  {round(size/1024/1024,1)} MB")
    return jsonify({"name": dest.name, "fullPath": str(dest),
                    "origSizeBytes": size, "fileType": "video", "sourcePath": str(src)})


@app.route("/get-node-link")
def get_node_link():
    """Return the stored source file path for a Figma nodeId, if any."""
    nid = request.args.get("nodeId", "")
    if not nid:
        return jsonify({"found": False})
    path_str = node_links.get(nid)
    if not path_str:
        return jsonify({"found": False})
    p = Path(path_str)
    if not p.exists():
        node_links.pop(nid, None)
        _save_config({"node_links": node_links})
        return jsonify({"found": False})
    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    dest = FIGMA_INCOMING_DIR / p.name
    if dest != p:
        shutil.copy2(str(p), str(dest))
    size = dest.stat().st_size
    print(f"[get-node-link] {nid} → {p.name}")
    fe = file_entry(dest)
    fe["sourcePath"] = str(p)
    fe["sourceBasename"] = p.name
    return jsonify({"found": True, **fe})


@app.route("/store-node-link", methods=["POST"])
def store_node_link():
    """Persist a Figma nodeId → source file path so the same video is always used."""
    global node_links
    data      = request.json or {}
    nid       = data.get("nodeId", "")
    file_path = data.get("filePath", "")
    if nid and file_path and Path(file_path).exists():
        node_links[nid] = file_path
        _save_config({"node_links": node_links})
        print(f"[store-node-link] {nid} → {Path(file_path).name}")
        return jsonify({"ok": True})
    return jsonify({"ok": False})


@app.route("/get-video-link")
def get_video_link():
    """Return the stored file path for a given videoHash, if any."""
    h = request.args.get("hash", "")
    if not h:
        return jsonify({"found": False})
    path_str = video_links.get(h)
    if not path_str:
        return jsonify({"found": False})
    p = Path(path_str)
    if not p.exists():
        # File moved/deleted — remove stale entry
        video_links.pop(h, None)
        _save_config({"video_links": video_links})
        return jsonify({"found": False})
    FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    dest = FIGMA_INCOMING_DIR / p.name
    if dest != p:
        shutil.copy2(str(p), str(dest))
    size = dest.stat().st_size
    print(f"[get-video-link] hash match → {p.name}")
    fe = file_entry(dest)
    fe["sourcePath"] = str(p)
    return jsonify({"found": True, **fe})


@app.route("/store-video-link", methods=["POST"])
def store_video_link():
    """Persist a videoHash → source file path mapping for future scans."""
    global video_links
    data      = request.json or {}
    h         = data.get("hash", "")
    file_path = data.get("filePath", "")
    if h and file_path and Path(file_path).exists():
        video_links[h] = file_path
        _save_config({"video_links": video_links})
        print(f"[store-video-link] {h[:8]}… → {Path(file_path).name}")
        return jsonify({"ok": True})
    return jsonify({"ok": False})


@app.route("/browse-video")
def browse_video():
    """Open a native macOS file picker for a video file, copy it into the
    Figma Exports folder, and return the file entry ready for the Export tab."""
    stem = request.args.get("stem", "video")
    script = (
        'tell me to activate\n'
        'set f to choose file of type {"mp4", "mov", "webm", "avi", "mkv", "m4v"} '
        'with prompt "Select the source video for \\"' + stem + '\\""\n'
        'return POSIX path of f'
    )
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
        src_path = r.stdout.strip()
        if not src_path or not os.path.isfile(src_path):
            return jsonify({"cancelled": True})

        FIGMA_INCOMING_DIR.mkdir(parents=True, exist_ok=True)
        src   = Path(src_path)
        # Prefer the caller's stem so the name matches the Figma frame name
        safe_stem = "".join(c for c in stem if c.isalnum() or c in "-_. ").strip().replace(" ", "-") or src.stem
        dest  = FIGMA_INCOMING_DIR / (safe_stem + src.suffix.lower())
        counter = 1
        while dest.exists():
            dest = FIGMA_INCOMING_DIR / (f"{safe_stem}-{counter}{src.suffix.lower()}")
            counter += 1
        shutil.copy2(src_path, dest)
        size = dest.stat().st_size
        print(f"[browse-video] copied {dest.name}  {round(size/1024/1024, 1)} MB")
        return jsonify({"name": dest.name, "fullPath": str(dest),
                        "origSizeBytes": size, "fileType": "video"})
    except Exception as e:
        return jsonify({"error": str(e)})


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    for tool, path in [("cwebp", CWEBP_PATH), ("ffmpeg", FFMPEG_PATH), ("ffprobe", FFPROBE_PATH)]:
        if os.path.exists(path):
            print(f"✓ {tool}: {path}")
        else:
            print(f"✗ {tool} NOT FOUND at {path} — install with: brew install {'webp' if tool=='cwebp' else 'ffmpeg'}")

    print(f"\nMedia Export Tool → http://localhost:{PORT}\n")
    # Loopback only: other machines on the network must not reach local files or the AEM sign-in.
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
