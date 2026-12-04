import math
from collections.abc import Callable
from pathlib import Path

import raylib_nb as rl

from openpilot.cereal import log, messaging
from openpilot.common.basedir import BASEDIR
from openpilot.common.swaglog import cloudlog
from openpilot.common.time_helpers import system_time_valid
from openpilot.selfdrive.ui.layouts.settings.settings import PanelType
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.ui.widgets.pairing_dialog import PairingDialog
from openpilot.system.ui.lib.application import FontWeight, TextAlignment, gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.wifi_manager import normalize_ssid
from openpilot.system.ui.widgets import DialogResult, Widget
from openpilot.system.ui.widgets.button import Button, ButtonStyle
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog, alert_dialog
from openpilot.system.ui.widgets.label import gui_label

ThermalStatus = log.DeviceState.ThermalStatus

CARD_BG_COLOR = rl.Color(41, 41, 41, 255)
CARD_BORDER_COLOR = rl.Color(255, 255, 255, 30)
ROW_DIVIDER_COLOR = rl.Color(255, 255, 255, 26)
LABEL_MUTED_COLOR = rl.Color(175, 185, 195, 255)
SUBLINE_LIGHT_COLOR = rl.Color(215, 222, 230, 255)
GOOD_COLOR = rl.Color(128, 216, 166, 255)
WARNING_COLOR = rl.Color(218, 202, 37, 255)
DANGER_COLOR = rl.Color(226, 44, 44, 255)


def read_git_short_sha(repo_path: Path) -> str:
  """Read the 7-character HEAD commit SHA from a git repository or submodule without spawning git."""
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
        if not line or line.startswith(("#", "^")):
          continue
        parts = line.split(" ", 1)
        if len(parts) == 2 and parts[1].strip() == ref:
          return parts[0][:7]
  except OSError:
    return ""
  return ""


def format_car_fingerprint(fingerprint: str | None) -> str:
  if not fingerprint:
    return tr("Device Status")
  tokens = []
  for part in fingerprint.split("_"):
    if not part:
      continue
    if any(ch.isdigit() for ch in part) or len(part) <= 3:
      tokens.append(part.upper())
    else:
      tokens.append(part.capitalize())
  return " ".join(tokens) if tokens else tr("Device Status")


def get_car_voltage() -> tuple[str, rl.Color] | None:
  sm = ui_state.sm
  if not sm.seen.get("peripheralState", False) or not sm.valid.get("peripheralState", False):
    return None
  ps = sm["peripheralState"]
  if ps.pandaType == log.PandaState.PandaType.unknown or ps.voltage <= 0:
    return None
  volts = ps.voltage / 1000.0
  if volts < 11.8:
    color = DANGER_COLOR
  elif volts < 12.1:
    color = WARNING_COLOR
  else:
    color = GOOD_COLOR
  return f"{volts:.1f}V", color


def format_calibration_summary(params) -> tuple[str, str]:
  mount_text = tr("Uncalibrated")
  calib_bytes = params.get("CalibrationParams")
  if calib_bytes:
    try:
      calib = messaging.log_from_bytes(calib_bytes, log.Event).extrinsicsCalibration
      if calib.calStatus != log.ExtrinsicsCalibration.Status.uncalibrated and len(calib.rpyCalib) >= 3:
        pitch = math.degrees(calib.rpyCalib[1])
        yaw = math.degrees(calib.rpyCalib[2])
        pitch_dir = tr("down") if pitch > 0 else tr("up")
        yaw_dir = tr("left") if yaw > 0 else tr("right")
        mount_text = f"{abs(pitch):.1f}° {pitch_dir} · {abs(yaw):.1f}° {yaw_dir}"
    except Exception:
      cloudlog.exception("invalid CalibrationParams")

  lag_perc = 0
  lag_bytes = params.get("LiveDelay")
  if lag_bytes:
    try:
      lag_perc = messaging.log_from_bytes(lag_bytes, log.Event).lateralDelay.calPerc
    except Exception:
      cloudlog.exception("invalid LiveDelay")

  torque_perc: int | None = None
  torque_bytes = params.get("LiveTorqueParameters")
  if torque_bytes:
    try:
      torque = messaging.log_from_bytes(torque_bytes, log.Event).lateralTorqueParameters
      if torque.useParams:
        torque_perc = torque.calPerc
    except Exception:
      cloudlog.exception("invalid LiveTorqueParameters")

  if torque_perc is None:
    learner_text = tr("Lag complete") if lag_perc >= 100 else tr("Lag {}%").format(lag_perc)
  elif lag_perc >= 100 and torque_perc >= 100:
    learner_text = tr("Lag & torque complete")
  else:
    learner_text = tr("Lag {}% · Torque {}%").format(lag_perc, torque_perc)

  return mount_text, learner_text


