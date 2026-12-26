import threading
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from openpilot.selfdrive.ui.layouts.settings.lateral_maneuver import set_lateral_maneuver_mode


@pytest.fixture
def navigation(monkeypatch, tmp_path):
  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  from openpilot.selfdrive.ui.layouts import main
  from openpilot.system.ui.widgets import Widget

  class Layout(Widget):
    def __init__(self):
      super().__init__()
      self._setup_widget = self
      self.completed = True

    def _render(self, rect):
      pass

    set_callbacks = set_open_settings_callback = set_current_panel = lambda *args, **kwargs: None

  for name in ('Sidebar', 'HomeLayout', 'BodyLayout', 'SettingsLayout', 'AugmentedRoadView', 'OnboardingWindow'):
    monkeypatch.setattr(main, name, Layout)
  monkeypatch.setattr(main, 'Screensaver', lambda *_: None)
  monkeypatch.setattr(main.messaging, 'PubMaster', Mock())
  state = SimpleNamespace(started=False, parked=False, ignition=False, is_body=False)
  monkeypatch.setattr(main, 'ui_state', state)
  device = SimpleNamespace(add_interactive_timeout_callback=Mock())
  state.add_on_body_changed_callbacks = Mock()
  monkeypatch.setattr(main, 'device', device)
  app = main.gui_app
  monkeypatch.setattr(app, '_nav_stack', [])
  monkeypatch.setattr(app, '_nav_stack_ticks', [])
  layout = main.MainLayout()

  def tick():
    for callback in app._nav_stack_ticks:
      callback()

  return SimpleNamespace(app=app, main=main, layout=layout, state=state, tick=tick, dialog=Layout,
                         timeout=device.add_interactive_timeout_callback.call_args.args[0])


def test_started_transition_reveals_road_view_under_nested_dialogs(navigation):
  n = navigation
  n.layout.open_settings(n.main.PanelType.NETWORK)
  n.app.push_widget(n.dialog())
  n.app.push_widget(n.dialog())
  n.state.started = n.state.ignition = True
  n.tick()
  assert n.app.get_active_widget() is n.layout
  assert n.layout._current_mode == n.main.MainState.ONROAD
  assert not n.layout._sidebar.is_visible


def test_leaving_park_reveals_road_view_without_another_started_edge(navigation):
  n = navigation
  n.state.started = n.state.ignition = n.state.parked = True
  n.tick()
  n.layout.open_settings(n.main.PanelType.DEVICE)
  n.app.push_widget(n.dialog())
  n.tick()
  assert n.app.get_active_widget() is not n.layout
  n.state.parked = False
  n.tick()
  assert n.app.get_active_widget() is n.layout
  assert n.layout._current_mode == n.main.MainState.ONROAD


def test_menu_timeout_returns_to_road_view_and_dismisses_dialog(navigation):
  n = navigation
  n.state.started = n.state.ignition = True
  n.tick()
  n.layout._sidebar.set_visible(True)
  n.layout.open_settings(n.main.PanelType.DEVICE)
  n.app.push_widget(n.dialog())
  n.tick()
  assert n.app.get_active_widget() is not n.layout
  n.timeout()
  assert n.app.get_active_widget() is n.layout
  assert n.layout._current_mode == n.main.MainState.ONROAD
  assert not n.layout._sidebar.is_visible


@pytest.mark.parametrize('started', [False, True])
def test_transition_and_timeout_preserve_onboarding(navigation, started):
  n = navigation
  n.app.push_widget(n.layout._onboarding_window)
  n.state.started = n.state.ignition = started
  n.tick()
  n.timeout()
  assert n.app.get_active_widget() is n.layout._onboarding_window
  assert n.layout._current_mode == n.main.MainState.HOME
  n.app.pop_widget()
  n.tick()
  assert n.layout._current_mode == (n.main.MainState.ONROAD if started else n.main.MainState.HOME)


