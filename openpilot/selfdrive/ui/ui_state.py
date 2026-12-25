import datetime
import numpy as np
import time
import threading
from collections.abc import Callable
from enum import Enum
from openpilot.cereal import messaging, log
from opendbc.car.structs import car
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.params import Params
from openpilot.common.realtime import drop_realtime
from openpilot.common.swaglog import cloudlog
from openpilot.common.time_helpers import system_time_valid
from openpilot.selfdrive.ui.lib.prime_state import PrimeState
from openpilot.selfdrive.ui.display_wake import DISPLAY_TIMEOUT, OFFROAD_DISPLAY_TIMEOUT, DisplayWakePolicy
from openpilot.selfdrive.ui.lib.notifications import Notifications
from openpilot.selfdrive.ui.onroad.lead_bar import get_planned_stop_distance, hysteresis
from openpilot.system.ui.lib.application import gui_app
from openpilot.common.hardware import HARDWARE, PC
from openpilot.common.hardware.usb import cable_connected, get_usb_state, is_chestnut_usb_id, usb_host_connected
from openpilot.selfdrive.modeld.helpers import chestnut_compiled
from openpilot.selfdrive.selfdrived.alertmanager import OFFROAD_ALERTS

BACKLIGHT_OFFROAD = 65 if HARDWARE.get_device_type() == "mici" else 50
BACKLIGHT_MIN = 30  # the lowest backlight the display shows properly
# auto brightness goes below the backlight's floor by dimming the UI (down to 40% black on mici, 60% black on C3X)
BRIGHTNESS_MIN = BACKLIGHT_MIN * 0.6 if HARDWARE.get_device_type() == "mici" else BACKLIGHT_MIN * 0.4
BACKLIGHT_OFFROAD_NIGHT = BACKLIGHT_MIN * 0.55
NIGHT_LIGHT_ON = 12.0
NIGHT_LIGHT_OFF = 22.0
PARAM_UPDATE_TIME = 1 / 5.0
OFFROAD_ALERT_POLL_INTERVAL = 1.0
DISPLAY_FADE_DURATION = 2.0


class UIStatus(Enum):
  DISENGAGED = "disengaged"
  ENGAGED = "engaged"
  OVERRIDE = "override"


class ChestnutState(Enum):
  DISCONNECTED = "disconnected"
  UNCOMPILED = "uncompiled"
  READY = "ready"
  LOADING = "loading"
  ACTIVE = "active"
  FAILED = "failed"


