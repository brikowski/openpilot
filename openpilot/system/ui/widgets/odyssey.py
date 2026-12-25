import math
import time

import raylib_nb as rl

from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.widgets import Widget

# Geometry in source artwork coordinates (1774x887 canvas).
BODY_WIDTH = 1774.0
BODY_HEIGHT = 887.0
WHEEL_TEX_SIZE = 320.0
WHEEL_TEX_RADIUS = 156.0
WHEEL_CENTERS_X = (423.2, 1395.9)
WHEEL_CENTER_Y = 642.3
WHEEL_RADIUS = 133.5
TIRE_CONTACT_Y = WHEEL_CENTER_Y + WHEEL_RADIUS
WHEEL_DRAW_SIZE = WHEEL_RADIUS * 2.0 * (WHEEL_TEX_SIZE / (2.0 * WHEEL_TEX_RADIUS))

ROAD_SPEED = 420.0
DASH_PERIOD = 260.0
DASH_WIDTH = 124.0
DASH_HEIGHT = 6.0

HEADLIGHT_X = 1618.0
HEADLIGHT_Y = 486.0
TAILLIGHT_X = 112.0
TAILLIGHT_Y = 490.0

# Subtle OLED-friendly dimming for long-running offroad screensaver idle.
SCREENSAVER_TINT = rl.Color(192, 198, 208, 255)


def _scale_alpha(alpha: int, dim: float) -> int:
  return max(0, min(255, round(alpha * dim)))


