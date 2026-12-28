import io
import json
import threading
from http.client import HTTPResponse
from types import SimpleNamespace

import numpy as np
import pytest

from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.common.params import Params
from openpilot.system import web_portal


@pytest.mark.parametrize("addr,allowed", [
  ("127.0.0.1", True),
  ("::1", True),
  ("192.168.1.42", True),
  ("10.0.0.15", True),
  ("172.16.5.2", True),
  ("100.64.0.1", True),
  ("100.100.100.100", True),
  ("fd7a:115c:a1e0::1", True),
  ("::ffff:100.80.1.2", True),
  ("8.8.8.8", False),
  ("1.1.1.1", False),
  ("2606:4700:4700::1111", False),
  ("not-an-ip", False),
])
def test_is_allowed_client_ip(addr, allowed):
  assert web_portal.is_allowed_client_ip(addr) is allowed


def test_is_same_origin_request():
  assert web_portal.is_same_origin_request({"Host": "100.64.0.1:8088", "Origin": "http://100.64.0.1:8088", "Sec-Fetch-Site": "same-origin"})
  assert web_portal.is_same_origin_request({"Host": "127.0.0.1:8088"})
  assert not web_portal.is_same_origin_request({"Host": "100.64.0.1:8088", "Sec-Fetch-Site": "cross-site"})
  assert not web_portal.is_same_origin_request({"Host": "100.64.0.1:8088", "Origin": "http://evil.example"})


def _make_sm(*, started=False, ignition=False, voltage_mv=12600, in_car=True):
  class SubMaster(dict):
    alive = {"deviceState": True, "pandaStates": True, "peripheralState": True, "carState": True}
    valid = {"deviceState": True, "pandaStates": True, "peripheralState": True, "carState": True}

    def update(self, _timeout=0):
      pass

  harness = (log.PandaState.HarnessStatus.normal if in_car else log.PandaState.HarnessStatus.notConnected)
  return SubMaster(
    deviceState=SimpleNamespace(started=started, freeSpacePercent=72.4, maxTempC=41.0, thermalStatus=log.DeviceState.ThermalStatus.ok),
    pandaStates=[SimpleNamespace(pandaType=log.PandaState.PandaType.uno, ignitionLine=ignition, ignitionCan=False, harnessStatus=harness)],
    peripheralState=SimpleNamespace(pandaType=log.PandaState.PandaType.uno, voltage=voltage_mv),
    carState=SimpleNamespace(canValid=True, gearShifter=car.CarState.GearShifter.park, standstill=True),
  )


def test_camera_grabber_offroad_lease_and_voltage_guard(monkeypatch, tmp_path):
  monkeypatch.setenv("PARAMS_ROOT", str(tmp_path / "params"))
  params = Params()
  grabber = web_portal.CameraGrabber(params=params, lease_timeout_s=20.0)

  low_v_sm = _make_sm(started=False, voltage_mv=11500, in_car=True)
  status, msg = grabber.capture_jpeg("cabin", low_v_sm, now=10.0)
  assert status == 503
  assert "11.8V" in str(msg)
  assert not params.get_bool("IsDriverViewEnabled")

  fake_buf = SimpleNamespace(width=1928, height=1208)
  fake_client = SimpleNamespace(connect=lambda _: True, recv=lambda timeout_ms=500: fake_buf)
  monkeypatch.setattr(grabber, "_get_client", lambda cam: fake_client)

  import openpilot.system.camerad.snapshot as snap
  monkeypatch.setattr(snap, "extract_image", lambda buf: np.zeros((120, 160, 3), dtype=np.uint8))

  ok_sm = _make_sm(started=False, voltage_mv=12500, in_car=True)
  status, jpeg = grabber.capture_jpeg("cabin", ok_sm, now=100.0)
  assert status == 200
  assert isinstance(jpeg, bytes) and jpeg.startswith(b"\xff\xd8")
  assert params.get_bool("IsDriverViewEnabled")

  grabber.release_expired_lease(now=119.0)
  assert params.get_bool("IsDriverViewEnabled")
  grabber.release_expired_lease(now=120.5)
  assert not params.get_bool("IsDriverViewEnabled")


@pytest.fixture
def portal(monkeypatch, tmp_path):
  monkeypatch.setenv("PARAMS_ROOT", str(tmp_path / "params"))
  params = Params()
  params.put("GitBranch", "ody-op-test", block=True)
  sm = _make_sm(started=False, ignition=False, voltage_mv=12600)

  repo = tmp_path / "repo"
  (repo / ".git").mkdir(parents=True)
  (repo / ".git" / "HEAD").write_text("1234567890abcdef\n")

  grabber = SimpleNamespace(
    calls=[],
    capture_jpeg=lambda cam, _sm: (
      (400, "Unknown camera stream") if cam not in web_portal.CAMERA_STREAMS
      else (grabber.calls.append(cam) or (200, b"\xff\xd8\xff\xd9"))
    ),
  )
  server = SimpleNamespace(
    sm=sm,
    params=params,
    grabber=grabber,
    repo_root=repo,
    upload_status_path=tmp_path / "missing_status.json",
    sm_lock=threading.Lock(),
  )
  return SimpleNamespace(server=server, sm=sm, params=params, grabber=grabber)