class UIState:
  _instance: 'UIState | None' = None

  def __new__(cls):
    if cls._instance is None:
      cls._instance = super().__new__(cls)
      cls._instance._initialize()
    return cls._instance

  def _initialize(self):
    self.params = Params()
    self.sm = messaging.SubMaster(
      [
        "modelV2",
        "controlsState",
        "onroadEvents",
        "extrinsicsCalibration",
        "radarState",
        "deviceState",
        "pandaStates",
        "peripheralState",
        "carParams",
        "driverMonitoringState",
        "carState",
        "driverStateV2",
        "narrowRoadCameraState",
        "wideRoadCameraState",
        "managerState",
        "selfdriveState",
        "longitudinalPlan",
        "gpsLocationExternal",
        "gpsLocation",
        "navInstruction",
        "carOutput",
        "carControl",
        "vehicleParameters",
        "testJoystick",
        "rawAudioData",
      ]
    )

    self.prime_state = PrimeState()
    self.notifications = Notifications()

    # UI Status tracking
    self.status: UIStatus = UIStatus.DISENGAGED
    self._started_frame: int = 0
    self.started_time: float = 0.0
    self._engaged_prev: bool = False
    self._started_prev: bool = False

    # Core state variables
    self.is_metric: bool = self.params.get_bool("IsMetric")
    self.initial_cruise_speed: int = self.params.get("InitialCruiseSpeedKph", return_default=True)
    self.is_release = self.params.get_bool("IsReleaseBranch")
    self.always_on_dm: bool = self.params.get_bool("AlwaysOnDM")
    self.navigation_enabled: bool = self.params.get_bool("NavigationEnabled")
    self.nav_destination_set: bool = self.params.get("NavDestination") is not None
    self.chestnut_present: bool = False
    self.chestnut_compiled: bool = chestnut_compiled()
    self.chestnut_active: bool | None = None
    self.chestnut_loading: bool = False
    self.chestnut_alert: bool = False
    self.usb_connected: bool = False
    self.usb_connected_ts: float | None = None
    self.usb_disconnected_ts: float | None = None
    self.usb_unknown: bool = False
    self.chestnut_state = ChestnutState.DISCONNECTED
    self.started: bool = False
    self.ignition: bool = False
    self.recording_audio: bool = False
    self.panda_type: log.PandaState.PandaType = log.PandaState.PandaType.unknown
    self.personality: log.LongitudinalPersonality = log.LongitudinalPersonality.standard
    self.has_longitudinal_control: bool = False
    self.alpha_long_enabled: bool = self.params.get_bool("AlphaLongitudinalEnabled")
    self.personality_param: int = log.LongitudinalPersonality.standard
    self.is_body: bool | None = False
    self.CP: car.CarParams | None = None
    self.light_sensor: float = -1.0

    self._params_thread: threading.Thread | None = None

    # Callbacks
    self._offroad_transition_callbacks: list[Callable[[], None]] = []
    self._engaged_transition_callbacks: list[Callable[[], None]] = []
    self._on_body_changed_callbacks: list[Callable[[], None]] = []

  def add_offroad_transition_callback(self, callback: Callable[[], None]):
    self._offroad_transition_callbacks.append(callback)

  def add_engaged_transition_callback(self, callback: Callable[[], None]):
    self._engaged_transition_callbacks.append(callback)

  def add_on_body_changed_callbacks(self, callback: Callable[[], None]):
    self._on_body_changed_callbacks.append(callback)

  @property
  def engaged(self) -> bool:
    return self.started and self.sm["selfdriveState"].enabled

  @property
  def parked(self) -> bool:
    sm = self.sm
    return (self.started and sm.alive['carState'] and sm.valid['carState'] and
            self.received_since_started('carState') and sm['carState'].canValid and
            sm['carState'].gearShifter == car.CarState.GearShifter.park and sm['carState'].standstill)

  def is_onroad(self) -> bool:
    return self.started

  def is_offroad(self) -> bool:
    return not self.started

  def received_since_started(self, service: str) -> bool:
    return self.sm.recv_frame[service] > self._started_frame

  def update(self) -> None:
    self.prime_state.start()  # start thread after manager forks ui
    self.notifications.start()
    if self._params_thread is None:
      self._params_thread = threading.Thread(target=self._params_refresh_worker, daemon=True)
      self._params_thread.start()

    self.sm.update(0)
    self._update_state()
    self._update_status()
    self._update_chestnut_state()
    device.update()

  def _params_refresh_worker(self):
    drop_realtime()
    while True:
      self.update_params()
      time.sleep(PARAM_UPDATE_TIME)

  def _update_state(self) -> None:
    # Handle panda states updates
    if self.sm.updated["pandaStates"]:
      panda_states = self.sm["pandaStates"]

      if len(panda_states) > 0:
        # Get panda type from first panda
        self.panda_type = panda_states[0].pandaType
        # Check ignition status across all pandas
        if self.panda_type != log.PandaState.PandaType.unknown:
          self.ignition = any(state.ignitionLine or state.ignitionCan for state in panda_states)
    elif not self.sm.alive["pandaStates"]:
      self.panda_type = log.PandaState.PandaType.unknown

    # Handle wide road camera state updates
    if self.sm.updated["wideRoadCameraState"]:
      cam_state = self.sm["wideRoadCameraState"]
      self.light_sensor = max(100.0 - cam_state.exposureValPercent, 0.0)
    elif not self.sm.alive["wideRoadCameraState"] or not self.sm.valid["wideRoadCameraState"]:
      self.light_sensor = -1

    # Update started state
    self.started = self.sm["deviceState"].started and self.ignition

    # Update body state
    if self.CP is not None and self.is_body != self.CP.notCar:
      self.is_body = self.CP.notCar
      for callback in self._on_body_changed_callbacks:
        callback()

  def _update_status(self) -> None:
    if self.started and self.sm.updated["selfdriveState"]:
      ss = self.sm["selfdriveState"]
      state = ss.state

      if state in (log.SelfdriveState.OpenpilotState.preEnabled, log.SelfdriveState.OpenpilotState.overriding):
        self.status = UIStatus.OVERRIDE
      else:
        self.status = UIStatus.ENGAGED if ss.enabled else UIStatus.DISENGAGED

    # Check for engagement state changes
    if self.engaged != self._engaged_prev:
      for callback in self._engaged_transition_callbacks:
        callback()
      self._engaged_prev = self.engaged

    # Handle onroad/offroad transition
    if self.started != self._started_prev or self.sm.frame == 1:
      self.status = UIStatus.DISENGAGED
      if self.started:
        self._started_frame = self.sm.frame
        self.started_time = time.monotonic()
        self.chestnut_present = self.sm["deviceState"].chestnutPresent or (self.chestnut_compiled and self.usb_connected and not usb_host_connected())

      for callback in self._offroad_transition_callbacks:
        callback()

      self._started_prev = self.started

  def _update_chestnut_state(self) -> None:
    detected = self.sm["deviceState"].chestnutPresent
    if not self.started:
      self.chestnut_present = detected
      self.chestnut_state = (ChestnutState.FAILED if self.chestnut_alert else
                             ChestnutState.READY if detected and self.chestnut_compiled else
                             ChestnutState.UNCOMPILED if detected else ChestnutState.DISCONNECTED)
      return

    model_seen = self.received_since_started("modelV2")
    if not self.chestnut_present:
      self.chestnut_state = ChestnutState.DISCONNECTED
    elif not self.chestnut_compiled:
      self.chestnut_state = ChestnutState.UNCOMPILED
    elif self.chestnut_loading or not model_seen:
      self.chestnut_state = ChestnutState.LOADING
    elif self.chestnut_state == ChestnutState.FAILED or not detected or (model_seen and (not self.sm.alive["modelV2"] or not self.sm["modelV2"].big)):
      self.chestnut_state = ChestnutState.FAILED
    elif self.chestnut_active is False:
      self.chestnut_state = ChestnutState.FAILED
    else:
      self.chestnut_state = ChestnutState.ACTIVE

  def update_params(self) -> None:
    # For slower operations
    # Update longitudinal control state
    self.alpha_long_enabled = self.params.get_bool("AlphaLongitudinalEnabled")
    CP_bytes = self.params.get("CarParamsPersistent")
    if CP_bytes is not None:
      self.CP = messaging.log_from_bytes(CP_bytes, car.CarParams)
      if self.CP.alphaLongitudinalAvailable:
        self.has_longitudinal_control = self.alpha_long_enabled
      else:
        self.has_longitudinal_control = self.CP.openpilotLongitudinalControl

    self.recording_audio = self.params.get_bool("RecordAudio") and self.started
    self.is_metric = self.params.get_bool("IsMetric")
    self.initial_cruise_speed = self.params.get("InitialCruiseSpeedKph", return_default=True)
    self.always_on_dm = self.params.get_bool("AlwaysOnDM")
    self.personality_param = self.params.get("LongitudinalPersonality", return_default=True)
    self.navigation_enabled = self.params.get_bool("NavigationEnabled")
    self.nav_destination_set = self.params.get("NavDestination") is not None
    self.chestnut_active = self.params.get("ChestnutActive")
    self.chestnut_loading = self.params.get_bool("ChestnutLoading")
    self.chestnut_alert = any(self.params.get(k) is not None for k, a in OFFROAD_ALERTS.items() if k.startswith("Offroad_Chestnut") and a["severity"] >= 0)
    now = time.monotonic()
    if cable_connected():
      self.usb_disconnected_ts = None
      if not self.usb_connected:
        self.usb_connected = True
        self.usb_connected_ts = now
        self.usb_unknown = False
      elif self.usb_connected_ts is not None and now - self.usb_connected_ts > 10.:
        self.usb_unknown = not any(is_chestnut_usb_id(d["vendorId"], d["productId"], True) for d in get_usb_state())
        self.usb_connected_ts = None
    elif self.usb_connected:
      if self.usb_disconnected_ts is None:
        self.usb_disconnected_ts = now
      elif now - self.usb_disconnected_ts > PARAM_UPDATE_TIME:
        self.usb_connected = False
        self.usb_connected_ts = None
        self.usb_unknown = False


