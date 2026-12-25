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
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog, alert_dialog
from openpilot.system.ui.widgets.label import gui_label

ThermalStatus = log.DeviceState.ThermalStatus

CARD_BG_COLOR = rl.Color(30, 33, 39, 255)
CARD_BORDER_COLOR = rl.Color(255, 255, 255, 28)
ROW_DIVIDER_COLOR = rl.Color(255, 255, 255, 26)
LABEL_MUTED_COLOR = rl.Color(175, 185, 195, 255)
SUBLINE_LIGHT_COLOR = rl.Color(215, 222, 230, 255)
GOOD_COLOR = rl.Color(128, 216, 166, 255)
WARNING_COLOR = rl.Color(218, 202, 37, 255)
DANGER_COLOR = rl.Color(226, 44, 44, 255)

TILE_PRIMARY_BG = rl.Color(52, 82, 208, 255)
TILE_PRIMARY_PRESSED = rl.Color(42, 68, 180, 255)
TILE_PRIMARY_BORDER = rl.Color(120, 150, 255, 95)

TILE_SLATE_BG = rl.Color(46, 51, 60, 255)
TILE_SLATE_PRESSED = rl.Color(62, 69, 82, 255)
TILE_SLATE_BORDER = rl.Color(255, 255, 255, 26)

TILE_DANGER_BG = rl.Color(168, 44, 50, 255)
TILE_DANGER_PRESSED = rl.Color(196, 52, 58, 255)
TILE_DANGER_BORDER = rl.Color(255, 115, 120, 80)


def _roundness(rect: rl.Rectangle, radius: float) -> float:
  half_min = min(rect.width, rect.height) / 2.0
  if half_min <= 0:
    return 0.0
  return min(1.0, radius / half_min)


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
  seen = getattr(sm, "seen", {})
  valid = getattr(sm, "valid", {})
  if not seen.get("peripheralState", False) or not valid.get("peripheralState", False):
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
    self._open_settings_callback: Callable[[PanelType], None] | None = None
    self._wifi_row_rect = rl.Rectangle(0, 0, 0, 0)
    self._chevron = gui_app.texture("icons/chevron_right.png", 26, 26)
    self._free_pct: float | None = None
    self._mount_text = tr("Uncalibrated")
    self._learner_text = ""
    self._root_build_text = "—"
    self._opendbc_build_text = ""

  def set_wifi_manager(self, wifi_manager) -> None:
    self._wifi_manager = wifi_manager

  def set_open_settings_callback(self, callback: Callable[[PanelType], None] | None) -> None:
    self._open_settings_callback = callback

  def _handle_mouse_release(self, mouse_pos) -> None:
    if (self._open_settings_callback is not None and
        rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), self._wifi_row_rect)):
      self._open_settings_callback(PanelType.NETWORK)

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
    self._free_pct = None
    temp_text = ""
    temp_color = LABEL_MUTED_COLOR
    if getattr(ui_state.sm, "seen", {}).get("deviceState", False):
      ds = ui_state.sm["deviceState"]
      free_pct = max(0.0, min(100.0, float(ds.freeSpacePercent)))
      self._free_pct = free_pct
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
    card_roundness = _roundness(rect, 28)
    rl.draw_rectangle_rounded(rect, card_roundness, 16, CARD_BG_COLOR)
    rl.draw_rectangle_rounded_lines_ex(rect, card_roundness, 16, 2, CARD_BORDER_COLOR)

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
      pill_roundness = _roundness(pill_rect, 20)
      rl.draw_rectangle_rounded(pill_rect, pill_roundness, 12, rl.Color(22, 25, 30, 255))
      rl.draw_rectangle_rounded_lines_ex(pill_rect, pill_roundness, 12, 2, voltage_color)
      gui_label(pill_rect, voltage_text, 46, voltage_color, font_weight=FontWeight.BOLD, alignment=TextAlignment.CENTER)
      title_w = max(0.0, content_w - pill_w - 20)
    gui_label(rl.Rectangle(rect.x + pad_x, rect.y + pad_y, title_w, 64), title, 56,
              rl.WHITE, font_weight=FontWeight.BOLD, elide_right=True)

    rows = self._get_rows()
    rows_top = rect.y + pad_y + 82
    rl.draw_line(int(rect.x + pad_x), int(rows_top), int(rect.x + rect.width - pad_x), int(rows_top), ROW_DIVIDER_COLOR)
    rows_height = max(0.0, rect.height - (pad_y * 2 + 82))
    row_h = rows_height / max(1, len(rows))
    label_w = min(260.0, content_w * 0.32)
    value_x = rect.x + pad_x + label_w + 16
    value_w = max(0.0, content_w - label_w - 16)

    for idx, (label, primary, primary_color, subline, subline_color) in enumerate(rows):
      y = rows_top + idx * row_h
      if idx > 0:
        rl.draw_line(int(rect.x + pad_x), int(y), int(rect.x + rect.width - pad_x), int(y), ROW_DIVIDER_COLOR)

      row_value_w = value_w
      if idx == 0:
        self._wifi_row_rect = rl.Rectangle(rect.x + pad_x - 12, y + 6, content_w + 24, max(0.0, row_h - 12))
        if self._open_settings_callback is not None:
          if self.is_pressed:
            rl.draw_rectangle_rounded(self._wifi_row_rect, _roundness(self._wifi_row_rect, 16), 8, rl.Color(255, 255, 255, 16))
          if self._chevron is not None and self._chevron.width > 0:
            chev_x = rect.x + rect.width - pad_x - self._chevron.width
            chev_y = y + (row_h - self._chevron.height) / 2
            rl.draw_texture_ex(self._chevron, rl.Vector2(chev_x, chev_y), 0.0, 1.0, rl.Color(255, 255, 255, 140))
            row_value_w = max(0.0, value_w - self._chevron.width - 12)

      if idx == 1 and self._free_pct is not None:
        gui_label(rl.Rectangle(rect.x + pad_x, y + max(0.0, row_h * 0.14), label_w, row_h * 0.54), label, 42,
                  LABEL_MUTED_COLOR, font_weight=FontWeight.MEDIUM, elide_right=True)
        bar_w = min(160.0, label_w)
        bar = rl.Rectangle(rect.x + pad_x, y + row_h * 0.72, bar_w, 8)
        rl.draw_rectangle_rounded(bar, 1.0, 6, rl.Color(55, 62, 74, 255))
        fill_color = rl.Color(91, 162, 255, 255) if primary_color == rl.WHITE else primary_color
        fill_w = bar_w * (self._free_pct / 100.0)
        if fill_w > 0:
          rl.draw_rectangle_rounded(rl.Rectangle(bar.x, bar.y, fill_w, bar.height), 1.0, 6, fill_color)
      else:
        gui_label(rl.Rectangle(rect.x + pad_x, y, label_w, row_h), label, 42,
                  LABEL_MUTED_COLOR, font_weight=FontWeight.MEDIUM, elide_right=True)

      primary_size = 48 if idx < 2 else 44
      if subline:
        block_h = 54 + 44
        top_y = y + max(0.0, (row_h - block_h) / 2)
        gui_label(rl.Rectangle(value_x, top_y, row_value_w, 54), primary, primary_size,
                  primary_color, font_weight=FontWeight.MEDIUM, alignment=TextAlignment.RIGHT, elide_right=True)
        sub_size = 40 if idx == 0 else 38
        gui_label(rl.Rectangle(value_x, top_y + 54, row_value_w, 44), subline, sub_size,
                  subline_color, font_weight=FontWeight.NORMAL, alignment=TextAlignment.RIGHT, elide_right=True)
      else:
        gui_label(rl.Rectangle(value_x, y, row_value_w, row_h), primary, primary_size,
                  primary_color, font_weight=FontWeight.MEDIUM, alignment=TextAlignment.RIGHT, elide_right=True)


