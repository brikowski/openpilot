import colorsys
import numpy as np
import raylib_nb as rl
from dataclasses import dataclass, field
from openpilot.cereal import log
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.selfdrive.ui.onroad.lead_bar import LANE_EDGES, LANE_LINE_PROB, LeadBar, StopBar
from openpilot.selfdrive.controls.radard import RADAR_TO_CAMERA
from openpilot.selfdrive.locationd.calibrationd import HEIGHT_INIT
from openpilot.selfdrive.ui.ui_state import UIStatus, ui_state
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.polygon import draw_polygon, Gradient
from openpilot.system.ui.widgets import Widget

CLIP_MARGIN = 500
MIN_DRAW_DISTANCE = 10.0
MAX_DRAW_DISTANCE = 100.0

STOCK_PATH_GRADIENT = Gradient(
  start=(0.0, 1.0),
  end=(0.0, 0.0),
  colors=[rl.Color(13, 248, 122, 102), rl.Color(114, 255, 92, 89), rl.Color(114, 255, 92, 0)],
  stops=[0.0, 0.5, 1.0],
)

OVERRIDE_PATH_GRADIENT = Gradient(
  start=(0.0, 1.0),
  end=(0.0, 0.0),
  colors=[rl.Color(56, 172, 255, 130), rl.Color(96, 200, 255, 96), rl.Color(96, 200, 255, 0)],
  stops=[0.0, 0.5, 1.0],
)

DISENGAGED_PATH_GRADIENT = Gradient(
  start=(0.0, 1.0),
  end=(0.0, 0.0),
  colors=[rl.Color(205, 215, 225, 92), rl.Color(190, 200, 212, 64), rl.Color(190, 200, 212, 0)],
  stops=[0.0, 0.5, 1.0],
)

SATURATED_PATH_GRADIENT = Gradient(
  start=(0.0, 1.0),
  end=(0.0, 0.0),
  colors=[rl.Color(255, 178, 46, 145), rl.Color(255, 140, 36, 108), rl.Color(255, 140, 36, 0)],
  stops=[0.0, 0.5, 1.0],
)


@dataclass
class ModelPoints:
  raw_points: np.ndarray = field(default_factory=lambda: np.empty((0, 3), dtype=np.float32))
  projected_points: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.float32))


