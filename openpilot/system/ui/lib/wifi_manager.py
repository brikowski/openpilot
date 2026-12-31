import atexit
import json
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any

from openpilot.common.swaglog import cloudlog

try:
  from openpilot.common.params import Params
except (ImportError, OSError):
  Params = None

SOCKET = Path("/run/networkd/socket")  # networkd is in AGNOS
WIFI_IFACE = "wlan0"

SCAN_PERIOD_SECONDS = 5
AUTO_OPEN_SCAN_WINDOW_SECONDS = 7
AUTO_OPEN_SCAN_SECONDS = 30
AUTO_OPEN_CONNECT_SECONDS = 30
AUTO_OPEN_RETRY_SECONDS = 15 * 60
AUTO_OPEN_MAX_RETRY_SECONDS = 60 * 60
AUTO_OPEN_DROPPED_RETRY_SECONDS = 60
AUTO_OPEN_RECHECK_SECONDS = 60
AUTO_OPEN_MAX_FAILED_RECHECKS = 2
AUTO_OPEN_MIN_STRENGTH = 35
AUTO_OPEN_ONROAD_DWELL_SECONDS = 30
AUTO_OPEN_SCAN_STALE_SECONDS = 90
AUTO_OPEN_SAVED_SCAN_SECONDS = 120
AUTO_OPEN_SAVED_HANDOFF_COOLDOWN_SECONDS = 5 * 60
AUTO_OPEN_PROBE_URLS = (
  "https://connectivitycheck.gstatic.com/generate_204",
  "https://cp.cloudflare.com/generate_204",
)

# what networkd sends
NO_STATE: dict[str, Any] = {
  "ssid": None, "connected": False, "ip": "", "metered": 0, "networks": [],
  "saved": [], "wrong_password": None, "hotspot": False, "hotspot_password": "", "seen": 0,
}


def normalize_ssid(ssid: str) -> str:
  return ssid.replace("’", "'")  # for iPhone hotspots


class SecurityType(IntEnum):
  OPEN = 0
  WPA = 1
  WPA2 = 2
  WPA3 = 3
  UNSUPPORTED = 4


class MeteredType(IntEnum):
  UNKNOWN = 0
  YES = 1
  NO = 2


@dataclass(frozen=True)
class Network:
  ssid: str
  strength: int
  security_type: SecurityType
  is_tethering: bool


class ConnectStatus(IntEnum):
  DISCONNECTED = 0
  CONNECTING = 1
  CONNECTED = 2


@dataclass(frozen=True)
class WifiState:
  ssid: str | None = None
  status: ConnectStatus = ConnectStatus.DISCONNECTED


@dataclass
class AutoOpenConnection:
  ssid: str
  deadline: float
  next_check: float = 0.0
  verified: bool = False
  failed_checks: int = 0
  initial_saved_ssids: frozenset[str] = frozenset()


def get_security_type(flags: str) -> SecurityType:
  if "PSK" in flags.replace("FT/PSK", ""):  # the driver can't do only 802.11r
    return SecurityType.WPA
  flags = flags.replace("[OWE-TRANS-OPEN]", "")  # an open network, whose encrypted twin has another name
  return SecurityType.UNSUPPORTED if "WPA" in flags or "RSN" in flags or "WEP" in flags or "OWE" in flags else SecurityType.OPEN


def parse_scan_results(results: list[list[str]], tethering_ssid: str | None) -> list[Network]:
  """The strongest access point of each network"""
  networks: dict[str, Network] = {}
  for _, dbm, flags, ssid in sorted(results, key=lambda r: int(r[1])):  # the strongest of a name last
    strength = round((max(-100, min(-40, int(dbm))) + 100) / 60 * 100)  # NetworkManager's scale
    if ssid.strip("\0"):
      networks[ssid] = Network(ssid, strength, get_security_type(flags), False)
  if tethering_ssid is not None:  # a scan doesn't show it
    networks[tethering_ssid] = Network(tethering_ssid, 100, SecurityType.WPA, True)
  return list(networks.values())


