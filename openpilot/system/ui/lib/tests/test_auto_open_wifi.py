import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.common.params import Params
from openpilot.system.ui.lib.wifi_manager import (
  AUTO_OPEN_DROPPED_RETRY_SECONDS,
  AUTO_OPEN_MAX_RETRY_SECONDS,
  AUTO_OPEN_MIN_STRENGTH,
  AUTO_OPEN_ONROAD_DWELL_SECONDS,
  AUTO_OPEN_PROBE_URLS,
  AUTO_OPEN_RECHECK_SECONDS,
  AUTO_OPEN_RETRY_SECONDS,
  AUTO_OPEN_SAVED_HANDOFF_COOLDOWN_SECONDS,
  AUTO_OPEN_SAVED_SCAN_SECONDS,
  AUTO_OPEN_SCAN_SECONDS,
  AUTO_OPEN_SCAN_STALE_SECONDS,
  AUTO_OPEN_SCAN_WINDOW_SECONDS,
  NO_STATE,
  SCAN_PERIOD_SECONDS,
  WIFI_IFACE,
  Network,
  SecurityType,
  WifiManager,
  get_security_type,
)


@pytest.fixture
def wifi(tmp_path, monkeypatch):
  wm = WifiManager.__new__(WifiManager)
  wm._exit = True
  wm._active = False
  wm._ipv4_forward = False
  wm._lock = threading.RLock()
  wm._sock = Mock()
  wm._sent = 0
  wm._networkd_active = False
  wm._bg_scan_until = 0.0
  wm._next_bg_scan = 0.0
  wm._params = Params(str(tmp_path / "params"))
  wm._state = {**NO_STATE, "saved": ["Home"]}
  wm._networks = [Network("Cafe", 50, SecurityType.OPEN, False)]
  wm._forgetting = []
  wm._callback_queue = []
  wm._need_auth = []
  wm._activated = []
  wm._forgotten = []
  wm._networks_updated = []
  wm._disconnected = []
  wm._user_epoch = 0
  wm._last_networks_update = None
  wm._auto_open_connection = None
  wm._auto_open_cooldown = {}
  wm._auto_open_failures = {}
  wm._auto_open_seen_since = {}
  wm._auto_open_idle_since = 0.0
  wm._saved_handoff_cooldown = {}
  wm._tethering_ssid = "Hotspot"
  wm._wifi_has_internet = Mock(return_value=True)

  clock = [30.0]
  monkeypatch.setattr("openpilot.system.ui.lib.wifi_manager.time.monotonic", lambda: clock[0])

  sent: list[list] = []

  def fake_send(data):
    msg = json.loads(data.decode())
    sent.append(msg)
    if msg[0] == "forget" and msg[1] in wm._state["saved"]:
      wm._state = {**wm._state, "saved": [s for s in wm._state["saved"] if s != msg[1]]}

  wm._sock.send.side_effect = fake_send

  def calls(name: str) -> list[list]:
    return [msg for msg in sent if msg[0] == name]

  def connected(ssid: str | None = None, ip: str = "10.0.0.2", is_connected: bool = True,
                auto_open: bool = True):
    if auto_open and ssid is None and wm._auto_open_connection is not None:
      ssid = wm._auto_open_connection.ssid
    saved = list(wm._state["saved"])
    if is_connected and ssid and ssid not in saved:
      saved.append(ssid)
    wm._state = {**wm._state, "ssid": ssid, "connected": is_connected, "ip": ip if is_connected else "",
                 "hotspot": False, "saved": saved}

  def disconnected():
    wm._state = {**wm._state, "ssid": None, "connected": False, "ip": "", "hotspot": False}

  return SimpleNamespace(wm=wm, clock=clock, sent=sent, calls=calls, connected=connected, disconnected=disconnected)


def test_default_enabled_and_persistent_opt_out(wifi, tmp_path):
  wm = wifi.wm
  assert wm.auto_connect_open_wifi
  wm.set_auto_connect_open_wifi(False)
  assert not wm.auto_connect_open_wifi
  assert Params(str(tmp_path / "params")).get_bool("DisableAutoConnectOpenWifi")
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wm.set_auto_connect_open_wifi(True)
  wifi.clock[0] += 30.0
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 1