class ActionTileButton(Widget):
  """Rounded automotive action tile with optional leading icon and trailing chevron."""

  def __init__(
    self,
    text: str | Callable[[], str],
    click_callback: Callable[[], None] | None,
    *,
    font_size: int = 48,
    bg_color: rl.Color = TILE_SLATE_BG,
    pressed_color: rl.Color = TILE_SLATE_PRESSED,
    border_color: rl.Color = TILE_SLATE_BORDER,
    icon_path: str | None = None,
    show_chevron: bool = False,
  ):
    super().__init__()
    self._text = text
    self.set_click_callback(click_callback)
    self._font_size = font_size
    self._bg_color = bg_color
    self._pressed_color = pressed_color
    self._border_color = border_color
    self._icon = gui_app.texture(icon_path, 48, 48) if icon_path else None
    self._chevron = gui_app.texture("icons/chevron_right.png", 32, 32) if show_chevron else None
    self._show_chevron = show_chevron

  def set_palette(self, bg_color: rl.Color, pressed_color: rl.Color, border_color: rl.Color) -> None:
    self._bg_color = bg_color
    self._pressed_color = pressed_color
    self._border_color = border_color

  def _handle_mouse_release(self, mouse_pos):
    if self.enabled and self._click_callback is not None:
      self._click_callback()

  def _render(self, rect: rl.Rectangle):
    roundness = _roundness(rect, 24)
    if not self.enabled:
      fill = rl.Color(self._bg_color.r, self._bg_color.g, self._bg_color.b, 120)
      border = rl.Color(self._border_color.r, self._border_color.g, self._border_color.b, 40)
      text_color = rl.Color(255, 255, 255, 110)
    else:
      fill = self._pressed_color if self.is_pressed else self._bg_color
      border = self._border_color
      text_color = rl.WHITE

    rl.draw_rectangle_rounded(rect, roundness, 12, fill)
    rl.draw_rectangle_rounded_lines_ex(rect, roundness, 12, 2, border)

    label_text = self._text() if callable(self._text) else self._text
    if self._icon is not None or self._show_chevron:
      x = rect.x + 32
      right_x = rect.x + rect.width - 32
      if self._icon is not None and self._icon.width > 0:
        icon_y = rect.y + (rect.height - self._icon.height) / 2
        rl.draw_texture_ex(self._icon, rl.Vector2(x, icon_y), 0.0, 1.0, text_color)
        x += self._icon.width + 24
      if self._chevron is not None and self._chevron.width > 0:
        chev_x = right_x - self._chevron.width
        chev_y = rect.y + (rect.height - self._chevron.height) / 2
        chev_color = rl.Color(255, 255, 255, 170) if self.enabled else text_color
        rl.draw_texture_ex(self._chevron, rl.Vector2(chev_x, chev_y), 0.0, 1.0, chev_color)
        right_x = chev_x - 16
      gui_label(rl.Rectangle(x, rect.y, max(0.0, right_x - x), rect.height), label_text, self._font_size,
                text_color, font_weight=FontWeight.MEDIUM, alignment=TextAlignment.LEFT, elide_right=True)
    else:
      gui_label(rect, label_text, self._font_size, text_color, font_weight=FontWeight.MEDIUM,
                alignment=TextAlignment.CENTER, elide_right=True)