class WifiManager:
  """networkd runs Wi-Fi. This sends it what the user wants, runs open-Wi-Fi policy, and shows the state it sends back"""
  def __init__(self):
    self._active = True  # networkd scans while this is on
    self._ipv4_forward = False
    self._exit = False
    self._lock = threading.RLock()

    self._sock: socket.socket | None = None
    self._sent = 0
    self._networkd_active = False
    self._bg_scan_until = 0.0
    self._next_bg_scan = 0.0
    self._state: dict[str, Any] = dict(NO_STATE)  # what the user just picked is in here at once
    self._networks: list[Network] = []  # an unsorted list of available Networks. a Network can be comprised of multiple APs
    self._forgetting: list[str] = []
    self._callback_queue: list[Callable[[], None]] = []

    self._params = Params() if Params is not None else None
    self._user_epoch = 0
    self._last_networks_update: float | None = None
    self._auto_open_connection: AutoOpenConnection | None = None
    self._auto_open_cooldown: dict[str, float] = {}
    self._auto_open_failures: dict[str, int] = {}
    self._auto_open_seen_since: dict[str, float] = {}
    self._auto_open_idle_since = time.monotonic()
    self._saved_handoff_cooldown: dict[str, float] = {}

    self._tethering_ssid = "weedle"
    if Params is not None:
      dongle_id = Params().get("DongleId")
      if dongle_id:
        self._tethering_ssid += "-" + dongle_id[:4]

    # Callbacks
    self._need_auth: list[Callable[[str], None]] = []
    self._activated: list[Callable[[], None]] = []
    self._forgotten: list[Callable[[str | None], None]] = []
    self._networks_updated: list[Callable[[list[Network]], None]] = []
    self._disconnected: list[Callable[[], None]] = []

    self._bg_thread = threading.Thread(target=self._background_loop, daemon=True)
    self._bg_thread.start()
    atexit.register(self.stop)

  def stop(self):
    if not self._exit:
      self._exit = True
      if self._bg_thread.is_alive() and threading.current_thread() is not self._bg_thread:
        self._bg_thread.join(timeout=2)
      with self._lock:
        self._disconnect()

  def __del__(self):
    if hasattr(self, "_exit") and hasattr(self, "_bg_thread"):
      self.stop()

  def add_callbacks(self, need_auth: Callable[[str], None] | None = None,
                    activated: Callable[[], None] | None = None,
                    forgotten: Callable[[str | None], None] | None = None,
                    networks_updated: Callable[[list[Network]], None] | None = None,
                    disconnected: Callable[[], None] | None = None):
    if need_auth is not None:
      self._need_auth.append(need_auth)
    if activated is not None:
      self._activated.append(activated)
    if forgotten is not None:
      self._forgotten.append(forgotten)
    if networks_updated is not None:
      self._networks_updated.append(networks_updated)
    if disconnected is not None:
      self._disconnected.append(disconnected)

  @property
  def networks(self) -> list[Network]:
    # Sort by connected/connecting, then known, then strength, then alphabetically. This is a pure UI ordering and should not affect underlying state.
    with self._lock:
      ssid = self.wifi_state.ssid
      return sorted(self._networks, key=lambda n: (n.ssid != ssid, not self.is_connection_saved(n.ssid), -n.strength, n.ssid.lower()))

  @property
  def wifi_state(self) -> WifiState:
    with self._lock:
      ssid = self._tethering_ssid if self._state["hotspot"] else self._state["ssid"]
      if ssid is None:
        return WifiState()
      return WifiState(ssid, ConnectStatus.CONNECTED if self._state["connected"] else ConnectStatus.CONNECTING)

  @property
  def ipv4_address(self) -> str:
    with self._lock:
      return self._state["ip"]

  @property
  def current_network_metered(self) -> MeteredType:
    with self._lock:
      return MeteredType(self._state["metered"])

  @property
  def connecting_to_ssid(self) -> str | None:
    wifi_state = self.wifi_state
    return wifi_state.ssid if wifi_state.status == ConnectStatus.CONNECTING else None

  @property
  def connected_ssid(self) -> str | None:
    wifi_state = self.wifi_state
    return wifi_state.ssid if wifi_state.status == ConnectStatus.CONNECTED else None

  @property
  def tethering_password(self) -> str:
    with self._lock:
      return self._state["hotspot_password"]

  @property
  def saved_ssids(self) -> list[str]:
    with self._lock:
      ephemeral_ssid = self._auto_open_connection.ssid if self._auto_open_connection is not None else None
      connected = self.connected_ssid
      ssids = [ssid for ssid in self._state["saved"] if ssid != self._tethering_ssid and ssid != ephemeral_ssid]
      return sorted(ssids, key=lambda s: (s != connected, s.lower()))

  @property
  def auto_connect_open_wifi(self) -> bool:
    return self._params is not None and not self._params.get_bool("DisableAutoConnectOpenWifi")

  def set_auto_connect_open_wifi(self, enabled: bool):
    if self._params is None:
      return
    self._params.put_bool("DisableAutoConnectOpenWifi", not enabled, block=True)
    if enabled:
      with self._lock:
        self._auto_open_cooldown.clear()
        self._auto_open_failures.clear()

  def is_tethering_active(self) -> bool:
    with self._lock:
      return self._state["hotspot"]

  def is_connection_saved(self, ssid: str) -> bool:
    with self._lock:
      auto_open_ssid = self._auto_open_connection.ssid if self._auto_open_connection is not None else None
      return ssid in self._state["saved"] and ssid != auto_open_ssid

  # *** requests ***

  def _request(self, *request, **state):
    with self._lock:
      self._state = {**self._state, **state}
      self._send(*request)
      if self._sock is None:  # networkd hangs up when nobody reads for minutes, like under the big screen's keyboard
        self._connect()
        self._send(*request)

  def _send(self, *request):
    with self._lock:
      self._sent += 1
      try:
        if self._sock is not None:
          self._sock.send(json.dumps(request).encode())
      except OSError:
        self._disconnect()

  def _read_persisted_auto_open_ssid(self) -> str | None:
    if self._params is None:
      return None
    try:
      value = self._params.get("AutoOpenWifiSsid")
    except (KeyError, OSError):
      return None
    return value if isinstance(value, str) and value else None

  def _write_persisted_auto_open_ssid(self, ssid: str | None):
    if self._params is None:
      return
    try:
      if ssid:
        self._params.put("AutoOpenWifiSsid", ssid, block=True)
      else:
        self._params.remove("AutoOpenWifiSsid")
    except (KeyError, OSError):
      pass

  def _forget_auto_open_ssid(self, ssid: str, *, clear_state: bool = False):
    with self._lock:
      state_update: dict[str, Any] = {"ssid": None, "connected": False, "ip": ""} if clear_state and self._state["ssid"] == ssid else {}
      self._request("forget", ssid, **state_update)

  def set_active(self, active: bool):
    with self._lock:
      self._active = active
      if not active:
        self._bg_scan_until = 0.0
        period = self._desired_auto_open_scan()
        self._next_bg_scan = time.monotonic() + period if period is not None else 0.0
      self._request("active", active, **({} if active else {"wrong_password": None}))  # no dialog when it's opened hours later
      self._networkd_active = active

  def set_ipv4_forward(self, enabled: bool):
    self._ipv4_forward = enabled

  def connect_to_network(self, ssid: str, password: str, hidden: bool = False):
    with self._lock:
      old_open = self._auto_open_connection.ssid if self._auto_open_connection is not None else None
      self._auto_open_connection = None
      self._write_persisted_auto_open_ssid(None)
      self._auto_open_cooldown.pop(ssid, None)
      self._auto_open_failures.pop(ssid, None)
      self._user_epoch += 1
      self._request("connect", ssid, password, hidden, ssid=ssid, connected=False, ip="", hotspot=False, wrong_password="")
      if old_open is not None and old_open != ssid and old_open in self._state["saved"]:
        self._send("forget", old_open)

  def activate_connection(self, ssid: str):
    with self._lock:
      old_open = self._auto_open_connection.ssid if self._auto_open_connection is not None else None
      self._auto_open_connection = None
      self._write_persisted_auto_open_ssid(None)
      self._auto_open_cooldown.pop(ssid, None)
      self._auto_open_failures.pop(ssid, None)
      self._saved_handoff_cooldown.pop(ssid, None)
      self._user_epoch += 1
      self._request("activate", ssid, ssid=ssid, connected=False, ip="", hotspot=False, wrong_password="")
      if old_open is not None and old_open != ssid and old_open in self._state["saved"]:
        self._send("forget", old_open)

  def forget_connection(self, ssid: str):
    with self._lock:
      if self._auto_open_connection is not None and self._auto_open_connection.ssid == ssid:
        self._auto_open_connection = None
        self._write_persisted_auto_open_ssid(None)
      self._auto_open_cooldown[ssid] = time.monotonic() + AUTO_OPEN_RETRY_SECONDS
      self._forgetting.append(ssid)
      self._request("forget", ssid)

  def set_tethering_active(self, active: bool):
    with self._lock:
      old_open = self._auto_open_connection.ssid if (active and self._auto_open_connection is not None) else None
      if active:
        self._auto_open_connection = None
        self._write_persisted_auto_open_ssid(None)
      self._user_epoch += 1
      self._request("hotspot", active, self._tethering_ssid, self._ipv4_forward, ssid=None, connected=False, ip="", hotspot=active)
      if old_open is not None and old_open in self._state["saved"]:
        self._send("forget", old_open)

  def set_tethering_password(self, password: str):
    self._request("hotspot_password", self._tethering_ssid, password)

  def set_current_network_metered(self, metered: MeteredType):
    self._request("metered", self.wifi_state.ssid, int(metered))

  # *** auto-open Wi-Fi policy ***

  def _background_loop(self):
    next_auto_check = 0.0
    while not self._exit:
      try:
        self._poll_socket()
        now = time.monotonic()
        if now >= next_auto_check or (not self.auto_connect_open_wifi and self._auto_open_connection is not None):
          self._auto_connect_open_network()
          now = time.monotonic()
          next_auto_check = now + SCAN_PERIOD_SECONDS
        self._sync_auto_open_scan()
      except Exception:
        cloudlog.exception("Wi-Fi background poll/auto-connect failed")
      time.sleep(0.5)

  def _desired_auto_open_scan(self) -> float | None:
    with self._lock:
      if self._active or not self.auto_connect_open_wifi or self._state["hotspot"]:
        return None
      if self._auto_open_connection is not None:
        return float(AUTO_OPEN_SAVED_SCAN_SECONDS)
      if self._state["ssid"] is None and not self._state["connected"]:
        return float(AUTO_OPEN_SCAN_SECONDS)
      return None

  def _sync_auto_open_scan(self):
    with self._lock:
      now = time.monotonic()
      period = self._desired_auto_open_scan()
      if period is None:
        self._bg_scan_until = 0.0
      elif now >= self._next_bg_scan and now >= self._bg_scan_until:
        self._bg_scan_until = now + AUTO_OPEN_SCAN_WINDOW_SECONDS
        self._next_bg_scan = now + period
      desired_active = self._active or (now < self._bg_scan_until)
      if self._sock is not None and desired_active != self._networkd_active:
        self._send("active", desired_active)
        self._networkd_active = desired_active

  def _visible_saved_networks(self, saved: set[str], networks: list[Network]) -> list[Network]:
    return [n for n in networks if n.ssid in saved and n.ssid != self._tethering_ssid and n.strength >= AUTO_OPEN_MIN_STRENGTH]

  def _cooldown_auto_open_ssid(self, ssid: str, seconds: float | None = None) -> float:
    if seconds is None:
      failures = self._auto_open_failures.get(ssid, 0)
      seconds = min(AUTO_OPEN_RETRY_SECONDS * (2 ** failures), AUTO_OPEN_MAX_RETRY_SECONDS)
      self._auto_open_failures[ssid] = failures + 1
    self._auto_open_cooldown[ssid] = time.monotonic() + seconds
    return seconds

  def _clear_auto_open_connection(self, *, deactivate: bool = True, forget_if_saved: bool = False, cooldown: bool = True,
                                  cooldown_seconds: float | None = None, reset_idle: bool = True, reason: str = ""):
    with self._lock:
      connection = self._auto_open_connection
      if connection is not None:
        delay = self._cooldown_auto_open_ssid(connection.ssid, cooldown_seconds) if cooldown else 0.0
        self._auto_open_connection = None
        self._write_persisted_auto_open_ssid(None)
        if deactivate:
          self._forget_auto_open_ssid(connection.ssid, clear_state=True)
        elif forget_if_saved and connection.ssid in self._state["saved"]:
          self._forget_auto_open_ssid(connection.ssid, clear_state=False)
        cloudlog.info(f"Auto-open Wi-Fi cleared {connection.ssid!r}: reason={reason or 'unknown'}, cooldown={int(delay)}s")
      if reset_idle:
        self._auto_open_idle_since = time.monotonic()

  def _wifi_has_internet(self, interface: str) -> bool:
    if not interface:
      return False
    for url in AUTO_OPEN_PROBE_URLS:
      try:
        # An overall connectivity result could come from cellular or Tailscale. Keep TLS verification and reject redirects.
        result = subprocess.run(["curl", "--disable", "--silent", "--noproxy", "*", "--interface", f"if!{interface}",
                                 "--ipv4", "--connect-timeout", "5", "--max-time", "10", "--max-filesize", "4096",
                                 "--output", "/dev/null", "--write-out", "%{http_code}", url],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12)
      except (OSError, subprocess.TimeoutExpired):
        continue
      if result.returncode == 0:
        return result.stdout == b"204"
    return False

  def _handoff_to_saved_network(self, connection: AutoOpenConnection, epoch: int, saved: set[str], networks: list[Network]) -> bool:
    candidates = [n for n in self._visible_saved_networks(saved - {connection.ssid}, networks)
                  if n.ssid not in connection.initial_saved_ssids and n.ssid not in self._saved_handoff_cooldown]
    if not candidates:
      return False
    target = max(candidates, key=lambda n: n.strength)
    with self._lock:
      if (self._user_epoch != epoch or not self.auto_connect_open_wifi or
          self._auto_open_connection is not connection or self._state["ssid"] != connection.ssid):
        return False
      self._saved_handoff_cooldown[target.ssid] = time.monotonic() + AUTO_OPEN_SAVED_HANDOFF_COOLDOWN_SECONDS
      self._auto_open_connection = None
      self._write_persisted_auto_open_ssid(None)
      self._request("activate", target.ssid, ssid=target.ssid, connected=False, ip="", hotspot=False, wrong_password="")
      self._send("forget", connection.ssid)
      cloudlog.info(f"Auto-open Wi-Fi handing off from {connection.ssid!r} to saved network {target.ssid!r} (strength={target.strength})")
      self._auto_open_idle_since = time.monotonic()
      return True

  def _auto_connect_open_network(self):
    now = time.monotonic()
    with self._lock:
      self._auto_open_cooldown = {ssid: until for ssid, until in self._auto_open_cooldown.items() if until > now}
      self._saved_handoff_cooldown = {ssid: until for ssid, until in self._saved_handoff_cooldown.items() if until > now}
      if self._auto_open_connection is None and self._sock is not None:
        persisted = self._read_persisted_auto_open_ssid()
        if persisted:
          if self._state["ssid"] == persisted and not self._state["hotspot"] and self.auto_connect_open_wifi:
            self._auto_open_connection = AutoOpenConnection(persisted, now + AUTO_OPEN_CONNECT_SECONDS)
            cloudlog.info(f"Auto-open Wi-Fi resumed tracking {persisted!r}")
          else:
            if persisted in self._state["saved"]:
              self._send("forget", persisted)
            self._write_persisted_auto_open_ssid(None)
            cloudlog.info(f"Auto-open Wi-Fi cleaned up stale persisted network {persisted!r}")
            return
      if not self.auto_connect_open_wifi:
        self._clear_auto_open_connection(deactivate=True, cooldown=False, reset_idle=True, reason="disabled")
        self._auto_open_seen_since.clear()
        return
      epoch = self._user_epoch
      state = dict(self._state)
      saved = set(state["saved"])
      networks = list(self._networks)
      connection = self._auto_open_connection

    visible_saved = self._visible_saved_networks(saved - ({connection.ssid} if connection is not None else set()), networks)
    ssid = state["ssid"]
    connected = state["connected"]
    hotspot = state["hotspot"]

    if connection is not None:
      if (ssid is not None and ssid != connection.ssid) or hotspot:
        self._clear_auto_open_connection(deactivate=False, forget_if_saved=True, cooldown=False, reset_idle=True, reason="replaced")
      elif ssid != connection.ssid:
        was_clean_drop = connection.verified
        self._clear_auto_open_connection(
          deactivate=False,
          forget_if_saved=True,
          cooldown=True,
          cooldown_seconds=AUTO_OPEN_DROPPED_RETRY_SECONDS if was_clean_drop else None,
          reset_idle=bool(visible_saved),
          reason="dropped" if was_clean_drop else "failed",
        )
      elif connected:
        if self._handoff_to_saved_network(connection, epoch, saved, networks):
          return
        if now >= connection.next_check:
          has_internet = self._wifi_has_internet(WIFI_IFACE)
          with self._lock:
            if self._auto_open_connection is not connection:
              return
            if has_internet:
              if not connection.verified:
                cloudlog.info(f"Auto-open Wi-Fi verified internet on {connection.ssid!r}")
              connection.verified = True
              connection.failed_checks = 0
              self._auto_open_failures.pop(connection.ssid, None)
              connection.next_check = time.monotonic() + AUTO_OPEN_RECHECK_SECONDS
            else:
              user_acted = self._user_epoch != epoch
              if not user_acted and connection.verified and connection.failed_checks + 1 < AUTO_OPEN_MAX_FAILED_RECHECKS:
                connection.failed_checks += 1
                connection.next_check = time.monotonic() + SCAN_PERIOD_SECONDS
                cloudlog.info(f"Auto-open Wi-Fi transient probe miss ({connection.failed_checks}/{AUTO_OPEN_MAX_FAILED_RECHECKS}) on {connection.ssid!r}")
              else:
                should_cooldown = not (user_acted and connection.verified)
                self._clear_auto_open_connection(
                  deactivate=True,
                  cooldown=should_cooldown,
                  reset_idle=(user_acted or bool(visible_saved)),
                  reason="recheck_failed" if connection.verified else "no_internet",
                )
      elif now >= connection.deadline:
        self._clear_auto_open_connection(deactivate=True, cooldown=True, reset_idle=bool(visible_saved), reason="connect_timeout")
      return

    if ssid is not None or connected or hotspot:
      with self._lock:
        self._auto_open_idle_since = now
        self._auto_open_seen_since.clear()
      return
    with self._lock:
      if self._last_networks_update is not None and now - self._last_networks_update > AUTO_OPEN_SCAN_STALE_SECONDS:
        self._auto_open_seen_since.clear()
        return

      strong_open = [n for n in networks if n.security_type == SecurityType.OPEN and not n.is_tethering and n.strength >= AUTO_OPEN_MIN_STRENGTH]
      self._auto_open_seen_since = {n.ssid: self._auto_open_seen_since.get(n.ssid, now) for n in strong_open}

      # Give networkd / wpa_supplicant first opportunity to reconnect saved networks.
      if now - self._auto_open_idle_since < AUTO_OPEN_CONNECT_SECONDS:
        return
      min_dwell = AUTO_OPEN_ONROAD_DWELL_SECONDS if (self._params is not None and self._params.get("IsOffroad") is False) else 0.0
      candidates = [n for n in strong_open if n.ssid not in saved and n.ssid != self._tethering_ssid and
                    n.ssid not in self._auto_open_cooldown and now - self._auto_open_seen_since[n.ssid] >= min_dwell]
      if not candidates:
        return
      network = max(candidates, key=lambda n: n.strength)
      initial_saved = frozenset(n.ssid for n in visible_saved)
      if (self._user_epoch != epoch or not self.auto_connect_open_wifi or
          self._state["ssid"] is not None or self._state["connected"] or self._state["hotspot"]):
        return
      self._write_persisted_auto_open_ssid(network.ssid)
      self._request("connect", network.ssid, "", False, ssid=network.ssid, connected=False, ip="",
                    hotspot=False, wrong_password="")
      self._auto_open_connection = AutoOpenConnection(network.ssid, time.monotonic() + AUTO_OPEN_CONNECT_SECONDS,
                                                      initial_saved_ssids=initial_saved)
      self._next_bg_scan = max(self._next_bg_scan, time.monotonic() + AUTO_OPEN_SAVED_SCAN_SECONDS)
      cloudlog.info(f"Auto-open Wi-Fi connecting to {network.ssid!r} (strength={network.strength})")

  # *** networkd's state ***

  def _connect(self):
    if not SOCKET.exists():  # like on a PC
      return
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_NONBLOCK)
    try:
      sock.connect(str(SOCKET))
    except OSError:  # it isn't up yet
      sock.close()
      return
    self._sock, self._sent = sock, 0
    self._send("active", self._active)
    self._networkd_active = self._active

  def _disconnect(self):
    if self._sock is not None:
      self._sock.close()
      self._sock = None
    self._networkd_active = False

  def _poll_socket(self):
    with self._lock:
      if self._sock is None:
        self._connect()
      latest = None
      try:
        while self._sock is not None:
          if not (data := self._sock.recv(1 << 20)):
            raise ConnectionResetError
          state = {**NO_STATE, **json.loads(data)}
          if state["seen"] == self._sent:  # or it's from before our last request
            latest = state
      except BlockingIOError:
        pass
      except OSError:
        self._disconnect()
      if latest is not None:
        self._update(latest)
      elif self._sock is None and (self.wifi_state != WifiState() or self._forgetting):
        self._update({**self._state, "ssid": None, "connected": False, "ip": "", "hotspot": False})

  def process_callbacks(self):
    # Call from UI thread to follow networkd and run any pending callbacks
    self._poll_socket()
    with self._lock:
      to_run, self._callback_queue = self._callback_queue, []
    for cb in to_run:
      cb()

  def _enqueue_callbacks(self, cbs: list[Callable], *args, coalesce_key: str | None = None):
    if not cbs:
      return
    if coalesce_key is not None:
      self._callback_queue = [entry for entry in self._callback_queue if getattr(entry, "_coalesce_key", None) != coalesce_key]
    for cb in cbs:
      def runner(_cb=cb, _args=args):
        _cb(*_args)
      if coalesce_key is not None:
        runner._coalesce_key = coalesce_key  # type: ignore[attr-defined]
      self._callback_queue.append(runner)

  def _update(self, state: dict[str, Any]):
    prev, prev_wrong = self.wifi_state, self._state["wrong_password"]
    prev_networks = self._state["networks"]
    self._state = state
    if state["networks"] != prev_networks or getattr(self, "_networkd_active", False):
      self._last_networks_update = time.monotonic()
    self._networks = parse_scan_results(state["networks"], state["ssid"] if state["hotspot"] else None)
    if self._active:
      self._enqueue_callbacks(self._networks_updated, self.networks, coalesce_key="networks_updated")
    if state["wrong_password"] and prev_wrong == "":  # not from before we were started
      self._enqueue_callbacks(self._need_auth, state["wrong_password"])
    # also if it's what the user wanted, or if it's trying another one by now
    if self.wifi_state.status == ConnectStatus.DISCONNECTED or (self.wifi_state.status == ConnectStatus.CONNECTING and self.wifi_state.ssid != prev.ssid):
      self._enqueue_callbacks(self._disconnected)
    elif self.wifi_state != prev and self.wifi_state.status == ConnectStatus.CONNECTED:
      self._enqueue_callbacks(self._activated)
    forgetting, self._forgetting = self._forgetting, []
    for ssid in forgetting:
      self._enqueue_callbacks(self._forgotten, ssid)