def test_saved_network_grace_and_strongest_eligible_open_network(wifi):
  wm = wifi.wm
  wm._networks += [
    Network("Home", 100, SecurityType.OPEN, False),
    Network("Secure", 95, SecurityType.WPA, False),
    Network("Hotspot", 100, SecurityType.OPEN, True),
    Network("Blocked", 90, SecurityType.OPEN, False),
    Network("Library", 80, SecurityType.OPEN, False),
  ]
  wm._auto_open_cooldown["Blocked"] = 100.0
  wifi.clock[0] = 29.0
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wifi.clock[0] = 30.0
  wm._auto_connect_open_network()
  cmd, ssid, password, hidden = wifi.calls("connect")[0]
  assert (cmd, ssid, password, hidden) == ("connect", "Library", "", False)
  assert wm._auto_open_connection.ssid == "Library"
  assert wm._params.get("AutoOpenWifiSsid") == "Library"
  assert not wm.is_connection_saved("Library")


@pytest.mark.parametrize("state", [
  {"ssid": "Home", "connected": True},
  {"ssid": "Home", "connected": False},
  {"hotspot": True},
])
def test_never_replaces_an_existing_connection_or_hotspot(wifi, state):
  wifi.wm._state = {**wifi.wm._state, **state}
  wifi.wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  assert not wifi.calls("forget")


def test_manual_selection_while_waiting_for_lock_wins(wifi):
  wm = wifi.wm

  class ManualActionLock:
    def __enter__(self):
      wm._user_epoch += 1
      return self

    def __exit__(self, *_args):
      return False

  wm._lock = ManualActionLock()
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")


def test_background_scan_pulses_over_stock_active_command(wifi):
  wm = wifi.wm
  wm._active = False

  # Initial disconnected scan pulse starts immediately and turns off after the window.
  wm._sync_auto_open_scan()
  assert wifi.calls("active")[-1] == ["active", True]
  assert wm._networkd_active is True
  wifi.clock[0] += AUTO_OPEN_SCAN_WINDOW_SECONDS - 1
  wm._sync_auto_open_scan()
  assert wm._networkd_active is True
  wifi.clock[0] += 1
  wm._sync_auto_open_scan()
  assert wifi.calls("active")[-1] == ["active", False]
  assert wm._networkd_active is False

  # Does not re-pulse until AUTO_OPEN_SCAN_SECONDS elapses.
  wifi.clock[0] += AUTO_OPEN_SCAN_SECONDS - AUTO_OPEN_SCAN_WINDOW_SECONDS - 1
  wm._sync_auto_open_scan()
  assert wm._networkd_active is False
  wifi.clock[0] += 1
  wm._sync_auto_open_scan()
  assert wifi.calls("active")[-1] == ["active", True]

  # Connected auto-open network uses the longer AUTO_OPEN_SAVED_SCAN_SECONDS cadence.
  wm._auto_connect_open_network()
  wifi.connected()
  wifi.clock[0] += AUTO_OPEN_SCAN_WINDOW_SECONDS
  wm._sync_auto_open_scan()
  assert wifi.calls("active")[-1] == ["active", False]
  wifi.clock[0] += AUTO_OPEN_SAVED_SCAN_SECONDS - AUTO_OPEN_SCAN_WINDOW_SECONDS - 1
  wm._sync_auto_open_scan()
  assert wm._networkd_active is False
  wifi.clock[0] += 1
  wm._sync_auto_open_scan()
  assert wifi.calls("active")[-1] == ["active", True]

  # Closing UI turns networkd active off immediately; opt-out and hotspot suppress pulses.
  wm.set_active(True)
  assert wifi.calls("active")[-1] == ["active", True]
  wm.set_active(False)
  assert wifi.calls("active")[-1] == ["active", False]
  assert wm._networkd_active is False
  wm.set_auto_connect_open_wifi(False)
  wifi.clock[0] += AUTO_OPEN_SAVED_SCAN_SECONDS
  wm._sync_auto_open_scan()
  assert wm._networkd_active is False


