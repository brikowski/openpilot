"""C3X and stock C4 white lead bars."""
import importlib
from types import SimpleNamespace

import numpy as np
import pytest


@pytest.fixture(params=['c3x', 'c4'])
def renderer(request, monkeypatch, tmp_path):
  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')
  prefix = 'mici.' if request.param == 'c4' else ''
  module = importlib.import_module(f'openpilot.selfdrive.ui.{prefix}onroad.model_renderer')
  widget = module.ModelRenderer()
  x = np.linspace(0, 100, 33)
  widget._path.raw_points = np.column_stack((x, x * 0, x * 0))
  widget.set_transform(np.array([[1080, 1000, 0], [540, 0, 1000], [1, 0, 0]]))
  widget._rect = module.rl.Rectangle(0, 0, 2160, 1080)
  widget._clip_region = widget._rect
  radar = SimpleNamespace(leadOne=SimpleNamespace(present=True, dRel=20., yRel=1., vRel=-2.),
                          leadTwo=SimpleNamespace(present=False, dRel=60., yRel=0., vRel=0.))

  class SubMaster(dict):
    frame = 1
    recv_frame = {'extrinsicsCalibration': 1, 'modelV2': 1}
    updated = {'carParams': False, 'modelV2': False, 'radarState': False}
    valid = {'radarState': True}

  model = SimpleNamespace(velocity=SimpleNamespace(x=[]), position=SimpleNamespace(x=[]))
  sm = SubMaster(radarState=radar, extrinsicsCalibration=SimpleNamespace(height=[1.22]), modelV2=model,
                selfdriveState=SimpleNamespace(enabled=True, engageable=False),
                carState=SimpleNamespace(brakePressed=False, vEgo=20.),
                carOutput=SimpleNamespace(actuatorsOutput=SimpleNamespace(torque=0.)))
  if request.param == 'c4':
    sm['longitudinalPlan'] = SimpleNamespace(longitudinalPlanSource=module.log.LongitudinalPlan.LongitudinalPlanSource.lead0)
  monkeypatch.setattr(module.ui_state, 'sm', sm)
  monkeypatch.setattr(module.ui_state, '_started_frame', 0)

  def update():
    if request.param == 'c4':
      widget._update_lead_bars(sm)
    else:
      widget._update_leads(radar, x)

  return request.param, module, widget, sm, update


def test_stock_lead_shape_and_disappearance(renderer, monkeypatch):
  from openpilot.selfdrive.ui.onroad import lead_bar

  platform, module, widget, sm, update = renderer
  update()
  draws = []
  monkeypatch.setattr(module if platform == 'c4' else lead_bar, 'draw_polygon',
                      lambda rect, points, color: draws.append((points, color)) if len(points) else None)
  widget._draw_lead_indicator()
  assert len(draws) == (1 if platform == 'c4' else 2)
  assert all(len(points) == 4 and np.isfinite(points).all() for points, _ in draws)
  assert (draws[-1][1].r, draws[-1][1].g, draws[-1][1].b) == (255, 255, 255)
  assert draws[-1][1].a > 0
  sm['radarState'].leadOne.present = False
  for _ in range(60):
    update()
  draws.clear()
  widget._draw_lead_indicator()
  assert all(color.a == 0 for _, color in draws)


def test_lead_draw_uses_platform_coordinates(renderer, monkeypatch):
  from openpilot.selfdrive.ui.onroad import lead_bar

  platform, module, widget, _, update = renderer
  widget._rect = module.rl.Rectangle(25, 40, 2160, 1080)
  update()
  leads = widget._lead_bars if platform == 'c4' else widget._lead_vehicles
  points = leads[0].bar.copy()
  draws = []
  monkeypatch.setattr(module if platform == 'c4' else lead_bar, 'draw_polygon',
                      lambda rect, points, color: draws.append(points) if len(points) else None)
  widget._draw_lead_indicator()
  np.testing.assert_allclose(draws[0 if platform == 'c4' else 1], points + ([25, 40] if platform == 'c4' else [0, 0]))


@pytest.mark.parametrize('longitudinal,valid,visible', [(True, True, True), (False, True, False), (True, False, False)])
def test_stock_lead_render_requires_longitudinal_control_and_radar(renderer, monkeypatch, longitudinal, valid, visible):
  _, module, widget, sm, update = renderer
  update()
  monkeypatch.setattr(module.ui_state, 'has_longitudinal_control', longitudinal)
  widget._transform_dirty = False
  sm.valid['radarState'] = valid
  monkeypatch.setattr(widget, '_draw_lane_lines', lambda: None)
  monkeypatch.setattr(widget, '_draw_path', lambda sm=None: None)
  draws = []
  monkeypatch.setattr(widget, '_draw_lead_indicator', lambda: draws.append(True))
  widget._render(widget._rect)
  assert bool(draws) == visible