class DeviceStatusCard(Widget):
  """Compact off-road status card replacing the comma prime promo."""

  def __init__(self, repo_root: Path | None = None):
    super().__init__()
    self._repo_root = repo_root or Path(BASEDIR)
    self._wifi_manager = None
    self._mount_text = tr("Uncalibrated")
    self._learner_text = ""
    self._root_build_text = "—"
    self._opendbc_build_text = ""

  def set_wifi_manager(self, wifi_manager) -> None:
    self._wifi_manager = wifi_manager

  def refresh(self) -> None:
    self._mount_text, self._learner_text = format_calibration_summary(ui_state.params)

    branch = ui_state.params.get("GitBranch") or ""
    root_sha = read_git_short_sha(self._repo_root)
    opendbc_sha = read_git_short_sha(self._repo_root / "opendbc_repo")

    if branch and root_sha:
      self._root_build_text = f"{branch} · {root_sha}"
    elif branch or root_sha:
      self._root_build_text = branch or root_sha
    else:
      self._root_build_text = "—"

    self._opendbc_build_text = f"opendbc {opendbc_sha}" if opendbc_sha else ""

  def _get_rows(self) -> list[tuple[str, str, rl.Color, str, rl.Color]]:
    wifi_text = tr("Not connected")
    wifi_color = LABEL_MUTED_COLOR
    ip_text = ""

    if self._wifi_manager is not None:
      if self._wifi_manager.is_tethering_active():
        wifi_text = tr("Tethering")
        wifi_color = GOOD_COLOR
        ip_text = self._wifi_manager.ipv4_address or ""
      elif self._wifi_manager.connected_ssid:
        wifi_text = normalize_ssid(self._wifi_manager.connected_ssid)
        wifi_color = GOOD_COLOR
        ip_text = self._wifi_manager.ipv4_address or ""
      elif self._wifi_manager.connecting_to_ssid:
        wifi_text = tr("Connecting...")
        wifi_color = WARNING_COLOR
        ip_text = normalize_ssid(self._wifi_manager.connecting_to_ssid)

    storage_text = "—"
    storage_color = rl.WHITE
    temp_text = ""
    temp_color = LABEL_MUTED_COLOR
    if ui_state.sm.seen["deviceState"]:
      ds = ui_state.sm["deviceState"]
      free_pct = max(0.0, min(100.0, float(ds.freeSpacePercent)))
      storage_text = tr("{}% free").format(round(free_pct))
      if free_pct < 10.0:
        storage_color = DANGER_COLOR
      elif free_pct < 20.0:
        storage_color = WARNING_COLOR

      temp_text = f"{round(ds.maxTempC)}°C"
      if ds.thermalStatus != ThermalStatus.ok:
        temp_color = DANGER_COLOR

    return [
      (tr("Wi-Fi"), wifi_text, wifi_color, ip_text, SUBLINE_LIGHT_COLOR),
      (tr("Storage"), storage_text, storage_color, temp_text, temp_color),
      (tr("Calibration"), self._mount_text, rl.WHITE, self._learner_text, LABEL_MUTED_COLOR),
      (tr("Build"), self._root_build_text, rl.WHITE, self._opendbc_build_text, LABEL_MUTED_COLOR),
    ]

  def _render(self, rect: rl.Rectangle):
    rl.draw_rectangle_rounded(rect, 0.04, 16, CARD_BG_COLOR)
    rl.draw_rectangle_rounded_lines_ex(rect, 0.04, 16, 2, CARD_BORDER_COLOR)

    pad_x = 40
    pad_y = 30
    content_w = rect.width - pad_x * 2
    title = format_car_fingerprint(ui_state.CP.carFingerprint if ui_state.CP is not None else None)
    voltage_info = get_car_voltage()
    title_w = content_w
    if voltage_info is not None:
      voltage_text, voltage_color = voltage_info
      pill_w = 190
      pill_h = 62
      pill_rect = rl.Rectangle(rect.x + rect.width - pad_x - pill_w, rect.y + pad_y, pill_w, pill_h)
      rl.draw_rectangle_rounded(pill_rect, 0.35, 10, rl.Color(28, 32, 38, 255))
      rl.draw_rectangle_rounded_lines_ex(pill_rect, 0.35, 10, 2, voltage_color)
      gui_label(pill_rect, voltage_text, 46, voltage_color, font_weight=FontWeight.BOLD, alignment=TextAlignment.CENTER)
      title_w = max(0.0, content_w - pill_w - 20)
    gui_label(rl.Rectangle(rect.x + pad_x, rect.y + pad_y, title_w, 64), title, 56,
              rl.WHITE, font_weight=FontWeight.BOLD, elide_right=True)

    rows = self._get_rows()
    rows_top = rect.y + pad_y + 78
    rows_height = max(0.0, rect.height - (pad_y * 2 + 78))
    row_h = rows_height / max(1, len(rows))
    label_w = min(260.0, content_w * 0.32)
    value_x = rect.x + pad_x + label_w + 16
    value_w = max(0.0, content_w - label_w - 16)

    for idx, (label, primary, primary_color, subline, subline_color) in enumerate(rows):
      y = rows_top + idx * row_h
      if idx > 0:
        rl.draw_line(int(rect.x + pad_x), int(y), int(rect.x + rect.width - pad_x), int(y), ROW_DIVIDER_COLOR)
      gui_label(rl.Rectangle(rect.x + pad_x, y, label_w, row_h), label, 42,
                LABEL_MUTED_COLOR, font_weight=FontWeight.MEDIUM, elide_right=True)

      primary_size = 48 if idx < 2 else 44
      if subline:
        block_h = 54 + 44
        top_y = y + max(0.0, (row_h - block_h) / 2)
        gui_label(rl.Rectangle(value_x, top_y, value_w, 54), primary, primary_size,
                  primary_color, font_weight=FontWeight.MEDIUM, alignment=TextAlignment.RIGHT, elide_right=True)
        sub_size = 40 if idx == 0 else 38
        gui_label(rl.Rectangle(value_x, top_y + 54, value_w, 44), subline, sub_size,
                  subline_color, font_weight=FontWeight.NORMAL, alignment=TextAlignment.RIGHT, elide_right=True)
      else:
        gui_label(rl.Rectangle(value_x, y, value_w, row_h), primary, primary_size,
                  primary_color, font_weight=FontWeight.MEDIUM, alignment=TextAlignment.RIGHT, elide_right=True)