class ModelRenderer(Widget):
  LANE_LINE_WIDTHS = (0.020, 0.036, 0.036, 0.020)
  ROAD_EDGE_WIDTH = 0.025

  def __init__(self):
    super().__init__()
    self._lane_line_probs = np.zeros(4, dtype=np.float32)
    self._road_edge_stds = np.zeros(2, dtype=np.float32)
    self._lead_vehicles = [LeadBar(), LeadBar()]
    self._stop_bar = StopBar()
    self._sat_filter = FirstOrderFilter(0.0, 0.25, 1 / max(gui_app.target_fps, 1))
    self._path_offset_z = HEIGHT_INIT[0]

    # Initialize ModelPoints objects
    self._path = ModelPoints()
    self._lane_lines = [ModelPoints() for _ in range(4)]
    self._road_edges = [ModelPoints() for _ in range(2)]
    self._acceleration_x = np.empty((0,), dtype=np.float32)

    # Transform matrix (3x3 for car space to screen space)
    self._car_space_transform = np.zeros((3, 3), dtype=np.float32)
    self._transform_dirty = True
    self._clip_region = rl.Rectangle(0, 0, 0, 0)

    self._path_gradient = Gradient(
      start=(0.0, 1.0),  # Bottom of path
      end=(0.0, 0.0),  # Top of path
      colors=[],
      stops=[],
    )

  def set_transform(self, transform: np.ndarray):
    self._car_space_transform = transform.astype(np.float32)
    self._transform_dirty = True

  def _draw_offset(self) -> np.ndarray:
    return np.zeros(2, dtype=np.float32)

  def _render(self, rect: rl.Rectangle):
    sm = ui_state.sm

    # Check if data is up-to-date
    if not ui_state.received_since_started("extrinsicsCalibration") or not ui_state.received_since_started("modelV2"):
      return

    # Set up clipping region
    self._clip_region = rl.Rectangle(
      rect.x - CLIP_MARGIN, rect.y - CLIP_MARGIN, rect.width + 2 * CLIP_MARGIN, rect.height + 2 * CLIP_MARGIN
    )

    # Update state
    extrinsics_calibration = sm['extrinsicsCalibration']
    self._path_offset_z = extrinsics_calibration.height[0] if extrinsics_calibration.height else HEIGHT_INIT[0]

    model = sm['modelV2']
    radar_state = sm['radarState'] if sm.valid['radarState'] else None
    lead_one = radar_state.leadOne if radar_state else None
    render_lead_indicator = ui_state.has_longitudinal_control and radar_state is not None

    # Update model data when needed
    model_updated = sm.updated['modelV2']
    if model_updated or sm.updated['radarState'] or self._transform_dirty:
      if model_updated:
        self._update_raw_points(model)

      path_x_array = self._path.raw_points[:, 0]
      if path_x_array.size == 0:
        return

      self._update_model(lead_one, path_x_array)
      self._transform_dirty = False

    # Draw elements
    self._draw_lane_lines()
    self._draw_path()

    if render_lead_indicator and radar_state:
      self._update_leads(radar_state, self._path.raw_points[:, 0])
      self._update_stop_bar(sm, radar_state, model_updated)
      self._draw_lead_indicator()
    else:
      self._lead_vehicles = [LeadBar(), LeadBar()]
      self._stop_bar = StopBar()

  def _update_raw_points(self, model):
    """Update raw 3D points from model data"""
    self._path.raw_points = np.array([model.position.x, model.position.y, model.position.z], dtype=np.float32).T

    for i, lane_line in enumerate(model.laneLines):
      self._lane_lines[i].raw_points = np.array([lane_line.x, lane_line.y, lane_line.z], dtype=np.float32).T

    for i, road_edge in enumerate(model.roadEdges):
      self._road_edges[i].raw_points = np.array([road_edge.x, road_edge.y, road_edge.z], dtype=np.float32).T

    self._lane_line_probs = np.array(model.laneLineProbs, dtype=np.float32)
    self._road_edge_stds = np.array(model.roadEdgeStds, dtype=np.float32)
    self._acceleration_x = np.array(model.acceleration.x, dtype=np.float32)

  def _update_leads(self, radar_state, path_x_array):
    sm = ui_state.sm
    alive = getattr(sm, 'alive', {})
    recv_frame = getattr(sm, 'recv_frame', {})
    lp_ok = alive.get('longitudinalPlan', False) and recv_frame.get('longitudinalPlan', 0) > ui_state._started_frame
    cs_ok = alive.get('carState', False) and recv_frame.get('carState', 0) > ui_state._started_frame
    v_ego = float(sm['carState'].vEgo) if cs_ok else 0.0
    a_target = float(sm['longitudinalPlan'].aTarget) if lp_ok else 0.0

    for i, (lead, data) in enumerate(zip(self._lead_vehicles, (radar_state.leadOne, radar_state.leadTwo), strict=True)):
      visible = data.present and 0 < data.dRel < MAX_DRAW_DISTANCE and len(path_x_array) > 0
      if not visible or abs(data.yRel - lead.y_filter.x) > 3.0:
        lead.d_filter.initialized = lead.y_filter.initialized = False
      lead.fade_filter.update(.8 if visible else 0.)
      braking_for_stopped_lead = (i == 0 and visible and v_ego > 1.0 and (v_ego + data.vRel) < 2.5 and a_target < -0.4)
      lead.brake_filter.update(1.0 if braking_for_stopped_lead else 0.0)
      if visible:
        lead.bar = lead.project(self._car_space_transform, self._path.raw_points, self._path_offset_z,
                                lead.d_filter.update(data.dRel + RADAR_TO_CAMERA), lead.y_filter.update(data.yRel),
                                max_length=12 * self._rect.height / 240)

  def _update_stop_bar(self, sm, radar_state, model_updated: bool):
    lane = self._path.raw_points
    alive = getattr(sm, 'alive', {})
    recv_frame = getattr(sm, 'recv_frame', {})
    v_ego = float(sm['carState'].vEgo) if alive.get('carState', False) else 0.0
    lp_ok = alive.get('longitudinalPlan', False) and recv_frame.get('longitudinalPlan', 0) > ui_state._started_frame
    e2e_braking = False
    if lp_ok:
      lp = sm['longitudinalPlan']
      e2e_braking = (lp.longitudinalPlanSource == log.LongitudinalPlan.LongitudinalPlanSource.e2e and
                     (lp.aTarget < -0.25 or lp.shouldStop))

    lead_distances = [d.dRel + RADAR_TO_CAMERA for d in (radar_state.leadOne, radar_state.leadTwo) if d.present]
    planning_stop = self._stop_bar.update(sm['modelV2'], model_updated, v_ego, lead_distances, e2e_braking=e2e_braking)
    d_stop = self._stop_bar.d + RADAR_TO_CAMERA
    visible = planning_stop and d_stop < MAX_DRAW_DISTANCE and len(lane) > 0
    self._stop_bar.fade_filter.update(0.95 if visible else 0.0)
    if visible:
      path_y = np.interp(d_stop, lane[:, 0], lane[:, 1])
      edges = []
      for f, ll, prob, default in zip(self._stop_bar.edges, self._lane_lines[1:3], self._lane_line_probs[1:3], LANE_EDGES, strict=True):
        line = ll.raw_points
        y = float(np.interp(d_stop, line[:, 0], line[:, 1]) - path_y) if prob > LANE_LINE_PROB and len(line) else default
        edges.append(f.update(y))
      self._stop_bar.bar = self._stop_bar.project(self._car_space_transform, lane, self._path_offset_z,
                                                  d_stop, 0.0, max_length=18 * self._rect.height / 240,
                                                  edges=(edges[0], edges[1]))

  def _update_model(self, lead, path_x_array):
    """Update model visualization data based on model message"""
    max_distance = np.clip(path_x_array[-1], MIN_DRAW_DISTANCE, MAX_DRAW_DISTANCE)
    max_idx = self._get_path_length_idx(self._lane_lines[0].raw_points[:, 0], max_distance)

    # Update lane lines using raw points
    for i, lane_line in enumerate(self._lane_lines):
      lane_line.projected_points = self._map_line_to_polygon(
        lane_line.raw_points, self.LANE_LINE_WIDTHS[i] * self._lane_line_probs[i], 0.0, max_idx, max_distance
      )

    # Update road edges using raw points
    for road_edge in self._road_edges:
      road_edge.projected_points = self._map_line_to_polygon(road_edge.raw_points, self.ROAD_EDGE_WIDTH, 0.0, max_idx, max_distance)

    # Update path using raw points
    if lead and lead.present:
      lead_d = lead.dRel * 2.0
      max_distance = np.clip(lead_d - min(lead_d * 0.35, 10.0), 0.0, max_distance)

    max_idx = self._get_path_length_idx(path_x_array, max_distance)
    self._path.projected_points = self._map_line_to_polygon(
      self._path.raw_points, 0.9, self._path_offset_z, max_idx, max_distance, allow_invert=False
    )

    self._update_path_gradient()

  def _update_path_gradient(self):
    if not ui_state.has_longitudinal_control:
      return

    path_pts = self._path.projected_points + self._draw_offset()
    max_len = min(len(path_pts) // 2, len(self._acceleration_x))

    segment_colors = []
    gradient_stops = []

    i = 0
    while i < max_len:
      # Some points (screen space) are out of frame (rect space)
      track_y = path_pts[i][1]
      if track_y < self._rect.y or track_y > (self._rect.y + self._rect.height):
        i += 1
        continue

      # Calculate color based on acceleration (0 is bottom, 1 is top)
      lin_grad_point = 1 - (track_y - self._rect.y) / self._rect.height

      # speed up: 120, slow down: 0
      path_hue = np.clip(60 + self._acceleration_x[i] * 35, 0, 120)

      saturation = min(abs(self._acceleration_x[i] * 1.5), 1)
      lightness = np.interp(saturation, [0.0, 1.0], [0.95, 0.62])
      alpha = np.interp(lin_grad_point, [0.75 / 2.0, 0.75], [0.5, 0.0])

      # Use HSL to RGB conversion
      color = self._hsla_to_color(path_hue / 360.0, saturation, lightness, alpha)

      gradient_stops.append(lin_grad_point)
      segment_colors.append(color)

      # Skip a point, unless next is last
      i += 1 + (1 if (i + 2) < max_len else 0)

    # Store the gradient in the path object
    self._path_gradient = Gradient(
      start=(0.0, 1.0),  # Bottom of path
      end=(0.0, 0.0),  # Top of path
      colors=segment_colors,
      stops=gradient_stops,
    )

  def _is_steering_saturated(self) -> bool:
    sm = getattr(ui_state, "sm", None)
    if sm is None:
      return False
    alive = getattr(sm, "alive", {})
    recv_frame = getattr(sm, "recv_frame", {})
    if not alive.get("controlsState", False) or recv_frame.get("controlsState", 0) <= getattr(ui_state, "_started_frame", 0):
      return False
    lac = getattr(sm["controlsState"], "lateralControlState", None)
    if lac is None or not hasattr(lac, "which"):
      return False
    which = lac.which()
    return bool(getattr(getattr(lac, which, None), "saturated", False))

  def _draw_lane_lines(self):
    """Draw lane lines and road edges"""
    status = getattr(ui_state, "status", UIStatus.ENGAGED)
    sm = getattr(ui_state, "sm", None)
    left_blinker = False
    right_blinker = False
    if sm is not None and status in (UIStatus.ENGAGED, UIStatus.OVERRIDE) and getattr(sm, "alive", {}).get("carState", False):
      cs = sm["carState"]
      left_blinker = bool(getattr(cs, "leftBlinker", False))
      right_blinker = bool(getattr(cs, "rightBlinker", False))

    for i, lane_line in enumerate(self._lane_lines):
      if lane_line.projected_points.size == 0:
        continue

      prob = self._lane_line_probs[i]
      alpha = np.clip(prob, 0.0, 0.85) if i in (1, 2) else np.clip(prob * 0.65, 0.0, 0.45)
      if (i == 1 and left_blinker) or (i == 2 and right_blinker):
        color = rl.Color(91, 198, 255, int(max(alpha, 0.85) * 255))
      else:
        color = rl.Color(255, 255, 255, int(alpha * 255))
      draw_polygon(self._rect, lane_line.projected_points, color)

    for i, road_edge in enumerate(self._road_edges):
      if road_edge.projected_points.size == 0:
        continue

      alpha = np.clip(1.0 - self._road_edge_stds[i], 0.0, 1.0)
      color = rl.Color(235, 130, 75, int(alpha * 0.65 * 255))
      draw_polygon(self._rect, road_edge.projected_points, color)

  def _draw_path(self):
    if not self._path.projected_points.size:
      return

    status = getattr(ui_state, "status", UIStatus.ENGAGED)
    if status == UIStatus.ENGAGED:
      self._sat_filter.update(1.0 if self._is_steering_saturated() else 0.0)
    else:
      self._sat_filter.x = 0.0

    if status == UIStatus.DISENGAGED:
      draw_polygon(self._rect, self._path.projected_points, gradient=DISENGAGED_PATH_GRADIENT)
    elif status == UIStatus.OVERRIDE:
      draw_polygon(self._rect, self._path.projected_points, gradient=OVERRIDE_PATH_GRADIENT)
    elif self._sat_filter.x > 0.35:
      draw_polygon(self._rect, self._path.projected_points, gradient=SATURATED_PATH_GRADIENT)
    elif not ui_state.has_longitudinal_control:
      draw_polygon(self._rect, self._path.projected_points, gradient=STOCK_PATH_GRADIENT)
    elif len(self._path_gradient.colors) > 1:
      draw_polygon(self._rect, self._path.projected_points, gradient=self._path_gradient)
    else:
      draw_polygon(self._rect, self._path.projected_points, rl.Color(255, 255, 255, 30))

  def _draw_lead_indicator(self):
    for lead in self._lead_vehicles:
      lead.draw(self._rect, self._draw_offset())
    self._stop_bar.draw(self._rect, self._draw_offset())

  @staticmethod
  def _get_path_length_idx(pos_x_array: np.ndarray, path_distance: float) -> int:
    """Get the index corresponding to the given path distance"""
    if len(pos_x_array) == 0:
      return 0
    indices = np.where(pos_x_array <= path_distance)[0]
    return indices[-1] if indices.size > 0 else 0

  def _map_line_to_polygon(self, line: np.ndarray, y_off: float, z_off: float, max_idx: int, max_distance: float, allow_invert: bool = True) -> np.ndarray:
    """Convert 3D line to 2D polygon for rendering."""
    if line.shape[0] == 0:
      return np.empty((0, 2), dtype=np.float32)

    # Slice points and filter non-negative x-coordinates
    points = line[:max_idx + 1]

    # Interpolate around max_idx so path end is smooth (max_distance is always >= p0.x)
    if 0 < max_idx < line.shape[0] - 1:
      p0 = line[max_idx]
      p1 = line[max_idx + 1]
      x0, x1 = p0[0], p1[0]
      interp_y = np.interp(max_distance, [x0, x1], [p0[1], p1[1]])
      interp_z = np.interp(max_distance, [x0, x1], [p0[2], p1[2]])
      interp_point = np.array([max_distance, interp_y, interp_z], dtype=points.dtype)
      points = np.concatenate((points, interp_point[None, :]), axis=0)

    points = points[points[:, 0] >= 0]
    if points.shape[0] == 0:
      return np.empty((0, 2), dtype=np.float32)

    N = points.shape[0]
    # Generate left and right 3D points in one array using broadcasting
    offsets = np.array([[0, -y_off, z_off], [0, y_off, z_off]], dtype=np.float32)
    points_3d = points[None, :, :] + offsets[:, None, :]  # Shape: 2xNx3
    points_3d = points_3d.reshape(2 * N, 3)  # Shape: (2*N)x3

    # Transform all points to projected space in one operation
    proj = self._car_space_transform @ points_3d.T  # Shape: 3x(2*N)
    proj = proj.reshape(3, 2, N)
    left_proj = proj[:, 0, :]
    right_proj = proj[:, 1, :]

    # Filter points where z is sufficiently large
    valid_proj = (np.abs(left_proj[2]) >= 1e-6) & (np.abs(right_proj[2]) >= 1e-6)
    if not np.any(valid_proj):
      return np.empty((0, 2), dtype=np.float32)

    # Compute screen coordinates
    left_screen = left_proj[:2, valid_proj] / left_proj[2, valid_proj][None, :]
    right_screen = right_proj[:2, valid_proj] / right_proj[2, valid_proj][None, :]

    # Define clip region bounds
    clip = self._clip_region
    x_min, x_max = clip.x, clip.x + clip.width
    y_min, y_max = clip.y, clip.y + clip.height

    # Filter points within clip region
    left_in_clip = (
      (left_screen[0] >= x_min) & (left_screen[0] <= x_max) &
      (left_screen[1] >= y_min) & (left_screen[1] <= y_max)
    )
    right_in_clip = (
      (right_screen[0] >= x_min) & (right_screen[0] <= x_max) &
      (right_screen[1] >= y_min) & (right_screen[1] <= y_max)
    )
    both_in_clip = left_in_clip & right_in_clip

    if not np.any(both_in_clip):
      return np.empty((0, 2), dtype=np.float32)

    # Select valid and clipped points
    left_screen = left_screen[:, both_in_clip]
    right_screen = right_screen[:, both_in_clip]

    # Handle Y-coordinate inversion on hills
    if not allow_invert and left_screen.shape[1] > 1:
      y = left_screen[1, :]  # y-coordinates
      keep = y == np.minimum.accumulate(y)
      if not np.any(keep):
        return np.empty((0, 2), dtype=np.float32)
      left_screen = left_screen[:, keep]
      right_screen = right_screen[:, keep]

    return np.vstack((left_screen.T, right_screen[:, ::-1].T)).astype(np.float32)

  @staticmethod
  def _hsla_to_color(h, s, l, a):
    rgb = colorsys.hls_to_rgb(h, l, s)
    return rl.Color(
      int(rgb[0] * 255),
      int(rgb[1] * 255),
      int(rgb[2] * 255),
      int(a * 255)
    )
