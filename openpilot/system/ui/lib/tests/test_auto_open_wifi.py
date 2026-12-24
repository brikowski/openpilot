import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.common.params import Params
from openpilot.system import networkd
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
  NO_STATE,
  SCAN_PERIOD_SECONDS,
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
  wm._sent_auto_open_scan = 0.0
  wm._supports_ephemeral = True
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
  wm._sock.send.side_effect = lambda data: sent.append(json.loads(data.decode()))

  def calls(name: str) -> list[list]:
    return [msg for msg in sent if msg[0] == name]

  def connected(token: str | None = None, ssid: str | None = None, ip: str = "10.0.0.2", is_connected: bool = True,
                auto_open: bool = True):
    if auto_open and token is None and wm._auto_open_connection is not None:
      token = wm._auto_open_connection.token
      ssid = ssid or wm._auto_open_connection.ssid
    wm._state = {**wm._state, "ssid": ssid, "connected": is_connected, "ip": ip if is_connected else "",
                 "hotspot": False, "ephemeral": token}

  def disconnected():
    wm._state = {**wm._state, "ssid": None, "connected": False, "ip": "", "hotspot": False, "ephemeral": None}

  return SimpleNamespace(wm=wm, clock=clock, sent=sent, calls=calls, connected=connected, disconnected=disconnected)


def test_default_enabled_and_persistent_opt_out(wifi, tmp_path):
  wm = wifi.wm
  assert wm.auto_connect_open_wifi
  wm.set_auto_connect_open_wifi(False)
  assert not wm.auto_connect_open_wifi
  assert Params(str(tmp_path / "params")).get_bool("DisableAutoConnectOpenWifi")
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")
  wm.set_auto_connect_open_wifi(True)
  wifi.clock[0] += 30.0
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 1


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
  assert not wifi.calls("connect_ephemeral")
  wifi.clock[0] = 30.0
  wm._auto_connect_open_network()
  cmd, ssid, token = wifi.calls("connect_ephemeral")[0]
  assert cmd == "connect_ephemeral"
  assert ssid == "Library"
  assert token == wm._auto_open_connection.token
  assert "Library" not in wm._state["saved"]


@pytest.mark.parametrize("state", [
  {"ssid": "Home", "connected": True},
  {"ssid": "Home", "connected": False},
  {"hotspot": True},
  {"ephemeral": "other-token"},
])
def test_never_replaces_an_existing_connection_or_hotspot(wifi, state):
  wifi.wm._state = {**wifi.wm._state, **state}
  wifi.wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")
  assert not wifi.calls("cancel_ephemeral")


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
  assert not wifi.calls("connect_ephemeral")


def test_background_scan_period_transitions(wifi):
  wm = wifi.wm
  wm._active = False
  wm._sync_auto_open_scan()
  assert wifi.calls("auto_open_scan")[-1] == ["auto_open_scan", float(AUTO_OPEN_SCAN_SECONDS)]

  wm._auto_connect_open_network()
  wifi.connected()
  wm._sync_auto_open_scan()
  assert wifi.calls("auto_open_scan")[-1] == ["auto_open_scan", float(AUTO_OPEN_SAVED_SCAN_SECONDS)]

  wm._active = True
  wm._sync_auto_open_scan()
  assert wifi.calls("auto_open_scan")[-1] == ["auto_open_scan", 0.0]

  wm._active = False
  wm.set_auto_connect_open_wifi(False)
  wm._sync_auto_open_scan()
  assert wm._sent_auto_open_scan == 0.0

  # Graceful no-op when talking to stock networkd without ephemeral capability.
  wifi.sent.clear()
  wm._supports_ephemeral = False
  wm.set_auto_connect_open_wifi(True)
  wm._sync_auto_open_scan()
  assert not wifi.calls("auto_open_scan")
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")


@pytest.mark.parametrize("failure", ["timeout", "portal", "dropped_unverified"])
def test_failed_attempt_is_temporarily_skipped(wifi, failure):
  wm = wifi.wm
  wm._auto_connect_open_network()
  token = wm._auto_open_connection.token
  if failure == "timeout":
    wifi.connected(token=token, ssid="Cafe", is_connected=False)
    wifi.clock[0] = 60.0
  elif failure == "portal":
    wifi.connected(token=token, ssid="Cafe")
    wm._wifi_has_internet.return_value = False
  else:
    wifi.disconnected()
  wm._auto_connect_open_network()
  if failure != "dropped_unverified":
    assert wifi.calls("cancel_ephemeral")[-1] == ["cancel_ephemeral", token]
  assert wm._auto_open_connection is None
  assert wm._auto_open_cooldown["Cafe"] == wifi.clock[0] + AUTO_OPEN_RETRY_SECONDS
  wifi.disconnected()
  wifi.clock[0] += AUTO_OPEN_RETRY_SECONDS - 1
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 1
  wifi.clock[0] += 1
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 2