def test_parked_menu_timeout_keeps_screensaver_visible(navigation):
  n = navigation
  n.state.started = n.state.ignition = n.state.parked = True
  n.tick()
  n.layout.open_settings(n.main.PanelType.DEVICE)
  screensaver = n.dialog()
  n.app.push_widget(screensaver)
  n.timeout()
  assert n.app.get_active_widget() is screensaver


def test_ignition_and_leaving_park_do_not_bypass_system_startup(navigation):
  n = navigation
  n.state.ignition = True
  n.state.parked = False
  n.tick()
  n.timeout()
  assert n.layout._current_mode == n.main.MainState.HOME


def test_offroad_transition_updates_home_without_dismissing_dialog(navigation):
  n = navigation
  n.state.started = n.state.ignition = True
  n.tick()
  dialog = n.dialog()
  n.app.push_widget(dialog)
  n.state.started = n.state.ignition = False
  n.tick()
  assert n.app.get_active_widget() is dialog
  assert n.layout._current_mode == n.main.MainState.HOME


def test_enabling_lateral_maneuver_mode_clears_live_delay():
  params = Mock()

  set_lateral_maneuver_mode(params, True)

  assert params.method_calls == [
    call.remove("LiveDelay"),
    call.put_bool("LateralManeuverMode", True, block=True),
  ]


def test_disabling_lateral_maneuver_mode_preserves_live_delay():
  params = Mock()

  set_lateral_maneuver_mode(params, False)

  assert params.method_calls == [
    call.put_bool("LateralManeuverMode", False, block=True),
  ]


@pytest.fixture
def longitudinal_mode(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.common.params import Params
  from openpilot.selfdrive.ui.widgets import longitudinal_mode

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path))
  params = Params()
  state = SimpleNamespace(params=params, started=False, ignition=False, is_release=False, alpha_long_enabled=False,
                          CP=SimpleNamespace(alphaLongitudinalAvailable=True))
  state.is_offroad = lambda: not state.started
  state.update_params = lambda: setattr(state, 'alpha_long_enabled', params.get_bool('AlphaLongitudinalEnabled'))
  monkeypatch.setattr(longitudinal_mode, 'ui_state', state)
  app = longitudinal_mode.gui_app
  monkeypatch.setattr(app, 'font', lambda *args: rl.Font())
  dialogs = []
  monkeypatch.setattr(app, 'push_widget', dialogs.append)
  monkeypatch.setattr(app, 'pop_widget', Mock())
  return SimpleNamespace(button=longitudinal_mode.LongitudinalModeButton(), params=params, state=state, dialogs=dialogs)


def test_home_longitudinal_mode_confirms_enable_and_uses_existing_setting(longitudinal_mode):
  m = longitudinal_mode
  assert m.button.is_visible
  assert m.button._label._text() == 'Radar'
  m.button._toggle()
  assert not m.params.get_bool('AlphaLongitudinalEnabled')
  assert m.params.get('OnroadCycleRequested') is None
  m.dialogs[-1]._confirm_button_callback()
  assert m.params.get_bool('AlphaLongitudinalEnabled')
  assert m.params.get_bool('OnroadCycleRequested')
  assert m.button._label._text() == 'Alpha'

  m.params.remove('OnroadCycleRequested')
  m.button._toggle()
  assert not m.params.get_bool('AlphaLongitudinalEnabled')
  assert m.params.get_bool('OnroadCycleRequested')
  assert m.button._label._text() == 'Radar'
  assert len(m.dialogs) == 1


def test_home_longitudinal_mode_cancel_preserves_selection(longitudinal_mode):
  m = longitudinal_mode
  m.button._toggle()
  m.dialogs[-1]._cancel_button_callback()
  assert not m.params.get_bool('AlphaLongitudinalEnabled')
  assert m.params.get('OnroadCycleRequested') is None
  assert m.button._label._text() == 'Radar'


