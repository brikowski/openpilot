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
  assert len(draws) == 2
  assert len(draws[-1][0]) == 4 and np.isfinite(draws[-1][0]).all()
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