def test_working_connection_stays_and_is_periodically_rechecked(wifi):
  wm = wifi.wm
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  wm._wifi_has_internet.assert_called_once_with(networkd.IFACE)
  assert wm._auto_open_connection.verified
  wifi.clock[0] += AUTO_OPEN_RECHECK_SECONDS - 1
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 1

  # A single transient probe miss triggers a quick retry without tearing down the connection.
  wifi.clock[0] += 1
  wm._wifi_has_internet.return_value = False
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 2
  assert wm._auto_open_connection.failed_checks == 1
  assert not wifi.calls("cancel_ephemeral")
  wifi.clock[0] += SCAN_PERIOD_SECONDS - 1
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 2
  wifi.clock[0] += 1
  wm._wifi_has_internet.return_value = True
  wm._auto_connect_open_network()
  assert wm._wifi_has_internet.call_count == 3
  assert wm._auto_open_connection.failed_checks == 0
  assert not wifi.calls("cancel_ephemeral")

  # Two consecutive failed rechecks disconnect and cool down the network.
  wifi.clock[0] += AUTO_OPEN_RECHECK_SECONDS
  wm._wifi_has_internet.return_value = False
  wm._auto_connect_open_network()
  assert not wifi.calls("cancel_ephemeral")
  wifi.clock[0] += SCAN_PERIOD_SECONDS
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 1
  assert len(wifi.calls("cancel_ephemeral")) == 1


def test_opt_out_disconnects_only_the_automatic_connection(wifi):
  wm = wifi.wm
  wm._auto_open_cooldown["Stale"] = 9999.0
  wm._auto_open_failures["Stale"] = 2
  wm._auto_connect_open_network()
  token = wm._auto_open_connection.token
  wm.set_auto_connect_open_wifi(False)
  wm._auto_connect_open_network()
  assert wifi.calls("cancel_ephemeral")[-1] == ["cancel_ephemeral", token]
  assert "Cafe" not in wm._auto_open_cooldown
  assert "Cafe" not in wm._auto_open_failures
  wm._auto_connect_open_network()
  assert len(wifi.calls("cancel_ephemeral")) == 1
  wm.set_auto_connect_open_wifi(True)
  assert wm._auto_open_cooldown == {}
  assert wm._auto_open_failures == {}
  wm._params = None
  wm.set_auto_connect_open_wifi(False)


def test_failed_probe_cannot_disconnect_manual_replacement(wifi):
  wm = wifi.wm
  wm._auto_connect_open_network()
  token = wm._auto_open_connection.token
  wifi.connected(token=token, ssid="Cafe")

  def manual_replacement(_interface):
    wm.activate_connection("Home")
    return False

  wm._wifi_has_internet.side_effect = manual_replacement
  wm._auto_connect_open_network()
  assert wifi.calls("cancel_ephemeral")[-1] == ["cancel_ephemeral", token]
  assert wm.connecting_to_ssid == "Home"


@pytest.mark.parametrize("code,returncode,expected", [(b"204", 0, True), (b"302", 0, False), (b"200", 0, False), (b"204", 60, False)])
def test_connectivity_requires_verified_wifi_https_response(wifi, monkeypatch, code, returncode, expected):
  run = Mock(return_value=SimpleNamespace(stdout=code, returncode=returncode))
  monkeypatch.setattr("openpilot.system.ui.lib.wifi_manager.subprocess.run", run)
  assert WifiManager._wifi_has_internet(wifi.wm, "wlan0") == expected
  command = run.call_args.args[0]
  assert command[0:2] == ["curl", "--disable"]
  assert command[command.index("--interface") + 1] == "if!wlan0"
  assert command[command.index("--noproxy") + 1] == "*"
  assert command[command.index("--max-time") + 1] == "10"
  assert command[-1].startswith("https://")
  assert not {"--insecure", "-k", "--location", "-L"} & set(command)


@pytest.mark.parametrize("error", [OSError(), subprocess.TimeoutExpired("curl", 12)])
def test_probe_failure_is_unusable_wifi(wifi, monkeypatch, error):
  monkeypatch.setattr("openpilot.system.ui.lib.wifi_manager.subprocess.run", Mock(side_effect=error))
  assert not WifiManager._wifi_has_internet(wifi.wm, "wlan0")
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
  assert not wifi.calls("connect_ephemeral")
  wm._networks.append(Network("Cafe", AUTO_OPEN_MIN_STRENGTH, SecurityType.OPEN, False))
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 1
  assert wifi.calls("connect_ephemeral")[0][1] == "Cafe"