@pytest.mark.parametrize('blocked', ['ignition', 'started', 'is_release', 'unknown_car', 'unsupported_car'])
@pytest.mark.parametrize('confirm_open', [False, True])
def test_home_longitudinal_mode_rechecks_availability(longitudinal_mode, blocked, confirm_open):
  m = longitudinal_mode
  if confirm_open:
    m.button._toggle()
  if blocked == 'unknown_car':
    m.state.CP = None
  elif blocked == 'unsupported_car':
    m.state.CP.alphaLongitudinalAvailable = False
  else:
    setattr(m.state, blocked, True)
  assert not m.button.is_visible
  if confirm_open:
    m.dialogs[-1]._confirm_button_callback()
  else:
    m.button._toggle()
    assert not m.dialogs
  assert not m.params.get_bool('AlphaLongitudinalEnabled')
  assert m.params.get('OnroadCycleRequested') is None


def test_home_longitudinal_mode_reflects_settings_changes(longitudinal_mode):
  m = longitudinal_mode
  m.params.put_bool('AlphaLongitudinalEnabled', True, block=True)
  m.state.update_params()
  assert m.button._label._text() == 'Alpha'


@pytest.mark.parametrize('variant', ['tici', 'mici'])
def test_following_preference_is_shared_across_eco_states(monkeypatch, tmp_path, variant):
  import raylib_nb as rl
  from pathlib import Path
  from openpilot.cereal import log
  from openpilot.common.params import Params
  from openpilot.selfdrive.ui.ui_state import UIState
  from openpilot.system.ui.lib.application import gui_app

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path))
  params = Params()
  params.put('LongitudinalPersonality', 0, block=True)
  Path(params.get_param_path('EcoModeEnabled')).write_text('1')
  Path(params.get_param_path('EcoLongitudinalPersonality')).write_text('2')
  state = object.__new__(UIState)
  state._initialize()
  state._engaged_transition_callbacks = []
  state.started = True
  message = log.SelfdriveState.new_message(personality=0)
  state.sm.data['selfdriveState'] = message
  state.sm.updated['selfdriveState'] = True
  monkeypatch.setattr(gui_app, 'texture', lambda *args, **kwargs: rl.Texture())
  monkeypatch.setattr(gui_app, 'font', lambda *args, **kwargs: rl.Font())
  from openpilot.selfdrive.ui.layouts.settings import initial_cruise_speed
  monkeypatch.setattr(initial_cruise_speed, 'ui_state', state)
  from openpilot.selfdrive.ui.mici.layouts.settings import initial_cruise_speed as mici_initial_cruise_speed
  monkeypatch.setattr(mici_initial_cruise_speed, 'ui_state', state)
  if variant == 'tici':
    from openpilot.selfdrive.ui.layouts.settings import toggles
    monkeypatch.setattr(toggles, 'ui_state', state)
    layout = toggles.TogglesLayout()
    assert 'EcoModeEnabled' not in layout._toggles
    def selected():
      return layout._long_personality_setting.action_item.selected_button

    def select_standard():
      layout._set_longitudinal_personality(1)
      layout._refresh_personality()
  else:
    from openpilot.selfdrive.ui.mici.layouts.settings import driving as toggles
    monkeypatch.setattr(toggles, 'ui_state', state)
    layout = toggles.DrivingLayoutMici()
    assert 'EcoModeEnabled' not in dict(layout._refresh_toggles)
    profile = layout._personality_toggle
    monkeypatch.setattr(profile._params, 'put', lambda key, value: Params.put(profile._params, key, value, block=True))

    def selected():
      return profile._options.index(profile.value)

    def select_standard():
      profile._handle_mouse_release(None)

  assert selected() == 0
  message.ecoMode = True
  layout._update_state()
  assert selected() == 0
  select_standard()
  assert selected() == 1
  assert params.get('LongitudinalPersonality') == 1
  for enabled, personality in ((False, 1), (True, 1)):
    message.ecoMode = enabled
    message.personality = personality
    layout._update_state()
    assert selected() == personality


