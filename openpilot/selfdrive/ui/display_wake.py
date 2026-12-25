from dataclasses import dataclass


DISPLAY_TIMEOUT = 60
OFFROAD_DISPLAY_TIMEOUT = 90
NIGHT_DISPLAY_TIMEOUT = 15


@dataclass
class DisplayWakePolicy:
  deadline: float = -1.0
  ignition: bool = False
  started: bool = False
  enabled: bool = False
  stopping: bool = False
  alert: tuple | None = None
  offroad_alerts: set[str] | None = None
  timed_out: bool = False

  def reset(self, now: float, timeout: int) -> None:
    self.deadline = now + timeout

  def update(self, now: float, timeout: int, *, ignition: bool, started: bool, enabled: bool | None,
             alert: tuple | None, touch: bool,
             offroad_alerts: set[str] | None, pc: bool,
             dark: bool = False, stopping: bool = False) -> tuple[bool, bool]:
    touch_reset = touch or ignition != self.ignition or started != self.started or self.deadline < 0
    offroad_alert_reset = False
    event_wake = False

    self.ignition = ignition
    self.started = started

    if started:
      if alert is not None or alert != self.alert:
        event_wake = True
      self.alert = alert
      if enabled is not None:
        if enabled != self.enabled and not dark:
          event_wake = True
        self.enabled = enabled
      if stopping:
        event_wake = True
      self.stopping = stopping
    else:
      self.alert = None
      self.enabled = False
      self.stopping = False
      if offroad_alerts is not None:
        if self.offroad_alerts is not None and offroad_alerts - self.offroad_alerts:
          offroad_alert_reset = True
        self.offroad_alerts = offroad_alerts

    if touch_reset or offroad_alert_reset:
      self.reset(now, timeout)
    elif event_wake:
      event_timeout = NIGHT_DISPLAY_TIMEOUT if (dark and started) else timeout
      self.deadline = max(self.deadline, now + event_timeout)

    timed_out = now > self.deadline
    timeout_edge = timed_out and not self.timed_out
    self.timed_out = timed_out
    return pc or not timed_out, timeout_edge