def test_stop_bar_projects_lane_wide_amber_to_red_and_hides_behind_lead(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.selfdrive.ui.onroad import lead_bar

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')

  stop = lead_bar.StopBar()
  x = np.linspace(0, 100, 33)
  lane = np.column_stack((x, x * 0, x * 0))
  transform = np.array([[1080, 1000, 0], [540, 0, 1000], [1, 0, 0]], dtype=np.float32)
  rect = rl.Rectangle(0, 0, 2160, 1080)

  model = SimpleNamespace(
    velocity=SimpleNamespace(x=[12.0, 6.0, 0.2]),
    position=SimpleNamespace(x=[0.0, 15.0, 30.0], xStd=[0.5, 0.8, 1.0]),
  )

  for _ in range(25):
    stop.update(model, True, 10.0, [], e2e_braking=False)
  assert stop.visible
  stop.fade_filter.update(0.95)
  stop.bar = stop.project(transform, lane, 1.22, stop.d, 0.0, max_length=18.0, edges=(-1.8, 1.8))

  draws = []
  monkeypatch.setattr(lead_bar, 'draw_polygon', lambda r, pts, c: draws.append((pts, c)) if len(pts) else None)
  stop.draw(rect)
  assert len(draws) == 3  # drop shadow, white stop-line trim, vivid amber/red core
  assert all(len(pts) == 4 and np.isfinite(pts).all() for pts, _ in draws)
  assert (draws[1][1].r, draws[1][1].g, draws[1][1].b) == (255, 255, 255)
  amber_color = draws[-1][1]
  assert amber_color.r == 255 and amber_color.g > 100 and amber_color.a > 0

  # Committed e2e braking shifts smoothly toward vivid red
  for _ in range(25):
    stop.update(model, True, 10.0, [], e2e_braking=True)
  draws.clear()
  stop.draw(rect)
  red_color = draws[-1][1]
  assert red_color.g < amber_color.g

  # Presence of a closer lead car hides the stop bar
  for _ in range(25):
    stop.update(model, True, 10.0, [20.0], e2e_braking=True)
  assert not stop.visible


def test_lead_bar_tints_warm_when_braking_for_stopped_lead_and_stays_white_cruising(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.selfdrive.ui.onroad import lead_bar

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')

  lb = lead_bar.LeadBar()
  x = np.linspace(0, 100, 33)
  lane = np.column_stack((x, x * 0, x * 0))
  transform = np.array([[1080, 1000, 0], [540, 0, 1000], [1, 0, 0]], dtype=np.float32)
  rect = rl.Rectangle(0, 0, 2160, 1080)
  lb.fade_filter.x = 0.8
  lb.bar = lb.project(transform, lane, 1.22, 20.0, 0.0)

  draws = []
  monkeypatch.setattr(lead_bar, 'draw_polygon', lambda r, pts, c: draws.append(c) if len(pts) else None)
  lb.draw(rect)
  assert (draws[-1].r, draws[-1].g, draws[-1].b) == (255, 255, 255)

  for _ in range(25):
    lb.brake_filter.update(1.0)
  draws.clear()
  lb.draw(rect)
  assert draws[-1].r == 255 and draws[-1].g < 150 and draws[-1].b < 150


def test_stop_bar_suppresses_sharp_turns_and_fades_close_range(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.selfdrive.ui.onroad import lead_bar

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')

  straight = SimpleNamespace(
    velocity=SimpleNamespace(x=[12.0, 6.0, 0.2]),
    position=SimpleNamespace(x=[0.0, 15.0, 30.0], y=[0.0, 0.2, 0.5]),
  )
  sharp_turn = SimpleNamespace(
    velocity=SimpleNamespace(x=[12.0, 6.0, 0.2]),
    position=SimpleNamespace(x=[0.0, 15.0, 30.0], y=[0.0, 2.5, 6.0]),
  )
  assert lead_bar.get_planned_stop_distance(straight) is not None
  assert lead_bar.get_planned_stop_distance(sharp_turn) is None

  stop = lead_bar.StopBar()
  stop.fade_filter.x = 0.95
  stop.bar = np.array([[100, 500], [100, 520], [300, 520], [300, 500]], dtype=np.float32)
  draws = []
  monkeypatch.setattr(lead_bar, 'draw_polygon', lambda r, pts, c: draws.append(c))
  rect = rl.Rectangle(0, 0, 2160, 1080)

  stop.d = 10.0
  stop.draw(rect)
  far_alpha = draws[-1].a

  draws.clear()
  stop.d = 2.5
  stop.draw(rect)
  near_alpha = draws[-1].a
  assert 0 < near_alpha < far_alpha

  draws.clear()
  stop.d = 1.0
  stop.draw(rect)
  assert not draws


def test_lane_lines_road_edges_path_authority_and_hud_override(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.selfdrive.ui.onroad import hud_renderer, model_renderer
  from openpilot.selfdrive.ui.ui_state import UIStatus

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')

  mr = model_renderer.ModelRenderer()
  assert mr.LANE_LINE_WIDTHS[1] > mr.LANE_LINE_WIDTHS[0]
  assert mr.LANE_LINE_WIDTHS[2] > mr.LANE_LINE_WIDTHS[3]
  mr._rect = rl.Rectangle(0, 0, 2160, 1080)
  poly = np.array([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=np.float32)
  for ll in mr._lane_lines:
    ll.projected_points = poly
  for re_line in mr._road_edges:
    re_line.projected_points = poly
  mr._lane_line_probs = np.array([1.0, 1.0, 1.0, 1.0], dtype=np.float32)
  mr._road_edge_stds = np.array([0.0, 0.0], dtype=np.float32)

  calls = []
  monkeypatch.setattr(model_renderer, 'draw_polygon', lambda r, pts, color=None, gradient=None: calls.append((color, gradient)))
  mr._draw_lane_lines()
  outer_a, ego_a, edge_color = calls[0][0].a, calls[1][0].a, calls[4][0]
  assert ego_a > outer_a
  # Road edges use muted coral rather than pure stop/brake alarm red.
  assert edge_color.g > 50 and edge_color.r > edge_color.g

  mr._path.projected_points = poly
  for status, expected in [
    (UIStatus.DISENGAGED, model_renderer.DISENGAGED_PATH_GRADIENT),
    (UIStatus.OVERRIDE, model_renderer.OVERRIDE_PATH_GRADIENT),
  ]:
    calls.clear()
    monkeypatch.setattr(model_renderer.ui_state, 'status', status, raising=False)
    mr._draw_path()
    assert calls[-1][1] is expected

  monkeypatch.setattr(hud_renderer.gui_app, 'font', lambda *a: rl.Font())
  monkeypatch.setattr(hud_renderer, 'measure_text_cached', lambda *a: SimpleNamespace(x=40, y=40))
  borders = []
  monkeypatch.setattr(hud_renderer.rl, 'draw_rectangle_rounded', lambda *a: None)
  monkeypatch.setattr(hud_renderer.rl, 'draw_rectangle_rounded_lines_ex', lambda *a: borders.append(a[-1]))
  monkeypatch.setattr(hud_renderer.rl, 'draw_text_ex', lambda *a: None)
  hud = hud_renderer.HudRenderer()
  hud.is_cruise_set = True
  hud.set_speed = 65
  for status, expected in [
    (UIStatus.ENGAGED, hud_renderer.COLORS.BORDER_ENGAGED),
    (UIStatus.OVERRIDE, hud_renderer.COLORS.BORDER_OVERRIDE),
    (UIStatus.DISENGAGED, hud_renderer.COLORS.BORDER_TRANSLUCENT),
  ]:
    borders.clear()
    monkeypatch.setattr(hud_renderer.ui_state, 'status', status, raising=False)
    hud._draw_set_speed(rl.Rectangle(0, 0, 2160, 1080))
    assert borders[-1] == expected
  assert hud_renderer.COLORS.OVERRIDE != hud_renderer.COLORS.DISENGAGED


def test_unified_borders_dm_override_alert_borders_speed_shadow_blinker_and_saturation(monkeypatch, tmp_path):
  import raylib_nb as rl
  from openpilot.selfdrive.ui.onroad import (
    alert_renderer,
    augmented_road_view,
    driver_state,
    hud_renderer,
    model_renderer,
  )
  from openpilot.selfdrive.ui.ui_state import UIStatus

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')

  # 1. Unified outer border colors (green engaged, cyan/blue override, neutral charcoal disengaged)
  bc = augmented_road_view.BORDER_COLORS
  assert bc[UIStatus.ENGAGED].g > bc[UIStatus.ENGAGED].r
  assert bc[UIStatus.OVERRIDE].b > bc[UIStatus.OVERRIDE].r
  assert max(bc[UIStatus.DISENGAGED].r, bc[UIStatus.DISENGAGED].g, bc[UIStatus.DISENGAGED].b) < 48

  # 2. DriverStateRenderer arc switches to cyan/blue on OVERRIDE
  monkeypatch.setattr(driver_state.gui_app, 'texture', lambda *a, **kw: rl.Texture())
  monkeypatch.setattr(driver_state.rl, 'draw_circle', lambda *a: None)
  monkeypatch.setattr(driver_state.rl, 'draw_texture_v', lambda *a: None)
  monkeypatch.setattr(driver_state.rl, 'draw_spline_linear', lambda *a: None)
  dm = driver_state.DriverStateRenderer()
  monkeypatch.setattr(driver_state.ui_state, 'status', UIStatus.OVERRIDE, raising=False)
  dm._render(rl.Rectangle(0, 0, 2160, 1080))
  assert (dm.arc_color.r, dm.arc_color.g, dm.arc_color.b) == (dm.override_color.r, dm.override_color.g, dm.override_color.b)

  # 3. AlertRenderer draws a border on non-full alerts
  border_calls = []
  monkeypatch.setattr(alert_renderer.gui_app, 'font', lambda *a: rl.Font())
  monkeypatch.setattr(alert_renderer.rl, 'draw_rectangle_rounded', lambda *a: None)
  monkeypatch.setattr(alert_renderer.rl, 'draw_rectangle_rounded_lines_ex', lambda *a: border_calls.append(a[-1]))
  ar = alert_renderer.AlertRenderer()
  ar._draw_background(rl.Rectangle(40, 800, 2080, 200),
                      alert_renderer.Alert(size=alert_renderer.AlertSize.small, status=alert_renderer.AlertStatus.normal))
  assert border_calls == [alert_renderer.ALERT_BORDER_COLORS[alert_renderer.AlertStatus.normal]]

  # 4. HudRenderer draws drop shadow before white speed & unit text
  text_colors = []
  monkeypatch.setattr(hud_renderer.gui_app, 'font', lambda *a: rl.Font())
  monkeypatch.setattr(hud_renderer, 'measure_text_cached', lambda *a: SimpleNamespace(x=40, y=40))
  monkeypatch.setattr(hud_renderer.rl, 'draw_text_ex', lambda *a: text_colors.append(a[-1]))
  hud = hud_renderer.HudRenderer()
  hud.speed = 65
  hud._draw_current_speed(rl.Rectangle(0, 0, 2160, 1080))
  assert text_colors == [
    hud_renderer.COLORS.TEXT_SHADOW,
    hud_renderer.COLORS.WHITE,
    hud_renderer.COLORS.TEXT_SHADOW,
    hud_renderer.COLORS.WHITE_TRANSLUCENT,
  ]

  # 5. Blinker lane-line highlight & steering torque saturation cue
  mr = model_renderer.ModelRenderer()
  mr._rect = rl.Rectangle(0, 0, 2160, 1080)
  poly = np.array([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=np.float32)
  for ll in mr._lane_lines:
    ll.projected_points = poly
  mr._lane_line_probs = np.array([1.0, 1.0, 1.0, 1.0], dtype=np.float32)
  mr._road_edge_stds = np.array([1.0, 1.0], dtype=np.float32)

  class SubMaster(dict):
    alive = {'carState': True, 'controlsState': True}
    recv_frame = {'carState': 10, 'controlsState': 10}

  sm = SubMaster(
    carState=SimpleNamespace(leftBlinker=True, rightBlinker=False),
    controlsState=SimpleNamespace(lateralControlState=SimpleNamespace(
      which=lambda: 'torqueState',
      torqueState=SimpleNamespace(saturated=True),
    )),
  )
  monkeypatch.setattr(model_renderer.ui_state, 'sm', sm, raising=False)
  monkeypatch.setattr(model_renderer.ui_state, 'status', UIStatus.ENGAGED, raising=False)
  monkeypatch.setattr(model_renderer.ui_state, '_started_frame', 0, raising=False)

  line_colors = []
  gradients = []
  monkeypatch.setattr(model_renderer, 'draw_polygon',
                      lambda r, pts, color=None, gradient=None: line_colors.append(color) if color else gradients.append(gradient))
  mr._draw_lane_lines()
  assert line_colors[1].b > line_colors[1].r and line_colors[1].r < 120  # left ego line highlighted cyan
  assert (line_colors[2].r, line_colors[2].g, line_colors[2].b) == (255, 255, 255)  # right ego line stays white

  mr._path.projected_points = poly
  for _ in range(15):
    mr._draw_path()
  assert gradients[-1] is model_renderer.SATURATED_PATH_GRADIENT