def test_read_git_short_sha_handles_repo_submodule_packed_refs_and_missing(tmp_path):
  from openpilot.selfdrive.ui.widgets.offroad_home import read_git_short_sha

  repo = tmp_path / "repo"
  (repo / ".git" / "refs" / "heads").mkdir(parents=True)
  (repo / ".git" / "HEAD").write_text("ref: refs/heads/ody-op-test\n")
  (repo / ".git" / "refs" / "heads" / "ody-op-test").write_text("abcdef1234567890\n")
  assert read_git_short_sha(repo) == "abcdef1"

  sub = tmp_path / "sub"
  sub.mkdir()
  sub_git = tmp_path / "modules" / "sub"
  sub_git.mkdir(parents=True)
  (sub / ".git").write_text(f"gitdir: {sub_git}\n")
  (sub_git / "HEAD").write_text("ref: refs/heads/main\n")
  (sub_git / "packed-refs").write_text("# pack-refs\n1234567890abcdef refs/heads/main\n")
  assert read_git_short_sha(sub) == "1234567"

  missing = tmp_path / "missing"
  missing.mkdir()
  assert read_git_short_sha(missing) == ""


@pytest.mark.parametrize("started,parked,expected_calls", [(False, False, 1), (True, True, 1), (True, False, 0)])
def test_sidebar_network_tap_and_offroad_ssid(monkeypatch, started, parked, expected_calls):
  import raylib_nb as rl
  from openpilot.cereal import log
  from openpilot.selfdrive.ui.layouts import sidebar as module
  from openpilot.system.ui.lib.application import MousePos

  state = SimpleNamespace(started=started, parked=parked, recording_audio=False,
                          panda_type=log.PandaState.PandaType.uno, sm=object())
  monkeypatch.setattr(module, "ui_state", state)
  monkeypatch.setattr(module.gui_app, "texture", lambda *args, **kwargs: rl.Texture())
  monkeypatch.setattr(module.gui_app, "font", lambda *args, **kwargs: rl.Font())

  sb = module.Sidebar()
  assert module.FONT_SIZE >= 38
  sb._net_type = module.NETWORK_TYPES[log.DeviceState.NetworkType.wifi]
  wifi_manager = SimpleNamespace(is_tethering_active=lambda: False, connected_ssid="OdysseyGuest")
  sb.set_wifi_manager(wifi_manager)

  if not started or parked:
    assert sb._get_network_label() == "OdysseyGuest"
  else:
    assert sb._get_network_label() == "Wi-Fi"

  wifi_manager.connected_ssid = None
  assert sb._get_network_label() == "Wi-Fi"

  network_clicks = []
  sb.set_callbacks(on_network=lambda: network_clicks.append(True))
  sb._handle_mouse_release(MousePos(module.NETWORK_BTN.x + 20, module.NETWORK_BTN.y + 20))
  assert len(network_clicks) == expected_calls