def test_persisted_auto_open_ssid_recovery_and_cleanup(wifi):
  wm = wifi.wm
  # Stale persisted SSID when disconnected is forgotten and cleared.
  wm._params.put("AutoOpenWifiSsid", "OldCafe", block=True)
  wm._state = {**wm._state, "saved": ["Home", "OldCafe"]}
  wm._auto_connect_open_network()
  assert wifi.calls("forget")[-1] == ["forget", "OldCafe"]
  assert wm._params.get("AutoOpenWifiSsid") is None

  # Persisted SSID still connected is adopted back and monitored.
  wm._params.put("AutoOpenWifiSsid", "Cafe", block=True)
  wifi.connected(ssid="Cafe")
  wm._auto_connect_open_network()
  assert wm._auto_open_connection is not None
  assert wm._auto_open_connection.ssid == "Cafe"
  assert wm._auto_open_connection.verified

  # Disabling auto-open forgets the recovered SSID and clears the persisted param.
  wm.set_auto_connect_open_wifi(False)
  wm._auto_connect_open_network()
  assert wifi.calls("forget")[-1] == ["forget", "Cafe"]
  assert wm._params.get("AutoOpenWifiSsid") is None
  assert wm._auto_open_connection is None


@pytest.mark.parametrize("failure", ["timeout", "portal", "dropped_unverified"])
def test_failed_attempt_is_temporarily_skipped(wifi, failure):
  wm = wifi.wm
  wm._auto_connect_open_network()
  if failure == "timeout":
    wifi.connected(ssid="Cafe", is_connected=False)
    wifi.clock[0] = 60.0
  elif failure == "portal":
    wifi.connected(ssid="Cafe")
    wm._wifi_has_internet.return_value = False
  else:
    wifi.disconnected()
  wm._auto_connect_open_network()
  if failure != "dropped_unverified":
    assert wifi.calls("forget")[-1] == ["forget", "Cafe"]
  assert wm._auto_open_connection is None
  assert wm._params.get("AutoOpenWifiSsid") is None
  assert wm._auto_open_cooldown["Cafe"] == wifi.clock[0] + AUTO_OPEN_RETRY_SECONDS
  assert not wm._forgetting
  wifi.disconnected()
  wifi.clock[0] += AUTO_OPEN_RETRY_SECONDS - 1
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 1
  wifi.clock[0] += 1
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 2


def test_working_connection_stays_and_is_periodically_rechecked(wifi):
  wm = wifi.wm
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  wm._wifi_has_internet.assert_called_once_with(WIFI_IFACE)
  assert wm._auto_open_connection.verified
  assert not wm.is_connection_saved("Cafe")
  assert "Cafe" not in wm.saved_ssids
  wifi.clock[0] += AUTO_OPEN_RECHECK_SECONDS - 1
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 1

  # A single transient probe miss triggers a quick retry without tearing down the connection.
  wifi.clock[0] += 1
  wm._wifi_has_internet.return_value = False
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 2
  assert wm._auto_open_connection.failed_checks == 1
  assert not wifi.calls("forget")
  wifi.clock[0] += SCAN_PERIOD_SECONDS - 1
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 2
  wifi.clock[0] += 1
  wm._wifi_has_internet.return_value = True
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 3
  assert wm._auto_open_connection.failed_checks == 0
  assert not wifi.calls("forget")

  # Two consecutive failed rechecks disconnect and cool down the network.
  wifi.clock[0] += AUTO_OPEN_RECHECK_SECONDS
  wm._wifi_has_internet.return_value = False
  wm._auto_connect_open_network()
  assert not wifi.calls("forget")
  wifi.clock[0] += SCAN_PERIOD_SECONDS
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 1
  assert wifi.calls("forget")[-1] == ["forget", "Cafe"]