class OffroadActionsCard(Widget):
  """Quick-access off-road actions replacing the Firehose promo."""

  def __init__(self):
    super().__init__()
    self._open_settings_callback: Callable[[PanelType], None] | None = None
    self._wifi_btn = self._child(ActionTileButton(
      lambda: tr("Wi-Fi Networks"),
      lambda: self._open_panel(PanelType.NETWORK),
      font_size=48,
      bg_color=TILE_PRIMARY_BG,
      pressed_color=TILE_PRIMARY_PRESSED,
      border_color=TILE_PRIMARY_BORDER,
      icon_path="icons/wifi_strength_full.png",
      show_chevron=True,
    ))
    self._toggles_btn = self._child(ActionTileButton(
      lambda: tr("Driving Toggles"),
      lambda: self._open_panel(PanelType.TOGGLES),
      font_size=48,
      bg_color=TILE_SLATE_BG,
      pressed_color=TILE_SLATE_PRESSED,
      border_color=TILE_SLATE_BORDER,
      icon_path="icons/settings.png",
      show_chevron=True,
    ))
    self._software_btn = self._child(ActionTileButton(
      self._software_label,
      lambda: self._open_panel(PanelType.SOFTWARE),
      font_size=48,
      bg_color=TILE_SLATE_BG,
      pressed_color=TILE_SLATE_PRESSED,
      border_color=TILE_SLATE_BORDER,
      icon_path="icons/circled_check.png",
      show_chevron=True,
    ))
    self._pair_btn = self._child(ActionTileButton(
      lambda: tr("Pair Device"),
      self._show_pairing,
      font_size=48,
      bg_color=TILE_SLATE_BG,
      pressed_color=TILE_SLATE_PRESSED,
      border_color=TILE_SLATE_BORDER,
      icon_path="icons/link.png",
      show_chevron=True,
    ))
    self._reboot_btn = self._child(ActionTileButton(
      lambda: tr("Reboot"),
      self._reboot_prompt,
      font_size=46,
      bg_color=TILE_SLATE_BG,
      pressed_color=TILE_SLATE_PRESSED,
      border_color=TILE_SLATE_BORDER,
    ))
    self._power_off_btn = self._child(ActionTileButton(
      lambda: tr("Power Off"),
      self._power_off_prompt,
      font_size=46,
      bg_color=TILE_DANGER_BG,
      pressed_color=TILE_DANGER_PRESSED,
      border_color=TILE_DANGER_BORDER,
    ))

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
    card_roundness = _roundness(rect, 28)
    rl.draw_rectangle_rounded(rect, card_roundness, 16, CARD_BG_COLOR)
    rl.draw_rectangle_rounded_lines_ex(rect, card_roundness, 16, 2, CARD_BORDER_COLOR)

    if ui_state.params.get_bool("UpdateAvailable"):
      self._software_btn.set_palette(TILE_PRIMARY_BG, TILE_PRIMARY_PRESSED, TILE_PRIMARY_BORDER)
    else:
      self._software_btn.set_palette(TILE_SLATE_BG, TILE_SLATE_PRESSED, TILE_SLATE_BORDER)

    pad = 28
    spacing = 20
    inner_x = rect.x + pad
    inner_w = max(0.0, rect.width - pad * 2)
    inner_h = max(0.0, rect.height - pad * 2)

    primary_buttons = [self._wifi_btn, self._toggles_btn, self._software_btn]
    if self._pair_btn.is_visible:
      primary_buttons.append(self._pair_btn)

    row_count = len(primary_buttons) + 1
    btn_height = max(84.0, (inner_h - spacing * (row_count - 1)) / row_count)

    y = rect.y + pad
    for btn in primary_buttons:
      btn.render(rl.Rectangle(inner_x, y, inner_w, btn_height))
      y += btn_height + spacing

    half_w = (inner_w - spacing) / 2
    self._reboot_btn.render(rl.Rectangle(inner_x, y, half_w, btn_height))
    self._power_off_btn.render(rl.Rectangle(inner_x + half_w + spacing, y, half_w, btn_height))