def test_onroad_dwell_guard_avoids_driveby_networks(wifi):
  wm = wifi.wm
  wm._params.put_bool("IsOffroad", False, block=True)
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")
  wifi.clock[0] += AUTO_OPEN_ONROAD_DWELL_SECONDS - 1
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")

  # Vanishing between scans resets the dwell timer.
  wm._networks = []
  wm._auto_connect_open_network()
  wm._networks = [Network("Cafe", 60, SecurityType.OPEN, False)]
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")
  wifi.clock[0] += AUTO_OPEN_ONROAD_DWELL_SECONDS - 1
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")
  wifi.clock[0] += 1
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 1

  # Offroad joins immediately once seen without extra dwell wait.
  wm._auto_open_connection = None
  wm._auto_open_seen_since.clear()
  wifi.disconnected()
  wm._params.put_bool("IsOffroad", True, block=True)
  wm._networks = [Network("Library", 60, SecurityType.OPEN, False)]
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 2


def test_stale_scan_results_do_not_trigger_connection(wifi):
  wm = wifi.wm
  wm._last_networks_update = 0.0
  wifi.clock[0] = AUTO_OPEN_SCAN_STALE_SECONDS + 1
  wm._auto_connect_open_network()
  assert not wifi.calls("connect_ephemeral")
  wm._last_networks_update = wifi.clock[0]
  wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 1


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
    assert len(wifi.calls("connect_ephemeral")) == 1
    wifi.clock[0] += 30.0
    wm._auto_connect_open_network()
  assert len(wifi.calls("connect_ephemeral")) == 2
  assert wifi.calls("connect_ephemeral")[1][1] == "Cafe"


def test_saved_network_handoff_prefers_newly_visible_saved_network(wifi):
  wm = wifi.wm
  wm._networks = [Network("Cafe", 50, SecurityType.OPEN, False), Network("BrokenSaved", 70, SecurityType.WPA, False)]
  wm._state = {**wm._state, "saved": ["Home", "BrokenSaved", "Hotspot"]}
  wm._auto_connect_open_network()
  assert wm._auto_open_connection.initial_saved_ssids == frozenset({"BrokenSaved"})
  wifi.connected()
  wm._auto_connect_open_network()
  assert not wifi.calls("activate")

  # Previously invisible saved network appears -> hand off cleanly without blacklisting Cafe.
  wm._networks.extend([Network("Hotspot", 100, SecurityType.OPEN, True), Network("Home", 60, SecurityType.WPA, False)])
  wm._auto_connect_open_network()
  assert wifi.calls("activate")[-1] == ["activate", "Home"]
  assert not wifi.calls("cancel_ephemeral")
  assert wm._auto_open_connection is None
  assert "Cafe" not in wm._auto_open_cooldown
  assert wm._saved_handoff_cooldown["Home"] == wifi.clock[0] + AUTO_OPEN_SAVED_HANDOFF_COOLDOWN_SECONDS


def test_manual_replacement_and_clean_verified_drop_and_manual_connect(wifi):
  wm = wifi.wm
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  wifi.connected(token=None, ssid="Home", auto_open=False)
  wm._auto_connect_open_network()
  assert wm._auto_open_connection is None
  assert not wifi.calls("cancel_ephemeral")
  assert "Cafe" not in wm._auto_open_cooldown

  # Clean drop after verification uses short 60s retry without escalating backoff.
  wifi.disconnected()
  wifi.clock[0] += 30.0
  wm._auto_connect_open_network()
  wifi.connected()
  wm._auto_connect_open_network()
  assert wm._auto_open_connection.verified
  wifi.disconnected()
  wm._auto_connect_open_network()
  assert wm._auto_open_connection is None
  assert wm._auto_open_cooldown["Cafe"] == wifi.clock[0] + AUTO_OPEN_DROPPED_RETRY_SECONDS
  assert wm._auto_open_failures.get("Cafe", 0) == 0

  # Manual connection clears cooldown and backoff.
  wm._auto_open_failures["Cafe"] = 2
  wm.connect_to_network("Cafe", "")
  assert "Cafe" not in wm._auto_open_cooldown
  assert "Cafe" not in wm._auto_open_failures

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
  assert WifiManager._wifi_has_internet(wifi.wm, "wlan0")
  assert [c[-1] for c in calls] == list(AUTO_OPEN_PROBE_URLS)

  calls.clear()
  fake_run.first_error = SimpleNamespace(stdout=b"302", returncode=0)
  assert not WifiManager._wifi_has_internet(wifi.wm, "wlan0")
  assert len(calls) == 1