def test_opt_out_disconnects_only_the_automatic_connection(wifi):
  wm = wifi.wm
  wm._auto_open_cooldown["Stale"] = 9999.0
  wm._auto_open_failures["Stale"] = 2
  wm._auto_connect_open_network()
  wm.set_auto_connect_open_wifi(False)
  wm._auto_connect_open_network()
  assert wifi.calls("forget")[-1] == ["forget", "Cafe"]
  assert "Cafe" not in wm._auto_open_cooldown
  assert "Cafe" not in wm._auto_open_failures
  wm._auto_connect_open_network()
  assert len(wifi.calls("forget")) == 1
  wm.set_auto_connect_open_wifi(True)
  assert wm._auto_open_cooldown == {}
  assert wm._auto_open_failures == {}
  wm._params = None
  wm.set_auto_connect_open_wifi(False)


def test_failed_probe_cannot_disconnect_manual_replacement(wifi):
  wm = wifi.wm
  wm._auto_connect_open_network()
  wifi.connected(ssid="Cafe")

  def manual_replacement(_interface):
    wm.activate_connection("Home")
    return False

  wm._wifi_has_internet.side_effect = manual_replacement
  wm._auto_connect_open_network()
  # activate("Home") is sent BEFORE forget("Cafe") so networkd switches away cleanly.
  assert wifi.sent[-2:] == [["activate", "Home"], ["forget", "Cafe"]]
  assert wm.connecting_to_ssid == "Home"


@pytest.mark.parametrize("code,returncode,expected", [(b"204", 0, True), (b"302", 0, False), (b"200", 0, False), (b"204", 60, False)])
def test_connectivity_requires_verified_wifi_https_response(wifi, monkeypatch, code, returncode, expected):
  run = Mock(return_value=SimpleNamespace(stdout=code, returncode=returncode))
  monkeypatch.setattr("openpilot.system.ui.lib.wifi_manager.subprocess.run", run)
  assert WifiManager._wifi_has_internet(wifi.wm, WIFI_IFACE) == expected
  command = run.call_args.args[0]
  assert command[0:2] == ["curl", "--disable"]
  assert command[command.index("--interface") + 1] == f"if!{WIFI_IFACE}"
  assert command[command.index("--noproxy") + 1] == "*"
  assert command[command.index("--max-time") + 1] == "10"
  assert command[-1].startswith("https://")
  assert not {"--insecure", "-k", "--location", "-L"} & set(command)


@pytest.mark.parametrize("error", [OSError(), subprocess.TimeoutExpired("curl", 12)])
def test_probe_failure_is_unusable_wifi(wifi, monkeypatch, error):
  monkeypatch.setattr("openpilot.system.ui.lib.wifi_manager.subprocess.run", Mock(side_effect=error))
  assert not WifiManager._wifi_has_internet(wifi.wm, WIFI_IFACE)
  assert not WifiManager._wifi_has_internet(wifi.wm, "")


