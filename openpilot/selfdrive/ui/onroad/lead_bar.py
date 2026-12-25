import numpy as np
import raylib_nb as rl

from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.polygon import draw_polygon

STOP_SPEED = 1.0  # m/s, planned speed that counts as stopping
STOP_APPEAR_DISTANCE = (6.0, 65.0)  # m
STOP_LEAD_MARGIN = 15.0  # m, a lead this close past the stop is what it's stopping for
STOP_MAX_LATERAL_OFFSET = 3.5  # m, suppress false stop bars on sharp low-speed turns
STOP_FADE_NEAR = 4.0  # m, start close-range fade-out
STOP_FADE_MIN = 1.5  # m, fully faded out right under the hood
LANE_EDGES = (-1.8, 1.8)  # m, fallback 3.6 m lane width when lane lines are weak
LANE_LINE_PROB = 0.5


def hysteresis(x: float, state: bool, on: float, off: float) -> bool:
  return x > on or (state and x > off)


def get_planned_stop_distance(model) -> float | None:
  vx = np.asarray(model.velocity.x, dtype=np.float32)
  px = np.asarray(model.position.x, dtype=np.float32)
  if not vx.size or len(vx) != len(px):
    return None
  stopped = np.flatnonzero(vx < STOP_SPEED)
  if not stopped.size:
    return None
  i = int(stopped[0])
  stop_d = 0.0 if i == 0 else float(np.interp(STOP_SPEED, vx[[i, i - 1]], px[[i, i - 1]]))
  py = getattr(model.position, "y", None)
  if py is not None and len(py) == len(px) and len(px) > 0:
    lateral_offset = abs(float(np.interp(stop_d, px, np.asarray(py, dtype=np.float32))))
    if lateral_offset > STOP_MAX_LATERAL_OFFSET:
      return None
  return stop_d