def _request(portal, path, *, method="GET", body=None, headers=None, client_ip="100.64.0.2"):
  payload = json.dumps(body).encode("utf-8") if body is not None else b""
  req_headers = {"Host": "100.64.0.1:8088", "Connection": "close", **(headers or {})}
  if body is not None:
    req_headers["Content-Type"] = "application/json"
    req_headers["Content-Length"] = str(len(payload))
  raw_req = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items()) + "\r\n"
  in_buf = io.BytesIO(raw_req.encode("utf-8") + payload)
  out_buf = io.BytesIO()

  class _InMemoryHandler(web_portal.PortalHandler):
    def setup(self):
      self.rfile = in_buf
      self.wfile = out_buf

    def finish(self):
      pass

  _InMemoryHandler(None, (client_ip, 50000), portal.server)

  class _FakeSock:
    def __init__(self, data: bytes):
      self._buf = io.BytesIO(data)

    def makefile(self, *_args, **_kwargs):
      return self._buf

  resp = HTTPResponse(_FakeSock(out_buf.getvalue()))
  resp.begin()
  return resp.status, resp.read()


def test_portal_http_endpoints_and_safety_guards(portal):
  # Public IP rejected at HTTP handler
  status, _ = _request(portal, "/", client_ip="8.8.8.8")
  assert status == 403

  status, html = _request(portal, "/")
  assert status == 200
  assert b"Interior" in html and b"Exterior Road" in html and b"Exterior Wide" in html
  assert web_portal.CAMERA_AUTO_REFRESH_S == 45
  assert b'id="cam-auto" checked' in html
  assert b"Auto-refresh (45s)" in html
  assert b"Auto-refresh (2s)" not in html
  assert b"const CAM_REFRESH_MS = 45000;" in html
  assert b"syncAutoRefresh();" in html

  status, raw = _request(portal, "/api/status")
  assert status == 200
  data = json.loads(raw)
  assert data["can_modify"] is True
  assert data["voltage_v"] == 12.6
  assert data["root_sha"] == "1234567"

  # Toggle updates off-road (including inverted AutoConnectOpenWifi -> DisableAutoConnectOpenWifi)
  status, _ = _request(portal, "/api/toggle", method="POST", body={"key": "AutoConnectOpenWifi", "value": False})
  assert status == 200
  assert portal.params.get_bool("DisableAutoConnectOpenWifi") is True

  status, _ = _request(portal, "/api/toggle", method="POST", body={"key": "RecordAudio", "value": True})
  assert status == 200
  assert portal.params.get_bool("RecordAudio") is True
  assert portal.params.get_bool("OnroadCycleRequested") is True

  status, _ = _request(portal, "/api/toggle", method="POST", body={"key": "LongitudinalPersonality", "value": 2})
  assert status == 200
  assert portal.params.get("LongitudinalPersonality") == 2

  status, _ = _request(portal, "/api/toggle", method="POST", body={"key": "UnknownParam", "value": True})
  assert status == 400

  # Camera endpoints
  for cam in ("cabin", "road", "wide"):
    status, jpg = _request(portal, f"/api/camera/{cam}")
    assert status == 200 and jpg.startswith(b"\xff\xd8")
  assert portal.grabber.calls == ["cabin", "road", "wide"]

  status, _ = _request(portal, "/api/camera/bogus")
  assert status == 400

  # Cross-origin POST rejected
  status, _ = _request(
    portal,
    "/api/action",
    method="POST",
    body={"action": "reboot"},
    headers={"Sec-Fetch-Site": "cross-site"},
  )
  assert status == 403

  # Ignition on blocks all mutations (409 Conflict)
  portal.sm["pandaStates"][0].ignitionLine = True
  status, _ = _request(portal, "/api/toggle", method="POST", body={"key": "IsLdwEnabled", "value": True})
  assert status == 409
  status, _ = _request(portal, "/api/action", method="POST", body={"action": "reboot"})
  assert status == 409
  assert not portal.params.get_bool("DoReboot")

  # Off-road reboot action succeeds when ignition is off
  portal.sm["pandaStates"][0].ignitionLine = False
  status, _ = _request(portal, "/api/action", method="POST", body={"action": "reboot"})
  assert status == 200
  assert portal.params.get_bool("DoReboot") is True