def test_network_settings_toggle_controls_the_same_policy(wifi, monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.system.ui.widgets import network

  monkeypatch.setattr(network.gui_app, "font", lambda *args: rl.Font())
  monkeypatch.setattr(network, "Keyboard", Mock())
  monkeypatch.setenv("PARAMS_ROOT", str(tmp_path / "ui_params"))
  wm = wifi.wm
  wm.add_callbacks = Mock()
  panel = network.AdvancedNetworkSettings(wm)
  assert panel._auto_open_action.get_state()
  auto_item = panel._scroller._items[0]
  panel._auto_open_action.set_state(False)
  auto_item.callback()
  assert not wm.auto_connect_open_wifi
  panel._auto_open_action.set_state(True)
  auto_item.callback()
  assert wm.auto_connect_open_wifi


def test_security_flags_cannot_misclassify_encrypted_network_as_open():
  assert get_security_type("[ESS]") == SecurityType.OPEN
  assert get_security_type("[OWE-TRANS-OPEN][ESS]") == SecurityType.OPEN
  assert get_security_type("[WPA2-PSK-CCMP][ESS]") == SecurityType.WPA
  assert get_security_type("[WPA2-EAP-CCMP][ESS]") == SecurityType.UNSUPPORTED
  assert get_security_type("[WEP][ESS]") == SecurityType.UNSUPPORTED
  assert get_security_type("[OWE-CCMP][ESS]") == SecurityType.UNSUPPORTED


def test_weak_open_networks_are_skipped(wifi):
  wm = wifi.wm
  wm._networks = [Network("WeakCafe", AUTO_OPEN_MIN_STRENGTH - 1, SecurityType.OPEN, False)]
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wm._networks.append(Network("Cafe", AUTO_OPEN_MIN_STRENGTH, SecurityType.OPEN, False))
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 1
  assert wifi.calls("connect")[0][1] == "Cafe"


def test_onroad_dwell_guard_avoids_driveby_networks(wifi):
  wm = wifi.wm
  wm._params.put_bool("IsOffroad", False, block=True)
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wifi.clock[0] += AUTO_OPEN_ONROAD_DWELL_SECONDS - 1
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")

  # Vanishing between scans resets the dwell timer.
  wm._networks = []
  wm._auto_connect_open_network()
  wm._networks = [Network("Cafe", 60, SecurityType.OPEN, False)]
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wifi.clock[0] += AUTO_OPEN_ONROAD_DWELL_SECONDS - 1
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wifi.clock[0] += 1
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 1

  # Offroad joins immediately once seen without extra dwell wait.
  wm._auto_open_connection = None
  wm._write_persisted_auto_open_ssid(None)
  wm._auto_open_seen_since.clear()
  wifi.disconnected()
  wm._params.put_bool("IsOffroad", True, block=True)
  wm._networks = [Network("Library", 60, SecurityType.OPEN, False)]
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 2


def test_stale_scan_results_do_not_trigger_connection(wifi):
  wm = wifi.wm
  wm._last_networks_update = 0.0
  wifi.clock[0] = AUTO_OPEN_SCAN_STALE_SECONDS + 1
  wm._auto_connect_open_network()
  assert not wifi.calls("connect")
  wm._last_networks_update = wifi.clock[0]
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 1


@pytest.mark.parametrize("saved_visible", [False, True])
def test_fast_fallback_after_portal_failure_respects_saved_network_visibility(wifi, saved_visible):
  wm = wifi.wm
  wm._networks = [Network("Starbucks", 90, SecurityType.OPEN, False), Network("Cafe", 60, SecurityType.OPEN, False)]
  if saved_visible:
    wm._networks.append(Network("Home", 70, SecurityType.WPA, False))
  wm._wifi_has_internet.return_value = False
  wm._auto_connect_open_network()
  assert wm._auto_open_connection.ssid == "Starbucks"
  wifi.connected()
  wm._auto_connect_open_network()
  assert wm._auto_open_connection is None
  wifi.disconnected()
  wm._auto_connect_open_network()
  if saved_visible:
    assert len(wifi.calls("connect")) == 1
    wifi.clock[0] += 30.0
    wm._auto_connect_open_network()
  assert len(wifi.calls("connect")) == 2
  assert wifi.calls("connect")[1][1] == "Cafe"


def test_saved_network_handoff_prefers_newly_visible_saved_network(wifi):
  wm = wifi.wm
  wm._networks = [Network("Cafe", 50, SecurityType.OPEN, False), Network("BrokenSaved", 70, SecurityType.WPA, False)]
  wm._state = {**wm._state, "saved": ["Home", "BrokenSaved", "Hotspot"]}
  wm._auto_connect_open_network()
  assert wm._auto_open_connection.initial_saved_ssids == frozenset({"BrokenSaved"})
  wifi.connected()
  wm._auto_connect_open_network()
  assert not wifi.calls("activate")

  # Previously invisible saved network appears -> hand off cleanly and forget Cafe afterwards.
  wm._networks.extend([Network("Hotspot", 100, SecurityType.OPEN, True), Network("Home", 60, SecurityType.WPA, False)])
  wm._auto_connect_open_network()
  assert wifi.sent[-2:] == [["activate", "Home"], ["forget", "Cafe"]]
  assert wm._auto_open_connection is None
  assert wm._params.get("AutoOpenWifiSsid") is None
  assert "Cafe" not in wm._auto_open_cooldown
  assert wm._saved_handoff_cooldown["Home"] == wifi.clock[0] + AUTO_OPEN_SAVED_HANDOFF_COOLDOWN_SECONDS


def test_manual_replacement_promotion_and_clean_verified_drop(wifi):
  wm = wifi.wm
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  wifi.connected(ssid="Home", auto_open=False)
  wm._auto_connect_open_network()
  assert wm._auto_open_connection is None
  assert wifi.calls("forget")[-1] == ["forget", "Cafe"]
  assert "Cafe" not in wm._auto_open_cooldown

  # Clean drop after verification forgets the open keyfile and uses short 60s retry.
  wifi.sent.clear()
  wifi.disconnected()
  wifi.clock[0] += 30.0
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  assert wm._auto_open_connection.verified
  wifi.disconnected()
  wm._auto_connect_open_network()
  assert wm._auto_open_connection is None
  assert wifi.calls("forget")[-1] == ["forget", "Cafe"]
  assert wm._auto_open_cooldown["Cafe"] == wifi.clock[0] + AUTO_OPEN_DROPPED_RETRY_SECONDS
  assert wm._auto_open_failures.get("Cafe", 0) == 0

  # Manual connection to the SAME open SSID promotes it without calling forget.
  wifi.sent.clear()
  wm._auto_open_failures["Cafe"] = 2
  wm.connect_to_network("Cafe", "")
  assert "Cafe" not in wm._auto_open_cooldown
  assert "Cafe" not in wm._auto_open_failures
  assert not wifi.calls("forget")

  # Manual connection to a DIFFERENT SSID connects first then forgets the old open SSID.
  wifi.sent.clear()
  wifi.disconnected()
  wifi.clock[0] += AUTO_OPEN_DROPPED_RETRY_SECONDS
  wm._auto_connect_open_network()
  wifi.connected(ssid="Cafe")
  wm.connect_to_network("Other", "secret123")
  assert wifi.sent[-2:] == [["connect", "Other", "secret123", False], ["forget", "Cafe"]]

  # Manual activate_connection clears cooldowns, failures, and handoff cooldown.
  wm._auto_open_cooldown["Home"] = 999.0
  wm._auto_open_failures["Home"] = 3
  wm._saved_handoff_cooldown["Home"] = 999.0
  wm.activate_connection("Home")
  assert "Home" not in wm._auto_open_cooldown
  assert "Home" not in wm._auto_open_failures
  assert "Home" not in wm._saved_handoff_cooldown


def test_exponential_backoff_caps_and_resets_on_verified_success(wifi):
  wm = wifi.wm
  wm._wifi_has_internet.return_value = False
  expected_delays = [AUTO_OPEN_RETRY_SECONDS, AUTO_OPEN_RETRY_SECONDS * 2, AUTO_OPEN_MAX_RETRY_SECONDS, AUTO_OPEN_MAX_RETRY_SECONDS]
  for delay in expected_delays:
    wm._auto_connect_open_network()
    wifi.connected()
    wm._auto_connect_open_network()
    assert wm._auto_open_cooldown["Cafe"] == wifi.clock[0] + delay
    wifi.disconnected()
    wifi.clock[0] += delay

  wm._wifi_has_internet.return_value = True
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  assert "Cafe" not in wm._auto_open_failures


def test_fallback_probe_handles_primary_network_failure_but_stops_on_portal(wifi, monkeypatch):
  calls = []

  def fake_run(cmd, **_kwargs):
    calls.append(cmd)
    if len(calls) == 1 and fake_run.first_error is not None:
      if isinstance(fake_run.first_error, Exception):
        raise fake_run.first_error
      return fake_run.first_error
    return SimpleNamespace(stdout=fake_run.second_code, returncode=0)

  fake_run.first_error = subprocess.TimeoutExpired("curl", 12)
  fake_run.second_code = b"204"
  monkeypatch.setattr("openpilot.system.ui.lib.wifi_manager.subprocess.run", fake_run)
  assert WifiManager._wifi_has_internet(wifi.wm, WIFI_IFACE)
  assert [c[-1] for c in calls] == list(AUTO_OPEN_PROBE_URLS)

  calls.clear()
  fake_run.first_error = SimpleNamespace(stdout=b"302", returncode=0)
  assert not WifiManager._wifi_has_internet(wifi.wm, WIFI_IFACE)
  assert len(calls) == 1