class Device:
  def __init__(self):
    self._wake_policy = DisplayWakePolicy()
    self._interaction_time: float | None = None
    self._prev_timed_out = False
    self._offroad_alerts: set[str] | None = None
    self._offroad_alert_poll_time = 0.0
    self._override_interactive_timeout: int | None = None
    self._interactive_timeout_callbacks: list[Callable] = []
    self._awake: bool = True
    self._parked = False

    self._offroad_brightness: int = BACKLIGHT_OFFROAD
    self._offroad_brightness_override: int | None = None
    self._last_ambient_brightness: float | None = None
    self._dark: bool = False
    self._stop_wake_filter = FirstOrderFilter(0.0, 0.3, 1 / gui_app.target_fps)
    self._stop_wake_active: bool = False
    self._last_brightness: int = 0
    self._brightness_filter = FirstOrderFilter(BACKLIGHT_OFFROAD, 10.00, 1 / gui_app.target_fps)
    self._brightness_thread: threading.Thread | None = None
    self._brightness_event = threading.Event()
    self._brightness_target: int = 0

  @property
  def awake(self) -> bool:
    return self._awake

  def set_override_interactive_timeout(self, timeout: int | None) -> None:
    # Override the interactive timeout duration temporarily
    self._override_interactive_timeout = timeout
    self._reset_interactive_timeout()

  @property
  def offroad_alerts(self) -> frozenset[str]:
    return frozenset(self._offroad_alerts or ())

  @property
  def interactive_timeout(self) -> int:
    if self._override_interactive_timeout is not None:
      return self._override_interactive_timeout

    ignition_timeout = 10 if gui_app.big_ui() else 5
    return ignition_timeout if ui_state.ignition else 30

  def _reset_interactive_timeout(self) -> None:
    self._interaction_time = time.monotonic() + self.interactive_timeout

  def add_interactive_timeout_callback(self, callback: Callable):
    self._interactive_timeout_callbacks.append(callback)

  def update(self):
    self._start_brightness_thread()  # start thread after manager forks ui

    self._update_wakefulness()
    self._update_brightness()

  def _start_brightness_thread(self):
    if self._brightness_thread is None or not self._brightness_thread.is_alive():
      self._brightness_thread = threading.Thread(target=self._brightness_worker, daemon=True)
      self._brightness_thread.start()

  def _brightness_worker(self):
    drop_realtime()
    while True:
      self._brightness_event.wait()
      self._brightness_event.clear()
      HARDWARE.set_screen_brightness(self._brightness_target)

  def set_offroad_brightness(self, brightness: int | None):
    if brightness is None:
      self._offroad_brightness_override = None
      self._offroad_brightness = BACKLIGHT_OFFROAD
    else:
      clamped = min(max(brightness, 0), 100)
      self._offroad_brightness_override = clamped
      self._offroad_brightness = clamped

  def _get_offroad_brightness(self) -> float:
    if self._offroad_brightness_override is not None:
      return float(self._offroad_brightness_override)
    if self._last_ambient_brightness is not None:
      return min(float(BACKLIGHT_OFFROAD), max(float(BRIGHTNESS_MIN), self._last_ambient_brightness))
    if system_time_valid():
      hour = datetime.datetime.now().hour
      if hour >= 20 or hour < 6:
        return float(BACKLIGHT_OFFROAD_NIGHT)
    return float(BACKLIGHT_OFFROAD)

  def _update_brightness(self):
    clipped_brightness = self._get_offroad_brightness()

    if ui_state.started and ui_state.light_sensor >= 0:
      clipped_brightness = ui_state.light_sensor

      # CIE 1931 - https://www.photonstophotos.net/GeneralTopics/Exposure/Psychometric_Lightness_and_Gamma.htm
      if clipped_brightness <= 8:
        clipped_brightness = clipped_brightness / 903.3
      else:
        clipped_brightness = ((clipped_brightness + 16.0) / 116.0) ** 3.0

      clipped_brightness = float(np.interp(clipped_brightness, [0, 1], [BRIGHTNESS_MIN, 100]))
      self._last_ambient_brightness = clipped_brightness

    brightness = self._brightness_filter.update(clipped_brightness)
    if not PC:
      brightness *= float(np.clip((self._wake_policy.deadline + DISPLAY_FADE_DURATION - time.monotonic()) / DISPLAY_FADE_DURATION, 0, 1))
    gui_app.set_dim(1 - brightness / BACKLIGHT_MIN)
    brightness = round(max(brightness, BACKLIGHT_MIN))
    if not self._awake:
      brightness = 0

    if brightness != self._last_brightness:
      self._brightness_target = brightness
      self._brightness_event.set()
      self._last_brightness = brightness

  def _is_stopping_approach(self, enabled: bool | None) -> bool:
    if not ui_state.started or enabled is not True or not getattr(ui_state, 'has_longitudinal_control', False):
      self._stop_wake_filter.x = 0.0
      self._stop_wake_active = False
      return False

    sm = ui_state.sm
    v_ego = float(getattr(sm['carState'], 'vEgo', 0.0)) if sm.alive.get('carState', False) else 0.0
    if v_ego <= 0.5:
      self._stop_wake_filter.x = 0.0
      self._stop_wake_active = False
      return False

    lp = None
    if sm.alive.get('longitudinalPlan', False) and sm.recv_frame.get('longitudinalPlan', 0) > ui_state._started_frame:
      lp = sm['longitudinalPlan']

    raw_stopping = False
    if sm.alive.get('modelV2', False) and sm.recv_frame.get('modelV2', 0) > ui_state._started_frame:
      stop_d = get_planned_stop_distance(sm['modelV2'])
      if stop_d is not None and 4.0 < stop_d < 65.0:
        if lp is None or lp.aTarget < -0.25 or lp.shouldStop or lp.longitudinalPlanSource == log.LongitudinalPlan.LongitudinalPlanSource.e2e:
          raw_stopping = True

    if not raw_stopping and sm.valid.get('radarState', False) and sm['radarState'].leadOne.present:
      lead = sm['radarState'].leadOne
      d_rel = getattr(lead, 'dRel', 999.0)
      v_rel = getattr(lead, 'vRel', 0.0)
      if 0 < d_rel < 65.0 and (v_ego + v_rel) < 2.5 and lp is not None and lp.aTarget < -0.4:
        raw_stopping = True

    self._stop_wake_active = hysteresis(self._stop_wake_filter.update(1.0 if raw_stopping else 0.0),
                                        self._stop_wake_active, 0.55, 0.2)
    return self._stop_wake_active

  def _update_wakefulness(self):
    from openpilot.selfdrive.ui.onroad.alert_renderer import get_alert

    now = time.monotonic()
    touch = any(ev.left_down for ev in gui_app.mouse_events)
    # Menu inactivity is independent of the longer display timeout.
    if self._interaction_time is None or ui_state.ignition != self._wake_policy.ignition or touch:
      self._reset_interactive_timeout()
    timed_out = now > self._interaction_time
    if timed_out and not self._prev_timed_out:
      for callback in self._interactive_timeout_callbacks:
        callback()
    self._prev_timed_out = timed_out

    display_timeout = OFFROAD_DISPLAY_TIMEOUT if (not ui_state.started or ui_state.parked) else DISPLAY_TIMEOUT
    parked = ui_state.parked
    if parked != self._parked:
      self._parked = parked
      self._wake_policy.reset(now, display_timeout)
    alert = None
    enabled = None
    if ui_state.started:
      sm = ui_state.sm
      if ui_state.received_since_started('selfdriveState') and sm.alive['selfdriveState']:
        ss = sm['selfdriveState']
        enabled = ss.enabled
      visible_alert = get_alert(sm)
      if visible_alert is not None:
        alert = (visible_alert.size, visible_alert.status, visible_alert.text1, visible_alert.text2)
    else:
      if now - self._offroad_alert_poll_time >= OFFROAD_ALERT_POLL_INTERVAL:
        self._offroad_alerts = {key for key in OFFROAD_ALERTS if ui_state.params.get(key)}
        if ui_state.params.get_bool('UpdateAvailable'):
          self._offroad_alerts.add('UpdateAvailable')
        self._offroad_alert_poll_time = now

    if ui_state.started and ui_state.light_sensor >= 0:
      if ui_state.light_sensor <= NIGHT_LIGHT_ON:
        self._dark = True
      elif ui_state.light_sensor >= NIGHT_LIGHT_OFF:
        self._dark = False
    else:
      self._dark = False

    stopping = self._is_stopping_approach(enabled)
    awake, _ = self._wake_policy.update(
      now, display_timeout, ignition=ui_state.ignition, started=ui_state.started,
      enabled=enabled, alert=alert,
      touch=touch, offroad_alerts=self._offroad_alerts if not ui_state.started else None,
      pc=PC, dark=self._dark and ui_state.started and ui_state.light_sensor >= 0, stopping=stopping)
    # Keep rendering and panel power on until the backlight fade finishes.
    self._set_awake(awake or now < self._wake_policy.deadline + DISPLAY_FADE_DURATION)

  def _set_awake(self, on: bool):
    if on != self._awake:
      self._awake = on
      cloudlog.debug(f"setting display power {int(on)}")
      HARDWARE.set_display_power(on)
      gui_app.set_should_render(on)


# Global instance
ui_state = UIState()
device = Device()
