import raylib_nb as rl

from openpilot.selfdrive.ui.layouts.settings.alpha_longitudinal import alpha_longitudinal_dialog, set_alpha_longitudinal_enabled
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.button import Button, ButtonStyle


class LongitudinalModeButton(Button):
  def __init__(self):
    super().__init__(lambda: tr("Alpha") if ui_state.alpha_long_enabled else tr("Radar"), self._toggle, font_size=40,
                     button_style=ButtonStyle.PRIMARY)
    self.set_visible(self._available)

  @staticmethod
  def _available():
    return (ui_state.is_offroad() and not ui_state.ignition and not ui_state.is_release and
            ui_state.CP is not None and ui_state.CP.alphaLongitudinalAvailable)

  def _apply(self, enabled: bool):
    # Recheck after confirmation: ignition may have turned on while the dialog was open.
    if self._available():
      set_alpha_longitudinal_enabled(ui_state.params, enabled)
      ui_state.update_params()

  def _toggle(self):
    if not self._available():
      return
    if ui_state.params.get_bool("AlphaLongitudinalEnabled"):
      self._apply(False)
    else:
      def confirmed(result):
        if result == DialogResult.CONFIRM:
          self._apply(True)

      gui_app.push_widget(alpha_longitudinal_dialog(confirmed))

  def _render(self, rect: rl.Rectangle):
    if ui_state.alpha_long_enabled:
      fill = rl.Color(44, 108, 80, 255) if self.is_pressed else rl.Color(34, 86, 64, 255)
      border = rl.Color(110, 214, 162, 140)
      dot = rl.Color(128, 216, 166, 255)
    else:
      fill = rl.Color(62, 69, 82, 255) if self.is_pressed else rl.Color(46, 51, 60, 255)
      border = rl.Color(255, 255, 255, 55)
      dot = rl.Color(175, 185, 195, 255)

    rl.draw_rectangle_rounded(rect, 0.3, 10, fill)
    rl.draw_rectangle_rounded_lines_ex(rect, 0.3, 10, 2, border)
    rl.draw_circle(int(rect.x + 28), int(rect.y + rect.height / 2), 7, dot)
    self._label.render(rl.Rectangle(rect.x + 22, rect.y, max(0.0, rect.width - 22), rect.height))