class OdysseyAnimation(Widget):
  def __init__(self, *, screensaver: bool = False):
    super().__init__()
    self._screensaver = screensaver
    self._body = gui_app.texture("images/odyssey_sport.png")
    self._wheel = gui_app.texture("images/odyssey_wheel.png")

  def _render(self, rect: rl.Rectangle):
    elapsed = time.monotonic()
    scale = rect.width / BODY_WIDTH
    dim = 0.72 if self._screensaver else 1.0
    tint = SCREENSAVER_TINT if self._screensaver else rl.WHITE

    distance = elapsed * ROAD_SPEED
    road_y = rect.y + (TIRE_CONTACT_Y - 1.0) * scale
    road_h = 72.0 * scale
    fade_w = rect.width * 0.18

    # 1. Road strip + scrolling lane dashes, faded smoothly into OLED black on both ends.
    road_color = rl.Color(16, 19, 25, _scale_alpha(255, dim))
    dash_color = rl.Color(118, 126, 138, _scale_alpha(210, dim))
    rl.draw_rectangle_rec(rl.Rectangle(rect.x, road_y, rect.width, road_h), road_color)
    rl.draw_rectangle_rec(rl.Rectangle(rect.x, road_y, rect.width, max(1.0, 2.0 * scale)),
                          rl.Color(44, 50, 60, _scale_alpha(200, dim)))

    rl.begin_scissor_mode(int(rect.x), int(road_y), math.ceil(rect.width), math.ceil(road_h))
    dash_y = road_y + 40.0 * scale
    for i in range(math.ceil(BODY_WIDTH / DASH_PERIOD) + 1):
      dx = rect.x + (i * DASH_PERIOD - distance % DASH_PERIOD) * scale
      rl.draw_rectangle_rounded(rl.Rectangle(dx, dash_y, DASH_WIDTH * scale, DASH_HEIGHT * scale),
                                0.5, 6, dash_color)
    rl.end_scissor_mode()

    # Smooth horizontal edge fade into pure black so dashes never pop in/out.
    clear = rl.Color(0, 0, 0, 0)
    rl.draw_rectangle_gradient_h(int(rect.x), int(road_y) - 1, math.ceil(fade_w), math.ceil(road_h) + 2, rl.BLACK, clear)
    rl.draw_rectangle_gradient_h(int(rect.x + rect.width - fade_w), int(road_y) - 1, math.ceil(fade_w) + 1,
                                 math.ceil(road_h) + 2, clear, rl.BLACK)

    # 2. Underbody shadow + tire contact patches grounding the vehicle onto the road.
    shadow_y = road_y + 2.0 * scale
    rl.draw_rectangle_rounded(
      rl.Rectangle(rect.x + 150.0 * scale, shadow_y - 8.0 * scale, 1490.0 * scale, 22.0 * scale),
      1.0, 12, rl.Color(0, 0, 0, _scale_alpha(155, dim)),
    )
    for wx in WHEEL_CENTERS_X:
      cx = rect.x + wx * scale
      rl.draw_rectangle_rounded(
        rl.Rectangle(cx - 108.0 * scale, shadow_y - 3.0 * scale, 216.0 * scale, 12.0 * scale),
        1.0, 8, rl.Color(0, 0, 0, _scale_alpha(230, dim)),
      )

    # 3. Subtle dark-mode lighting: warm-white headlight beam + soft red taillight glow.
    body_bob = (math.sin(elapsed * 5.2) * 1.4 + math.sin(elapsed * 2.3) * 0.6) * scale
    car_y = rect.y + body_bob

    head_x = rect.x + HEADLIGHT_X * scale
    head_y = car_y + HEADLIGHT_Y * scale
    rl.draw_circle_gradient(rl.Vector2(head_x + 48.0 * scale, head_y + 10.0 * scale), 125.0 * scale,
                            rl.Color(230, 240, 255, _scale_alpha(38, dim)), rl.Color(230, 240, 255, 0))
    rl.draw_circle_gradient(rl.Vector2(head_x, head_y), 48.0 * scale,
                            rl.Color(248, 250, 255, _scale_alpha(64, dim)), rl.Color(248, 250, 255, 0))

    tail_x = rect.x + TAILLIGHT_X * scale
    tail_y = car_y + TAILLIGHT_Y * scale
    rl.draw_circle_gradient(rl.Vector2(tail_x, tail_y), 86.0 * scale,
                            rl.Color(235, 36, 36, _scale_alpha(68, dim)), rl.Color(235, 36, 36, 0))

    # 4. Stationary wheel-well backing, brake rotors & calipers (planted on the road).
    wheel_cy = rect.y + WHEEL_CENTER_Y * scale
    wheel_draw = WHEEL_DRAW_SIZE * scale
    angle = math.degrees(distance / WHEEL_RADIUS) % 360.0
    wheel_src = rl.Rectangle(0, 0, self._wheel.width, self._wheel.height)
    wheel_origin = rl.Vector2(wheel_draw / 2.0, wheel_draw / 2.0)

    for idx, wx in enumerate(WHEEL_CENTERS_X):
      cx = rect.x + wx * scale
      # Dark inner wheel-well backing & metallic rotor disc stay stationary while spokes rotate.
      rl.draw_circle(int(round(cx)), int(round(wheel_cy)), WHEEL_RADIUS * 0.96 * scale,
                     rl.Color(10, 11, 14, 255))
      rl.draw_circle(int(round(cx)), int(round(wheel_cy)), WHEEL_RADIUS * 0.56 * scale,
                     rl.Color(62, 66, 74, _scale_alpha(230, dim)))
      rl.draw_circle(int(round(cx)), int(round(wheel_cy)), WHEEL_RADIUS * 0.34 * scale,
                     rl.Color(34, 37, 42, _scale_alpha(240, dim)))
      cal_x = cx + (WHEEL_RADIUS * 0.30 if idx == 0 else -WHEEL_RADIUS * 0.50) * scale
      rl.draw_rectangle_rounded(
        rl.Rectangle(cal_x, wheel_cy - WHEEL_RADIUS * 0.24 * scale,
                     WHEEL_RADIUS * 0.22 * scale, WHEEL_RADIUS * 0.48 * scale),
        0.35, 6, rl.Color(86, 92, 102, _scale_alpha(240, dim)),
      )

      # 5. Planted rotating Sport wheel (constant Y; rolls clockwise at exact road speed).
      dst = rl.Rectangle(cx, wheel_cy, wheel_draw, wheel_draw)
      rl.draw_texture_pro(self._wheel, wheel_src, dst, wheel_origin, angle, tint)

    # 6. Sprung white 2023 Odyssey body drawn on top so fender arches glide over the planted tires.
    car_dst = rl.Rectangle(rect.x, car_y, rect.width, self._body.height * scale)
    car_src = rl.Rectangle(0, 0, self._body.width, self._body.height)
    rl.draw_texture_pro(self._body, car_src, car_dst, rl.Vector2(0, 0), 0.0, tint)