def blend_rgb(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
  t = float(np.clip(t, 0.0, 1.0))
  return (
    round(a[0] + (b[0] - a[0]) * t),
    round(a[1] + (b[1] - a[1]) * t),
    round(a[2] + (b[2] - a[2]) * t),
  )


class LeadBar:
  def __init__(self):
    self.bar = np.empty((0, 2), dtype=np.float32)
    self.d_filter = FirstOrderFilter(0.0, 0.2, 1 / gui_app.target_fps, initialized=False)
    self.y_filter = FirstOrderFilter(0.0, 0.2, 1 / gui_app.target_fps, initialized=False)
    self.fade_filter = FirstOrderFilter(0.0, 0.1, 1 / gui_app.target_fps)
    self.brake_filter = FirstOrderFilter(0.0, 0.2, 1 / gui_app.target_fps)

  def project(self, transform, lane, height, d_rel, y_rel, max_length=12.0,
              edges: tuple[float, float] = (-0.9, 0.9)):
    # Follow the road behind the lead, with a screen-space thickness limit.
    x = np.array([d_rel, d_rel - min(6.0, 0.25 * d_rel)])
    y = np.interp(x, lane[:, 0], lane[:, 1]) - np.interp(d_rel, lane[:, 0], lane[:, 1]) - y_rel
    z = np.interp(x, lane[:, 0], lane[:, 2]) + height
    corners = np.vstack((np.column_stack((x, y + edges[0], z)), np.column_stack((x, y + edges[1], z))[::-1]))
    pts = transform @ corners.T
    if not np.isfinite(pts).all() or np.any(pts[2] <= 1e-6):
      return np.empty((0, 2), dtype=np.float32)
    bar = (pts[:2] / pts[2]).T
    far, near = bar[[0, 3]], bar[[1, 2]]
    length = np.linalg.norm(near.mean(axis=0) - far.mean(axis=0))
    if length <= 1e-6:
      return np.empty((0, 2), dtype=np.float32)
    bar[[1, 2]] = far + (near - far) * np.clip(length, max_length / 4, max_length) / length
    return bar.astype(np.float32)

  def draw(self, rect, offset=(0., 0.), color: tuple[int, int, int] | None = None):
    if not len(self.bar) or self.fade_filter.x < 1e-3:
      return
    points = self.bar + np.asarray(offset, dtype=np.float32)
    alpha = self.fade_filter.x
    rgb = blend_rgb((255, 255, 255), (255, 85, 65), self.brake_filter.x) if color is None else color
    draw_polygon(rect, points + [0., rect.height / 120], rl.Color(0, 0, 0, int(255 * .3 * alpha)))
    draw_polygon(rect, points, rl.Color(rgb[0], rgb[1], rgb[2], int(255 * alpha)))


class StopBar(LeadBar):
  """Road-projected stop bar for e2e planned stops (e.g. red lights / stop signs)."""

  AMBER_RGB = (255, 190, 0)
  RED_RGB = (255, 58, 48)

  def __init__(self):
    super().__init__()
    self.d = 0.0
    self.planned_d: float | None = None
    self.visible = False
    self._planning = False
    self._planning_filter = FirstOrderFilter(0.0, 0.3, 1 / gui_app.target_fps)
    self._behind_lead = False
    self._behind_lead_filter = FirstOrderFilter(0.0, 0.3, 1 / gui_app.target_fps)
    self.edges = [FirstOrderFilter(y, 0.2, 1 / gui_app.target_fps, initialized=False) for y in LANE_EDGES]
    self.certainty_filter = FirstOrderFilter(0.0, 0.2, 1 / gui_app.target_fps)

  def update(self, model, model_updated: bool, v_ego: float, lead_distances: list[float],
             e2e_braking: bool = False) -> bool:
    self.d = max(self.d - v_ego / gui_app.target_fps, 0.0)
    if model_updated:
      self.planned_d = get_planned_stop_distance(model)
      if self.planned_d is not None:
        self.d = self.d + 0.3 * (self.planned_d - self.d) if self.visible else self.planned_d

    self._planning = hysteresis(self._planning_filter.update(float(self.planned_d is not None)), self._planning, 0.6, 0.2)
    behind_lead = any(d < self.d + STOP_LEAD_MARGIN for d in lead_distances)
    self._behind_lead = hysteresis(self._behind_lead_filter.update(float(behind_lead)), self._behind_lead, 0.6, 0.1)
    appear = STOP_APPEAR_DISTANCE[0] < self.d < STOP_APPEAR_DISTANCE[1]
    self.visible = self._planning and not self._behind_lead and (self.visible or appear)

    persistence = float(np.clip((self._planning_filter.x - 0.25) / 0.5, 0.0, 1.0))
    std_factor = 1.0
    px = getattr(model.position, "x", None)
    x_std_arr = getattr(model.position, "xStd", None)
    if px is not None and x_std_arr is not None and len(x_std_arr) == len(px) and len(px) > 0:
      x_std = float(np.interp(self.d, np.asarray(px, dtype=np.float32), np.asarray(x_std_arr, dtype=np.float32)))
      std_factor = float(np.clip(1.0 - max(0.0, x_std - 2.0) / 8.0, 0.35, 1.0))
    commitment = 1.0 if e2e_braking else 0.45
    self.certainty_filter.update(min(commitment, persistence * std_factor))
    return self.visible

  def draw(self, rect, offset=(0., 0.), color: tuple[int, int, int] | None = None):
    if not len(self.bar) or self.fade_filter.x < 1e-3:
      return
    near_fade = 1.0 if self.d >= STOP_FADE_NEAR else float(np.clip((self.d - STOP_FADE_MIN) / (STOP_FADE_NEAR - STOP_FADE_MIN), 0.0, 1.0))
    alpha = self.fade_filter.x * near_fade
    if alpha < 1e-3:
      return
    points = self.bar + np.asarray(offset, dtype=np.float32)
    rgb = blend_rgb(self.AMBER_RGB, self.RED_RGB, self.certainty_filter.x) if color is None else color
    trim = np.array([[0., -2.5], [0., 2.5], [0., 2.5], [0., -2.5]], dtype=np.float32) * (rect.height / 1080.0)
    draw_polygon(rect, points + [0., rect.height / 110], rl.Color(0, 0, 0, int(255 * 0.45 * alpha)))
    draw_polygon(rect, points + trim, rl.Color(255, 255, 255, int(210 * alpha)))
    draw_polygon(rect, points, rl.Color(rgb[0], rgb[1], rgb[2], int(255 * alpha)))