def _make_networkd(monkeypatch):
  nd = networkd.Networkd.__new__(networkd.Networkd)
  nd.ctrl = Mock()
  nd.ctrl.unread = []
  nd.ctrl.add_network.return_value = 7
  nd.ctrl.request.return_value = "OK"
  nd.ctrl.status.return_value = {"wpa_state": "DISCONNECTED"}
  nd.ctrl.scan_results.return_value = [("0", "-55", "[ESS]", "Cafe")]
  nd.leases = {}
  nd.dnsmasq = None
  nd.hotspot_password = "password123"
  nd.used = 0
  nd.networks = []
  nd.networks_seq = 0
  nd.last_scan = 0.0
  nd.running = True
  nd.saved = {}
  nd.attempt = None
  nd.hotspot = None
  nd.ephemeral = None
  nd.temporary = None
  nd.network = ""
  nd.ssid = None
  nd.ip = ""
  nd.metered = 0
  nd.wrong_password = ""
  nd.only_looked = False
  nd.enable_at = float("inf")
  nd.no_address_since = 0.0
  nd.clients = {}
  monkeypatch.setattr(networkd, "stop_hotspot", lambda: None)
  monkeypatch.setattr(networkd, "flush", lambda iface: None)
  monkeypatch.setattr(networkd, "write_keyfile", Mock(side_effect=AssertionError("ephemeral must not write keyfile")))
  return nd


def test_networkd_ephemeral_lifecycle_and_token_scoping(monkeypatch):
  nd = _make_networkd(monkeypatch)
  nd.saved["Home"] = Mock()

  # Rejects already-saved SSID.
  nd.do_connect_ephemeral("Home", "tok0")
  assert nd.ephemeral is None
  nd.ctrl.add_network.assert_not_called()

  # Connects ephemeral open network and keeps it out of saved/keyfiles on join.
  nd.do_connect_ephemeral("Cafe", "tok1")
  assert nd.ephemeral == ("tok1", "Cafe")
  assert nd.temporary == 7
  assert nd.attempt.ephemeral_token == "tok1"
  nd.ip = "10.0.0.5"
  nd.joined(nd.attempt)
  assert nd.attempt is None
  assert "Cafe" not in nd.saved
  assert nd.temporary == 7
  assert nd.ephemeral == ("tok1", "Cafe")

  # Rejects overlapping ephemeral request while connected.
  nd.network = "7"
  nd.do_connect_ephemeral("Other", "tok2")
  assert nd.ephemeral == ("tok1", "Cafe")

  # Stale token does not cancel active ephemeral connection.
  nd.do_cancel_ephemeral("wrong-token")
  assert nd.ephemeral == ("tok1", "Cafe")

  # Matching token removes temporary network and clears state.
  nd.do_cancel_ephemeral("tok1")
  assert nd.ephemeral is None
  assert nd.temporary is None
  assert nd.ssid is None
  assert nd.ip == ""
  nd.ctrl.request.assert_any_call("REMOVE_NETWORK 7")
  nd.ctrl.ok.assert_any_call("ENABLE_NETWORK all")


def test_networkd_auto_cancel_on_ephemeral_drop_and_bg_scan(monkeypatch):
  nd = _make_networkd(monkeypatch)
  clock = [100.0]
  monkeypatch.setattr(networkd.time, "monotonic", lambda: clock[0])

  # Dropped ephemeral connection auto-cancels and re-enables saved networks.
  nd.ephemeral = ("tok1", "Cafe")
  nd.temporary = 7
  nd.ctrl.status.return_value = {"wpa_state": "DISCONNECTED"}
  nd.wifi()
  assert nd.ephemeral is None
  assert nd.temporary is None
  nd.ctrl.request.assert_any_call("REMOVE_NETWORK 7")

  # Background scan refreshes networks and bumps networks_seq.
  sock = Mock()
  client = networkd.Client()
  nd.clients[sock] = client
  sock.recv.return_value = json.dumps(["auto_open_scan", 30.0]).encode()
  nd.receive(sock)
  assert client.auto_open_scan == 30.0
  assert nd.networks_seq == 1
  nd.network = ""
  nd.last_scan = 0.0
  clock[0] += 31.0
  nd.ctrl.unread = ["CTRL-EVENT-SCAN-RESULTS"]
  nd.wifi()
  assert nd.networks_seq == 2
  nd.ctrl.request.assert_any_call("SCAN")
