"""Lightweight local-LAN and Tailscale web portal for off-road config & camera preview."""
import atexit
import io
import ipaddress
import json
import os
import signal
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image

from opendbc.car.structs import car
from openpilot.cereal import log, messaging
from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

DEFAULT_PORT = int(os.getenv("WEB_PORTAL_PORT", "8088"))
UPLOAD_STATUS_PATH = Path("/data/proton-log-backup/status.json")
UPLOAD_STALE_AFTER = 90.0
CAMERA_LEASE_TIMEOUT_S = 20.0
CAMERA_MIN_VOLTAGE_MV = 11_800
CAMERA_MAX_WIDTH = 960
CAMERA_JPEG_QUALITY = 80
CAMERA_CAPTURE_TIMEOUT_S = 6.0
CAMERA_AUTO_REFRESH_S = 45

ALLOWED_NETWORKS = (
  ipaddress.ip_network("127.0.0.0/8"),
  ipaddress.ip_network("10.0.0.0/8"),
  ipaddress.ip_network("172.16.0.0/12"),
  ipaddress.ip_network("192.168.0.0/16"),
  ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT
  ipaddress.ip_network("169.254.0.0/16"),
  ipaddress.ip_network("::1/128"),
  ipaddress.ip_network("fc00::/7"),  # IPv6 ULA / Tailscale fd7a:115c:a1e0::/48
  ipaddress.ip_network("fe80::/10"),
)

TOGGLE_SPECS: dict[str, dict[str, Any]] = {
  "DisengageOnAccelerator": {"param": "DisengageOnAccelerator", "restart": False, "inverted": False},
  "AlwaysOnDM": {"param": "AlwaysOnDM", "restart": False, "inverted": False},
  "IsLdwEnabled": {"param": "IsLdwEnabled", "restart": False, "inverted": False},
  "RecordFront": {"param": "RecordFront", "restart": True, "inverted": False},
  "RecordAudio": {"param": "RecordAudio", "restart": True, "inverted": False},
  "AutoConnectOpenWifi": {"param": "DisableAutoConnectOpenWifi", "restart": False, "inverted": True},
}

CAMERA_STREAMS = {
  "cabin": "VISION_STREAM_CABIN",
  "road": "VISION_STREAM_NARROW_ROAD",
  "wide": "VISION_STREAM_WIDE_ROAD",
}


def is_allowed_client_ip(addr: str) -> bool:
  try:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
  except ValueError:
    return False
  if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
    ip = ip.ipv4_mapped
  return any(ip in net for net in ALLOWED_NETWORKS)


def is_same_origin_request(headers) -> bool:
  sec_fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
  if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
    return False
  origin = (headers.get("Origin") or "").strip()
  host = (headers.get("Host") or "").strip().lower()
  if origin and host:
    parsed = urlparse(origin)
    if parsed.netloc.lower() != host:
      return False
  return True


def _vehicle_state_flags(sm: messaging.SubMaster) -> tuple[bool, bool, bool]:
  started = bool(sm.alive.get("deviceState", False) and sm["deviceState"].started)
  ignition = False
  if sm.alive.get("pandaStates", False):
    pandas = sm["pandaStates"]
    ignition = any(ps.pandaType != log.PandaState.PandaType.unknown and (ps.ignitionLine or ps.ignitionCan) for ps in pandas)
  parked = bool(
    started and sm.alive.get("carState", False) and sm.valid.get("carState", False) and
    sm["carState"].canValid and sm["carState"].gearShifter == car.CarState.GearShifter.park and sm["carState"].standstill
  )
  return started, ignition, parked


def _in_car_low_voltage(sm: messaging.SubMaster) -> bool:
  if not sm.alive.get("pandaStates", False):
    return False
  in_car = any(ps.harnessStatus != log.PandaState.HarnessStatus.notConnected for ps in sm["pandaStates"])
  if not in_car:
    return False
  if not sm.alive.get("peripheralState", False) or not sm.valid.get("peripheralState", False):
    return False
  ps = sm["peripheralState"]
  return ps.pandaType != log.PandaState.PandaType.unknown and 0 < ps.voltage < CAMERA_MIN_VOLTAGE_MV