def test_network_ui_header_text_and_disconnect_clears_ip(monkeypatch):
  import raylib_nb as rl
  from openpilot.system.ui.lib.wifi_manager import NO_STATE, WifiManager
  from openpilot.system.ui.widgets import network as module

  monkeypatch.setattr(module.gui_app, "texture", lambda *args, **kwargs: rl.Texture())
  monkeypatch.setattr(module.gui_app, "font", lambda *args, **kwargs: rl.Font())
  monkeypatch.setattr(module, "WifiManagerUI", lambda wm: SimpleNamespace(add_callbacks=lambda *a, **kw: None))
  monkeypatch.setattr(module, "AdvancedNetworkSettings", lambda wm: SimpleNamespace())

  wm = SimpleNamespace(
    is_tethering_active=lambda: False,
    connected_ssid="HomeNet",
    connecting_to_ssid=None,
    ipv4_address="192.168.1.42",
  )
  ui = module.NetworkUI(wm)
  assert ui._get_wifi_header_text()[:2] == ("HomeNet", "192.168.1.42")

  # Direct Saved shortcut returns to WIFI; Advanced -> Saved returns to ADVANCED
  ui._saved_button._click_callback()
  assert ui._current_panel == module.PanelType.SAVED
  ui._cycle_panel()
  assert ui._current_panel == module.PanelType.WIFI
  ui._open_saved(module.PanelType.ADVANCED)
  assert ui._current_panel == module.PanelType.SAVED
  ui._cycle_panel()
  assert ui._current_panel == module.PanelType.ADVANCED

  wm.connected_ssid = None
  wm.connecting_to_ssid = "HotelWiFi"
  assert ui._get_wifi_header_text()[:2] == ("Connecting...", "HotelWiFi")

  wm.connecting_to_ssid = None
  assert ui._get_wifi_header_text()[:2] == ("Wi-Fi", "Not connected")

  wm.is_tethering_active = lambda: True
  wm.ipv4_address = "192.168.43.1"
  assert ui._get_wifi_header_text()[:2] == ("Tethering Active", "192.168.43.1")

  fake_wm = object.__new__(WifiManager)
  fake_wm._exit = True
  fake_wm._active = False
  fake_wm._lock = threading.RLock()
  fake_wm._tethering_ssid = "comma-hotspot"
  fake_wm._state = {**NO_STATE, "ssid": "HomeNet", "connected": True, "ip": "192.168.1.42"}
  fake_wm._networks = []
  fake_wm._forgetting = []
  fake_wm._callback_queue = []
  fake_wm._need_auth = []
  fake_wm._activated = []
  fake_wm._forgotten = []
  fake_wm._networks_updated = []
  fake_wm._disconnected = []
  fake_wm._update(dict(NO_STATE))
  assert fake_wm.ipv4_address == ""
  assert fake_wm.connected_ssid is None