class OffroadActionsCard(Widget):
  """Quick-access off-road actions replacing the Firehose promo."""

  def __init__(self):
    super().__init__()
    self._open_settings_callback: Callable[[PanelType], None] | None = None
    self._wifi_btn = self._child(Button(lambda: tr("Wi-Fi Networks"),
                                        lambda: self._open_panel(PanelType.NETWORK),
                                        font_size=54, button_style=ButtonStyle.PRIMARY))
    self._toggles_btn = self._child(Button(lambda: tr("Driving Toggles"),
                                           lambda: self._open_panel(PanelType.TOGGLES),
                                           font_size=54, button_style=ButtonStyle.NORMAL))
    self._software_btn = self._child(Button(self._software_label,
                                            lambda: self._open_panel(PanelType.SOFTWARE),
                                            font_size=54, button_style=ButtonStyle.NORMAL))
    self._pair_btn = self._child(Button(lambda: tr("Pair Device"),
                                        self._show_pairing,
                                        font_size=54, button_style=ButtonStyle.NORMAL))
    self._reboot_btn = self._child(Button(lambda: tr("Reboot"),
                                          self._reboot_prompt,
                                          font_size=50, button_style=ButtonStyle.NORMAL))
    self._power_off_btn = self._child(Button(lambda: tr("Power Off"),
                                             self._power_off_prompt,
                                             font_size=50, button_style=ButtonStyle.DANGER))

    self._pair_btn.set_visible(lambda: not ui_state.prime_state.is_paired())
    self._reboot_btn.set_enabled(ui_state.is_offroad)
    self._power_off_btn.set_enabled(ui_state.is_offroad)

  def set_open_settings_callback(self, callback: Callable[[PanelType], None] | None) -> None:
    self._open_settings_callback = callback

  def _open_panel(self, panel: PanelType) -> None:
    if self._open_settings_callback is not None:
      self._open_settings_callback(panel)

  @staticmethod
  def _software_label() -> str:
    return tr("Install Update") if ui_state.params.get_bool("UpdateAvailable") else tr("Software")

  @staticmethod
  def _show_pairing() -> None:
    if not system_time_valid():
      gui_app.push_widget(alert_dialog(tr("Please connect to Wi-Fi to complete initial pairing")))
      return
    gui_app.push_widget(PairingDialog())

  @staticmethod
  def _reboot_prompt() -> None:
    if ui_state.started or ui_state.engaged:
      gui_app.push_widget(alert_dialog(tr("Disengage to Reboot")))
      return

    def perform_reboot(result: DialogResult) -> None:
      if not ui_state.started and not ui_state.engaged and result == DialogResult.CONFIRM:
        ui_state.params.put_bool("DoReboot", True, block=True)

    gui_app.push_widget(ConfirmDialog(tr("Are you sure you want to reboot?"), tr("Reboot"), callback=perform_reboot))

  @staticmethod
  def _power_off_prompt() -> None:
    if ui_state.started or ui_state.engaged:
      gui_app.push_widget(alert_dialog(tr("Disengage to Power Off")))
      return

    def perform_power_off(result: DialogResult) -> None:
      if not ui_state.started and not ui_state.engaged and result == DialogResult.CONFIRM:
        ui_state.params.put_bool("DoShutdown", True, block=True)

    gui_app.push_widget(ConfirmDialog(tr("Are you sure you want to power off?"), tr("Power Off"), callback=perform_power_off))

  def _render(self, rect: rl.Rectangle):
    spacing = 24
    primary_buttons = [self._wifi_btn, self._toggles_btn, self._software_btn]
    if self._pair_btn.is_visible:
      primary_buttons.append(self._pair_btn)

    row_count = len(primary_buttons) + 1
    btn_height = max(90.0, (rect.height - spacing * (row_count - 1)) / row_count)

    y = rect.y
    for btn in primary_buttons:
      btn.render(rl.Rectangle(rect.x, y, rect.width, btn_height))
      y += btn_height + spacing

    half_w = (rect.width - spacing) / 2
    self._reboot_btn.render(rl.Rectangle(rect.x, y, half_w, btn_height))
    self._power_off_btn.render(rl.Rectangle(rect.x + half_w + spacing, y, half_w, btn_height))