def _encode_rgb_jpeg(rgb) -> bytes:
  image = Image.fromarray(rgb)
  if image.width > CAMERA_MAX_WIDTH:
    new_h = max(1, round(image.height * CAMERA_MAX_WIDTH / image.width))
    image = image.resize((CAMERA_MAX_WIDTH, new_h), Image.Resampling.BILINEAR)
  buf = io.BytesIO()
  image.save(buf, format="JPEG", quality=CAMERA_JPEG_QUALITY)
  return buf.getvalue()


class CameraGrabber:
  """On-demand camera snapshot grabber with off-road lease & battery guard."""

  def __init__(self, params: Params | None = None, lease_timeout_s: float = CAMERA_LEASE_TIMEOUT_S):
    self._params = params or Params()
    self._lease_timeout_s = lease_timeout_s
    self._lock = threading.Lock()
    self._clients: dict[str, Any] = {}
    self._owns_driver_view = False
    self._lease_deadline = 0.0

  def _get_client(self, camera: str):
    client = self._clients.get(camera)
    if client is None:
      from msgq.visionipc import VisionIpcClient
      from openpilot.cereal.visionipc import VisionStreamType

      stream_type = getattr(VisionStreamType, CAMERA_STREAMS[camera])
      client = VisionIpcClient("camerad", stream_type, conflate=True)
      self._clients[camera] = client
    return client

  def release_expired_lease(self, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    with self._lock:
      if self._owns_driver_view and now >= self._lease_deadline:
        self._params.put_bool("IsDriverViewEnabled", False, block=True)
        self._owns_driver_view = False

  def release_lease(self) -> None:
    with self._lock:
      if self._owns_driver_view:
        self._params.put_bool("IsDriverViewEnabled", False, block=True)
        self._owns_driver_view = False

  def capture_jpeg(self, camera: str, sm: messaging.SubMaster, now: float | None = None) -> tuple[int, bytes | str]:
    if camera not in CAMERA_STREAMS:
      return HTTPStatus.BAD_REQUEST, "Unknown camera stream"

    now = time.monotonic() if now is None else now
    started, _, _ = _vehicle_state_flags(sm)

    with self._lock:
      if not started:
        if _in_car_low_voltage(sm):
          return HTTPStatus.SERVICE_UNAVAILABLE, "Battery voltage too low (< 11.8V) to start cameras off-road"
        if not self._owns_driver_view and not self._params.get_bool("IsDriverViewEnabled"):
          self._params.put_bool("IsDriverViewEnabled", True, block=True)
          self._owns_driver_view = True
        if self._owns_driver_view:
          self._lease_deadline = now + self._lease_timeout_s

      try:
        from openpilot.system.camerad.snapshot import extract_image

        client = self._get_client(camera)
        deadline = time.monotonic() + CAMERA_CAPTURE_TIMEOUT_S
        connected = False
        buf = None
        while time.monotonic() < deadline:
          if not connected:
            connected = client.connect(False)
            if not connected:
              time.sleep(0.1)
              continue
          buf = client.recv(timeout_ms=500)
          if buf is not None:
            break
        if buf is None:
          return HTTPStatus.SERVICE_UNAVAILABLE, "Camera frame unavailable"
        rgb = extract_image(buf)
        return HTTPStatus.OK, _encode_rgb_jpeg(rgb)
      except Exception as e:
        cloudlog.exception("web_portal camera capture failed")
        return HTTPStatus.SERVICE_UNAVAILABLE, f"Camera capture failed: {e}"


def _read_git_short_sha(repo_path: Path) -> str:
  try:
    git_entry = repo_path / ".git"
    if git_entry.is_file():
      pointer = git_entry.read_text().strip()
      if not pointer.startswith("gitdir:"):
        return ""
      git_dir = Path(pointer[len("gitdir:"):].strip())
      if not git_dir.is_absolute():
        git_dir = (repo_path / git_dir).resolve()
    elif git_entry.is_dir():
      git_dir = git_entry
    else:
      return ""

    head = (git_dir / "HEAD").read_text().strip()
    if not head.startswith("ref:"):
      return head[:7] if len(head) >= 7 else ""
    ref = head[len("ref:"):].strip()
    ref_file = git_dir / ref
    if ref_file.is_file():
      sha = ref_file.read_text().strip()
      return sha[:7] if len(sha) >= 7 else ""
    packed_refs = git_dir / "packed-refs"
    if packed_refs.is_file():
      for line in packed_refs.read_text().splitlines():
        if line and not line.startswith(("#", "^")):
          parts = line.split(" ", 1)
          if len(parts) == 2 and parts[1].strip() == ref:
            return parts[0][:7]
  except OSError:
    return ""
  return ""


def _format_car_fingerprint(fingerprint: str | None) -> str:
  if not fingerprint:
    return "Honda Odyssey"
  tokens = []
  for part in fingerprint.split("_"):
    if not part:
      continue
    tokens.append(part.upper() if any(ch.isdigit() for ch in part) or len(part) <= 3 else part.capitalize())
  return " ".join(tokens) if tokens else "Honda Odyssey"


def _read_upload_status(path: Path, now: float) -> dict[str, Any] | None:
  try:
    data = json.loads(path.read_text()[:4097])
    if data.get("version") != 1 or "state" not in data:
      return None
    updated = data.get("updated_at")
    if not isinstance(updated, (int, float)) or not 0 <= now - updated <= UPLOAD_STALE_AFTER:
      return {**data, "state": "unavailable"}
    return data
  except (OSError, ValueError, TypeError):
    return None


def get_status_payload(
  sm: messaging.SubMaster,
  params: Params,
  repo_root: Path | None = None,
  upload_status_path: Path = UPLOAD_STATUS_PATH,
) -> dict[str, Any]:
  repo_root = repo_root or Path(BASEDIR)
  started, ignition, parked = _vehicle_state_flags(sm)

  car_name = "Honda Odyssey"
  cp_bytes = params.get("CarParamsPersistent")
  if cp_bytes is not None:
    try:
      car_name = _format_car_fingerprint(messaging.log_from_bytes(cp_bytes, car.CarParams).carFingerprint)
    except Exception:
      pass

  voltage_v = None
  voltage_state = "unknown"
  if sm.alive.get("peripheralState", False) and sm.valid.get("peripheralState", False):
    ps = sm["peripheralState"]
    if ps.pandaType != log.PandaState.PandaType.unknown and ps.voltage > 0:
      voltage_v = round(ps.voltage / 1000.0, 2)
      voltage_state = "danger" if voltage_v < 11.8 else "warning" if voltage_v < 12.1 else "good"

  free_space = None
  max_temp_c = None
  thermal_status = "unknown"
  if sm.alive.get("deviceState", False):
    ds = sm["deviceState"]
    free_space = round(float(ds.freeSpacePercent), 1)
    max_temp_c = round(float(ds.maxTempC), 1)
    thermal_status = "ok" if ds.thermalStatus == log.DeviceState.ThermalStatus.ok else "high"

  toggles = {}
  for key, spec in TOGGLE_SPECS.items():
    val = params.get_bool(spec["param"])
    toggles[key] = (not val) if spec["inverted"] else val

  upload = _read_upload_status(upload_status_path, time.monotonic())
  return {
    "vehicle": car_name,
    "started": started,
    "ignition": ignition,
    "parked": parked,
    "can_modify": not started and not ignition,
    "voltage_v": voltage_v,
    "voltage_state": voltage_state,
    "free_space_percent": free_space,
    "max_temp_c": max_temp_c,
    "thermal_status": thermal_status,
    "branch": params.get("GitBranch") or "",
    "root_sha": _read_git_short_sha(repo_root),
    "opendbc_sha": _read_git_short_sha(repo_root / "opendbc_repo"),
    "update_available": params.get_bool("UpdateAvailable"),
    "updater_state": params.get("UpdaterState") or "idle",
    "personality": params.get("LongitudinalPersonality", return_default=True),
    "toggles": toggles,
    "upload_status": upload,
  }


INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Odyssey C3X Portal</title>
<style>
  :root {
    color-scheme: dark; --bg:#111317; --card:#1e2127; --border:rgba(255,255,255,.11);
    --text:#f3f5f8; --muted:#9aa5b4; --blue:#3452d0; --green:#56ca91; --amber:#daca25; --red:#b83238;
  }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); padding:16px; }
  .wrap { max-width:960px; margin:0 auto; display:grid; gap:16px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:18px; padding:18px; }
  .head { display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }
  h1 { margin:0; font-size:1.35rem; }
  h2 { margin:0 0 12px; font-size:1.05rem; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.04em; }
  .pill { padding:6px 12px; border-radius:999px; font-weight:700; font-size:.9rem; border:1px solid var(--border); background:#16191e; }
  .good { color:var(--green); border-color:rgba(86,202,145,.5); }
  .warning { color:var(--amber); border-color:rgba(218,202,37,.5); }
  .danger { color:#ff6b70; border-color:rgba(255,107,112,.5); }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; margin-top:14px; }
  .stat { background:#16191e; border:1px solid var(--border); border-radius:12px; padding:10px 12px; }
  .stat .k { font-size:.78rem; color:var(--muted); }
  .stat .v { font-size:1.05rem; font-weight:600; margin-top:3px; word-break:break-word; }
  .seg { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; }
  button {
    background:#2b303a; color:var(--text); border:1px solid var(--border);
    border-radius:12px; padding:10px 14px; font-size:.95rem; font-weight:600; cursor:pointer;
  }
  button.active, button.primary { background:var(--blue); border-color:rgba(120,150,255,.45); }
  button.danger { background:var(--red); border-color:rgba(255,115,120,.45); }
  button:disabled { opacity:.45; cursor:not-allowed; }
  .viewport {
    width:100%; aspect-ratio:16/9; background:#0b0d10; border-radius:12px;
    border:1px solid var(--border); display:flex; align-items:center; justify-content:center; overflow:hidden;
  }
  .viewport img { width:100%; height:100%; object-fit:contain; display:none; }
  .cam-bar { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-top:12px; }
  .row { display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px 0; border-top:1px solid var(--border); }
  .row:first-of-type { border-top:0; }
  .banner {
    background:rgba(218,202,37,.12); border:1px solid rgba(218,202,37,.45);
    color:#f2e779; border-radius:12px; padding:10px 12px; margin-bottom:12px; font-size:.9rem; display:none;
  }
  .muted { color:var(--muted); font-size:.88rem; }
  .actions { display:flex; gap:10px; flex-wrap:wrap; margin-top:14px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="head">
      <h1 id="vehicle">Honda Odyssey</h1>
      <div style="display:flex;gap:8px;align-items:center;">
        <span id="mode-pill" class="pill">Off-Road</span>
        <span id="volt-pill" class="pill" style="display:none;">--V</span>
      </div>
    </div>
    <div class="grid">
      <div class="stat"><div class="k">Storage</div><div class="v" id="storage">--</div></div>
      <div class="stat"><div class="k">Temperature</div><div class="v" id="temp">--</div></div>
      <div class="stat"><div class="k">Build</div><div class="v" id="build">--</div></div>
      <div class="stat"><div class="k">Proton Backup</div><div class="v" id="proton">--</div></div>
    </div>
  </div>

  <div class="card">
    <h2>Camera Preview (Local / Tailscale)</h2>
    <div class="seg" id="cam-tabs">
      <button data-cam="cabin" class="active">Interior</button>
      <button data-cam="road">Exterior Road</button>
      <button data-cam="wide">Exterior Wide</button>
    </div>
    <div class="viewport">
      <span id="cam-msg" class="muted">Loading camera preview...</span>
      <img id="cam-img" alt="Camera preview">
    </div>
    <div class="cam-bar">
      <button id="cam-refresh" class="primary">Capture</button>
      <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
        <input type="checkbox" id="cam-auto" checked> Auto-refresh (__CAM_REFRESH_S__s)
      </label>
      <span id="cam-status" class="muted"></span>
    </div>
  </div>

  <div class="card">
    <h2>Off-Road Settings &amp; Actions</h2>
    <div id="onroad-banner" class="banner">Vehicle is on-road or ignition is on. Controls are read-only until parked with ignition off.</div>
    <div class="row">
      <div><strong>Driving Personality</strong></div>
      <div class="seg" style="margin:0;" id="personality-btns">
        <button data-p="0">Aggressive</button>
        <button data-p="1">Standard</button>
        <button data-p="2">Relaxed</button>
      </div>
    </div>
    <div id="toggle-list"></div>
    <div class="actions">
      <button id="btn-updates">Check Updates</button>
      <button id="btn-reboot">Reboot</button>
      <button id="btn-poweroff" class="danger">Power Off</button>
    </div>
    <div id="action-msg" class="muted" style="margin-top:8px;"></div>
  </div>
</div>
<script>
const TOGGLE_LABELS = {
  AutoConnectOpenWifi: "Auto-Connect Open Wi-Fi",
  DisengageOnAccelerator: "Disengage on Accelerator Pedal",
  AlwaysOnDM: "Always-On Driver Monitoring",
  IsLdwEnabled: "Lane Departure Warnings",
  RecordFront: "Record Cabin Camera (Restart)",
  RecordAudio: "Record Microphone Audio (Restart)"
};
const CAM_REFRESH_MS = __CAM_REFRESH_MS__;
let activeCam = "cabin", canModify = false, autoTimer = null, captureSeq = 0;

async function fetchStatus() {
  const r = await fetch("/api/status");
  if (!r.ok) return;
  const s = await r.json();
  canModify = s.can_modify;
  document.getElementById("vehicle").textContent = s.vehicle;
  const mp = document.getElementById("mode-pill");
  mp.textContent = s.started ? (s.parked ? "Parked" : "On-Road") : (s.ignition ? "Ignition On" : "Off-Road");
  mp.className = "pill " + (s.started ? "warning" : "good");
  const vp = document.getElementById("volt-pill");
  if (s.voltage_v !== null) {
    vp.style.display = "inline-block";
    vp.textContent = s.voltage_v.toFixed(1) + "V";
    vp.className = "pill " + s.voltage_state;
  } else { vp.style.display = "none"; }
  document.getElementById("storage").textContent = s.free_space_percent !== null ? s.free_space_percent + "% free" : "--";
  document.getElementById("temp").textContent = s.max_temp_c !== null ? s.max_temp_c + "°C" : "--";
  document.getElementById("build").textContent = [s.branch, s.root_sha, s.opendbc_sha ? "opendbc " + s.opendbc_sha : ""].filter(Boolean).join(" · ") || "--";
  document.getElementById("proton").textContent = s.upload_status ? `${s.upload_status.state} (${s.upload_status.completed}/${s.upload_status.total})` : "idle";
  document.getElementById("onroad-banner").style.display = canModify ? "none" : "block";
  document.querySelectorAll("#personality-btns button").forEach(b => {
    b.classList.toggle("active", Number(b.dataset.p) === s.personality);
    b.disabled = !canModify;
  });
  const list = document.getElementById("toggle-list");
  list.innerHTML = "";
  for (const [k, label] of Object.entries(TOGGLE_LABELS)) {
    const row = document.createElement("div");
    row.className = "row";
    const title = document.createElement("span");
    title.textContent = label;
    const btn = document.createElement("button");
    btn.textContent = s.toggles[k] ? "ON" : "OFF";
    btn.className = s.toggles[k] ? "primary" : "";
    btn.disabled = !canModify;
    btn.onclick = () => postJson("/api/toggle", {key: k, value: !s.toggles[k]});
    row.append(title, btn);
    list.append(row);
  }
  ["btn-updates", "btn-reboot", "btn-poweroff"].forEach(id => document.getElementById(id).disabled = !canModify);
}

async function postJson(url, body) {
  const r = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  document.getElementById("action-msg").textContent = data.message || (r.ok ? "Saved" : "Rejected");
  fetchStatus();
}

async function captureFrame() {
  const seq = ++captureSeq;
  const statusEl = document.getElementById("cam-status");
  const img = document.getElementById("cam-img");
  const msg = document.getElementById("cam-msg");
  statusEl.textContent = "Capturing...";
  try {
    const r = await fetch(`/api/camera/${activeCam}?t=${Date.now()}`, {cache:"no-store"});
    if (seq !== captureSeq) return;
    if (!r.ok) {
      const err = await r.json().catch(() => ({message:"Unavailable"}));
      if (seq !== captureSeq) return;
      statusEl.textContent = err.message || "Unavailable";
      return;
    }
    const blob = await r.blob();
    if (seq !== captureSeq) return;
    const url = URL.createObjectURL(blob);
    img.onload = () => URL.revokeObjectURL(url);
    img.src = url;
    img.style.display = "block";
    msg.style.display = "none";
    statusEl.textContent = new Date().toLocaleTimeString();
  } catch (e) {
    if (seq === captureSeq) statusEl.textContent = "Error";
  }
}

function syncAutoRefresh() {
  clearInterval(autoTimer);
  autoTimer = document.getElementById("cam-auto").checked
    ? setInterval(() => { if (!document.hidden) captureFrame(); }, CAM_REFRESH_MS)
    : null;
}

document.querySelectorAll("#cam-tabs button").forEach(b => b.onclick = () => {
  activeCam = b.dataset.cam;
  document.querySelectorAll("#cam-tabs button").forEach(x => x.classList.toggle("active", x === b));
  captureFrame();
  syncAutoRefresh();
});
document.getElementById("cam-refresh").onclick = () => {
  captureFrame();
  syncAutoRefresh();
};
document.getElementById("cam-auto").onchange = (e) => {
  syncAutoRefresh();
  if (e.target.checked && !document.hidden) captureFrame();
};
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && document.getElementById("cam-auto").checked) {
    captureFrame();
    syncAutoRefresh();
  }
});
document.querySelectorAll("#personality-btns button").forEach(b => {
  b.onclick = () => postJson("/api/toggle", {key:"LongitudinalPersonality", value:Number(b.dataset.p)});
});
document.getElementById("btn-updates").onclick = () => postJson("/api/action", {action:"check_updates"});
document.getElementById("btn-reboot").onclick = () => { if (confirm("Reboot device?")) postJson("/api/action", {action:"reboot"}); };
document.getElementById("btn-poweroff").onclick = () => { if (confirm("Power off device?")) postJson("/api/action", {action:"power_off"}); };
fetchStatus();
setInterval(fetchStatus, 5000);
if (!document.hidden) captureFrame();
syncAutoRefresh();
</script>
</body>
</html>""".replace("__CAM_REFRESH_S__", str(CAMERA_AUTO_REFRESH_S)).replace("__CAM_REFRESH_MS__", str(CAMERA_AUTO_REFRESH_S * 1000))


class PortalServer(ThreadingHTTPServer):
  allow_reuse_address = True
  daemon_threads = True

  def __init__(self, server_address, RequestHandlerClass, *, sm: messaging.SubMaster, params: Params,
               grabber: CameraGrabber, repo_root: Path | None = None, upload_status_path: Path = UPLOAD_STATUS_PATH):
    self.sm = sm
    self.params = params
    self.grabber = grabber
    self.repo_root = repo_root or Path(BASEDIR)
    self.upload_status_path = upload_status_path
    self.sm_lock = threading.Lock()
    super().__init__(server_address, RequestHandlerClass)


class PortalHandler(BaseHTTPRequestHandler):
  server: PortalServer

  def log_message(self, fmt: str, *args: Any) -> None:
    cloudlog.debug(f"web_portal: {fmt % args}")

  def _send_json(self, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Cache-Control", "no-store")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)

  def _send_html(self, status: int, html: str) -> None:
    body = html.encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.send_header("Cache-Control", "no-store")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)

  def _check_access(self, *, is_post: bool = False) -> bool:
    if not is_allowed_client_ip(self.client_address[0]):
      self._send_json(HTTPStatus.FORBIDDEN, {"message": "Access restricted to local network or Tailscale"})
      return False
    if is_post and not is_same_origin_request(self.headers):
      self._send_json(HTTPStatus.FORBIDDEN, {"message": "Cross-origin POST rejected"})
      return False
    return True

  def _read_json_body(self) -> dict[str, Any] | None:
    try:
      length = int(self.headers.get("Content-Length", "0"))
    except ValueError:
      return None
    if length <= 0 or length > 8192:
      return None
    try:
      return json.loads(self.rfile.read(length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
      return None

  def _refresh_sm(self) -> None:
    with self.server.sm_lock:
      self.server.sm.update(0)

  def do_GET(self) -> None:
    if not self._check_access():
      return
    path = urlparse(self.path).path
    if path == "/":
      self._send_html(HTTPStatus.OK, INDEX_HTML)
      return
    if path == "/api/status":
      self._refresh_sm()
      payload = get_status_payload(self.server.sm, self.server.params, self.server.repo_root, self.server.upload_status_path)
      self._send_json(HTTPStatus.OK, payload)
      return
    if path.startswith("/api/camera/"):
      camera = path[len("/api/camera/"):]
      self._refresh_sm()
      status, result = self.server.grabber.capture_jpeg(camera, self.server.sm)
      if status == HTTPStatus.OK and isinstance(result, bytes):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)
      else:
        self._send_json(status, {"message": str(result)})
      return
    self._send_json(HTTPStatus.NOT_FOUND, {"message": "Not found"})

  def do_POST(self) -> None:
    if not self._check_access(is_post=True):
      return
    path = urlparse(self.path).path
    body = self._read_json_body()
    if not isinstance(body, dict):
      self._send_json(HTTPStatus.BAD_REQUEST, {"message": "Invalid JSON body"})
      return

    self._refresh_sm()
    started, ignition, _ = _vehicle_state_flags(self.server.sm)
    if started or ignition:
      self._send_json(HTTPStatus.CONFLICT, {"message": "Modifications disabled while on-road or ignition is on"})
      return

    if path == "/api/toggle":
      key = body.get("key")
      value = body.get("value")
      if key == "LongitudinalPersonality":
        if type(value) is not int or value not in (0, 1, 2):
          self._send_json(HTTPStatus.BAD_REQUEST, {"message": "Invalid personality value"})
          return
        self.server.params.put("LongitudinalPersonality", value, block=True)
        self._send_json(HTTPStatus.OK, {"message": "Driving personality updated"})
        return

      spec = TOGGLE_SPECS.get(str(key))
      if spec is None or type(value) is not bool:
        self._send_json(HTTPStatus.BAD_REQUEST, {"message": "Unsupported toggle or value"})
        return
      stored_val = (not value) if spec["inverted"] else value
      self.server.params.put_bool(spec["param"], stored_val, block=True)
      if spec["restart"]:
        self.server.params.put_bool("OnroadCycleRequested", True, block=True)
      self._send_json(HTTPStatus.OK, {"message": f"Updated {key}"})
      return

    if path == "/api/action":
      action = body.get("action")
      if action == "check_updates":
        subprocess.run(["pkill", "-SIGUSR1", "-f", "openpilot.system.updated.updated"], check=False)
        self._send_json(HTTPStatus.OK, {"message": "Update check requested"})
        return
      if action == "reboot":
        self.server.params.put_bool("DoReboot", True, block=True)
        self._send_json(HTTPStatus.OK, {"message": "Rebooting..."})
        return
      if action == "power_off":
        self.server.params.put_bool("DoShutdown", True, block=True)
        self._send_json(HTTPStatus.OK, {"message": "Powering off..."})
        return
      self._send_json(HTTPStatus.BAD_REQUEST, {"message": "Unknown action"})
      return

    self._send_json(HTTPStatus.NOT_FOUND, {"message": "Not found"})


def main() -> None:
  params = Params()
  sm = messaging.SubMaster(["deviceState", "pandaStates", "peripheralState", "carState"])
  grabber = CameraGrabber(params=params)
  server = PortalServer(("0.0.0.0", DEFAULT_PORT), PortalHandler, sm=sm, params=params, grabber=grabber)
  stop_event = threading.Event()

  def watchdog() -> None:
    while not stop_event.wait(2.0):
      grabber.release_expired_lease()

  def shutdown_handler(*_args) -> None:
    stop_event.set()
    grabber.release_lease()
    server.shutdown()

  atexit.register(grabber.release_lease)
  signal.signal(signal.SIGTERM, shutdown_handler)
  signal.signal(signal.SIGINT, shutdown_handler)
  threading.Thread(target=watchdog, daemon=True).start()
  cloudlog.info(f"web_portal listening on 0.0.0.0:{DEFAULT_PORT}")
  try:
    server.serve_forever()
  finally:
    stop_event.set()
    grabber.release_lease()
    server.server_close()


if __name__ == "__main__":
  main()