def test_home_layout_ad_free_status_actions_and_upload_clearance(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.cereal import log
  from openpilot.common.params import Params
  from openpilot.selfdrive.ui.layouts import home as home_module
  from openpilot.selfdrive.ui.layouts.settings.settings import PanelType
  from openpilot.selfdrive.ui.widgets import offroad_home as offroad_module

  monkeypatch.setenv("PARAMS_ROOT", str(tmp_path / "params"))
  params = Params()
  params.put("GitBranch", "ody-op-test", block=True)
  params.put("UpdaterCurrentDescription", "0.10.0-dev", block=True)

  repo = tmp_path / "repo"
  (repo / ".git").mkdir(parents=True)
  (repo / ".git" / "HEAD").write_text("1234567890abcdef\n")
  (repo / "opendbc_repo" / ".git").mkdir(parents=True)
  (repo / "opendbc_repo" / ".git" / "HEAD").write_text("fedcba9876543210\n")

  class SubMaster(dict):
    seen = {"deviceState": True, "peripheralState": True}
    valid = {"peripheralState": True}

  ds = SimpleNamespace(freeSpacePercent=64.2, maxTempC=42.0, thermalStatus=log.DeviceState.ThermalStatus.ok)
  ps = SimpleNamespace(pandaType=log.PandaState.PandaType.uno, voltage=12600)
  sm = SubMaster(deviceState=ds, peripheralState=ps)
  state = SimpleNamespace(
    params=params,
    started=False,
    engaged=False,
    ignition=False,
    is_release=False,
    alpha_long_enabled=True,
    CP=SimpleNamespace(carFingerprint="HONDA_ODYSSEY_5G_MMR", alphaLongitudinalAvailable=True),
    sm=sm,
    prime_state=SimpleNamespace(is_paired=lambda: True),
    is_offroad=lambda: True,
  )
  monkeypatch.setattr(offroad_module, "ui_state", state)
  monkeypatch.setattr(offroad_module.gui_app, "font", lambda *args, **kwargs: rl.Font())
  monkeypatch.setattr(offroad_module.gui_app, "texture", lambda *args, **kwargs: rl.Texture())
  dialogs = []
  monkeypatch.setattr(offroad_module.gui_app, "push_widget", dialogs.append)
  monkeypatch.setattr(offroad_module.gui_app, "pop_widget", lambda: None)

  monkeypatch.setattr(home_module, "UpdateAlert", lambda: SimpleNamespace(refresh=lambda: False, set_dismiss_callback=lambda cb: None))
  monkeypatch.setattr(home_module, "OffroadAlert", lambda: SimpleNamespace(refresh=lambda: 0, set_dismiss_callback=lambda cb: None))
  monkeypatch.setattr(home_module, "LongitudinalModeButton", lambda: SimpleNamespace(
    rect=rl.Rectangle(0, 0, 280, 70), set_rect=lambda r: None, set_visible=lambda v: None,
    set_position=lambda x, y: setattr(layout_pos, 'y', y), is_visible=True, render=lambda: None,
  ))
  layout_pos = SimpleNamespace(y=0)
  monkeypatch.setattr(home_module.gui_app, "font", lambda *args, **kwargs: rl.Font())

  params.put("Notifications", [{"id": "ad", "image": "/tmp/promo.png", "dismissed": False}], block=True)
  layout = home_module.HomeLayout()
  layout._status_card = offroad_module.DeviceStatusCard(repo_root=repo)
  wifi_manager = SimpleNamespace(is_tethering_active=lambda: False, connected_ssid="GarageWiFi",
                                 connecting_to_ssid=None, ipv4_address="10.0.0.55")
  layout.set_wifi_manager(wifi_manager)
  layout.set_rect(rl.Rectangle(300, 0, 1860, 1080))
  layout.update_available = True
  layout._update_state()
  layout._refresh()

  assert layout_pos.y == layout.update_notif_rect.y == layout.alert_notif_rect.y
  assert layout.alert_notif_rect.x == layout.update_notif_rect.x + layout.update_notif_rect.width + home_module.SPACING
  assert layout.left_column_rect.y + layout.left_column_rect.height <= 1080 - 156
  assert layout.right_column_rect.y + layout.right_column_rect.height <= 1080 - 156

  labels_drawn = []
  monkeypatch.setattr(offroad_module, "gui_label", lambda rect, text, font_size=0, *a, **kw: labels_drawn.append((text, font_size)))
  monkeypatch.setattr(offroad_module.rl, "draw_rectangle_rounded", lambda *a: None)
  monkeypatch.setattr(offroad_module.rl, "draw_rectangle_rounded_lines_ex", lambda *a: None)
  monkeypatch.setattr(offroad_module.rl, "draw_line", lambda *a: None)
  monkeypatch.setattr(home_module.gui_app, "texture", lambda *a, **kw: pytest.fail("promo notification image must not render"))
  layout._render_left_column()
  layout._actions_card._render(layout.right_column_rect)

  texts = [text for text, _ in labels_drawn]
  assert all(size >= 38 for _, size in labels_drawn)
  assert "Upgrade Now" not in texts
  assert "Calibration" not in texts
  assert "Uncalibrated" not in texts
  assert "Honda Odyssey 5G MMR" in texts
  assert "GarageWiFi" in texts
  assert "10.0.0.55" in texts
  assert "64% free" in texts
  assert "42°C" in texts
  assert "ody-op-test · 1234567" in texts
  assert "opendbc fedcba9" in texts
  assert "12.6V" in texts
  assert "Wi-Fi Networks" in texts
  assert "Driving Toggles" in texts
  assert "Software" in texts
  assert "Reboot" in texts
  assert "Power Off" in texts

  # Warning / danger thresholds and hidden when unknown
  ps.voltage = 12000
  labels_drawn.clear()
  layout._status_card._render(layout.left_column_rect)
  assert ("12.0V", 46) in labels_drawn

  ps.voltage = 11500
  labels_drawn.clear()
  layout._status_card._render(layout.left_column_rect)
  assert ("11.5V", 46) in labels_drawn

  ps.pandaType = log.PandaState.PandaType.unknown
  labels_drawn.clear()
  layout._status_card._render(layout.left_column_rect)
  assert all("V" not in t for t, _ in labels_drawn if t.endswith("V"))

  opened_panels = []
  layout.set_open_settings_callback(opened_panels.append)
  from openpilot.system.ui.lib.application import MousePos
  layout._status_card._handle_mouse_release(MousePos(layout._status_card._wifi_row_rect.x + 20,
                                                      layout._status_card._wifi_row_rect.y + 20))
  # Tapping Storage row (row 1) does not navigate.
  storage_y = layout._status_card._wifi_row_rect.y + (layout._status_card._wifi_row_rect.height + 12) + 20
  layout._status_card._handle_mouse_release(MousePos(layout._status_card._wifi_row_rect.x + 20, storage_y))
  layout._status_card._handle_mouse_release(MousePos(layout._status_card._build_row_rect.x + 20,
                                                      layout._status_card._build_row_rect.y + 20))
  layout._actions_card._wifi_btn._click_callback()
  layout._actions_card._toggles_btn._click_callback()
  layout._actions_card._software_btn._click_callback()
  assert opened_panels == [PanelType.NETWORK, PanelType.SOFTWARE, PanelType.NETWORK, PanelType.TOGGLES, PanelType.SOFTWARE]

  # Stub-safe SubMaster read when deviceState has not been seen yet.
  state.sm = SimpleNamespace()
  stub_rows = layout._status_card._get_rows()
  assert stub_rows[1][1] == "—"

  layout._actions_card._reboot_btn._click_callback()
  assert len(dialogs) == 1
  dialogs[-1]._confirm_button_callback()
  assert params.get_bool("DoReboot") is True

  layout._actions_card._power_off_btn._click_callback()
  assert len(dialogs) == 2
  dialogs[-1]._confirm_button_callback()
  assert params.get_bool("DoShutdown") is True


def test_saved_ssids_and_saved_networks_ui_forget(monkeypatch):
  import raylib_nb as rl
  from openpilot.system.ui.lib.wifi_manager import NO_STATE, WifiManager
  from openpilot.system.ui.widgets import network as module

  fake_wm = object.__new__(WifiManager)
  fake_wm._exit = True
  fake_wm._lock = threading.RLock()
  fake_wm._tethering_ssid = "comma-hotspot"
  fake_wm._state = {
    **NO_STATE,
    "saved": ["comma-hotspot", "ZebraHome", "AlphaCafe", "AutoOpenGuest"],
    "ssid": "ZebraHome",
    "connected": True,
  }
  fake_wm._auto_open_connection = SimpleNamespace(ssid="AutoOpenGuest")

  assert fake_wm.saved_ssids == ["ZebraHome", "AlphaCafe"]

  forgotten = []
  dialogs = []
  monkeypatch.setattr(module.gui_app, "font", lambda *args, **kwargs: rl.Font())
  monkeypatch.setattr(module.gui_app, "push_widget", dialogs.append)
  monkeypatch.setattr(module.gui_app, "pop_widget", lambda: None)

  wm = SimpleNamespace(saved_ssids=["HomeNet", "OutOfRangeNet"], connected_ssid="HomeNet",
                       forget_connection=lambda ssid: forgotten.append(ssid))
  saved_ui = module.SavedNetworksUI(wm)
  saved_ui._confirm_forget("OutOfRangeNet")
  assert len(dialogs) == 1
  dialogs[0]._confirm_button_callback()
  assert forgotten == ["OutOfRangeNet"]
