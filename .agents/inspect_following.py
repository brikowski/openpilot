#!/usr/bin/env python3
"""Inspect command-fidelity failures in locally cached full-rate Odyssey rlogs.

Unlike the aggregate ledger check, this prints the individual intervals and compares both possible
"requested acceleration" signals:

* ``carControl.actuators.accel`` is the command actually passed into ``CarController.update``.
* ``longitudinalPlan.aTarget`` is an upstream planner output that still passes through longcontrol.

Longitudinal coverage counts verified bus-1 ACC_CONTROL updates, not steering-only publications.

That distinction matters when deciding whether a deviation belongs to the car port.
"""
import argparse
import os

import numpy as np

from private_paths import rlog_root
from openpilot.tools.lib.logreader import LogReader
from opendbc.can.parser import CANParser

from tuning_metrics import consumed_plan, hold_last
from validate_log import (
  FOLLOW_MIN_VEGO, ODYSSEY_PT_DBC, SIGN_DISAGREE_REQUEST, _local_segment_names, _rate, _series,
)


def _local_reader(route):
  segments = _local_segment_names(route)
  if not segments:
    raise SystemExit(f"no local segments matching {route!r} under {rlog_root()}")
  return LogReader([os.path.join(rlog_root(), name, "rlog.zst") for name in segments])


def _runs(mask):
  padded = np.pad(mask.astype(np.int8), (1, 1))
  edges = np.diff(padded)
  return zip(np.where(edges == 1)[0], np.where(edges == -1)[0], strict=True)


def inspect(route):
  msgs = list(_local_reader(route))
  t_cc, cc_accel = _series(msgs, "carControl", lambda m: m.carControl.actuators.accel)
  _, active_raw = _series(msgs, "carControl", lambda m: float(m.carControl.longActive))
  _, pitch = _series(msgs, "carControl",
                     lambda m: m.carControl.orientationNED[1] if len(m.carControl.orientationNED) == 3 else 0.0)
  t_lp, plan_accel = _series(msgs, "longitudinalPlan", lambda m: m.longitudinalPlan.aTarget)
  t_ctl, plan_reference = _series(msgs, "controlsState", lambda m: m.controlsState.longitudinalPlanMonoTime / 1e9)
  t_cs, vego_raw = _series(msgs, "carState", lambda m: m.carState.vEgo)
  _, aego_raw = _series(msgs, "carState", lambda m: m.carState.aEgo)
  _, brake_raw = _series(msgs, "carState", lambda m: float(m.carState.brakePressed))

  cp = CANParser(ODYSSEY_PT_DBC, [("ACC_CONTROL", 0)], 1)
  t_can, brake_request, wire_accel = [], [], []
  for msg in msgs:
    if msg.which() != "sendcan":
      continue
    frames = [(can.address, can.dat, can.src) for can in msg.sendcan if can.address == 0x1DF and can.src == 1]
    if frames and 0x1DF in cp.update([(msg.logMonoTime, frames)]):
      t_can.append(msg.logMonoTime / 1e9)
      brake_request.append(float(cp.vl["ACC_CONTROL"]["BRAKE_REQUEST"]))
      wire_accel.append(float(cp.vl["ACC_CONTROL"]["ACCEL_COMMAND"]))

  t_can = np.asarray(t_can)
  if _rate(t_can) < 20.0:
    raise SystemExit("ACC_CONTROL is not full-rate; event inspection would be misleading")

  def linear(t, values):
    return np.interp(t_cc, t, np.asarray(values, dtype=float))

  # Publication can precede consumption; controlsState names the controller's actual input.
  plan = consumed_plan(t_cc, t_ctl, plan_reference, t_lp, plan_accel)
  vego = linear(t_cs, vego_raw)
  aego = linear(t_cs, aego_raw)
  brake_pressed = hold_last(t_cc, t_cs, brake_raw) > 0.5
  br = hold_last(t_cc, t_can, brake_request) > 0.5
  wire = hold_last(t_cc, t_can, wire_accel)
  active = (active_raw > 0.5) & (vego > FOLLOW_MIN_VEGO) & ~brake_pressed
  brake_domain = active & br

  print(f"\n=== {route} ===")
  print(f"carControl { _rate(t_cc):.1f} Hz, longitudinalPlan {_rate(t_lp):.1f} Hz, ACC_CONTROL {_rate(t_can):.1f} Hz")
  matched = active & np.isfinite(plan)
  rms = float(np.sqrt(np.mean((cc_accel[matched] - plan[matched]) ** 2))) if matched.any() else np.nan
  print(f"Consumed-plan references: {matched.sum()}/{active.sum()} active cycles; carControl - plan RMS {rms:.4f} m/s^2")
  for label, requested in (("carControl", cc_accel), ("plan", plan)):
    err = wire - requested
    valid = np.isfinite(requested)
    domain = brake_domain & valid
    disagree = domain & (requested > SIGN_DISAGREE_REQUEST)
    rms = float(np.sqrt(np.mean(err[domain] ** 2))) if domain.any() else np.nan
    mean = float(np.mean(err[domain])) if domain.any() else np.nan
    fraction = float(np.mean(disagree[active & valid])) if np.any(active & valid) else np.nan
    print(f"{label:>10}: brake RMS {rms:.4f}, " +
          f"mean {mean:+.4f}, sign-disagree {fraction*100:.2f}%, " +
          f"worst {np.min(err[disagree]) if disagree.any() else 0.0:+.3f}")

  # Rank contiguous intervals by their most-negative deviation from the actual CarController input.
  # This shows whether a headline aggregate comes from sustained behavior or one transition.
  disagreement = brake_domain & (cc_accel > SIGN_DISAGREE_REQUEST)
  active_edges = np.where(np.diff(active.astype(np.int8), prepend=0) == 1)[0]
  intervals = []
  for start, end in _runs(disagreement):
    err = wire[start:end] - cc_accel[start:end]
    intervals.append((float(np.min(err)), start, end))

  print("\nWorst BRAKE_REQUEST intervals while CarController input asks acceleration:")
  for worst, start, end in sorted(intervals)[:12]:
    sl = slice(start, end)
    recent_engages = active_edges[active_edges <= start]
    engaged_for = t_cc[start] - t_cc[recent_engages[-1]] if len(recent_engages) else float("nan")
    pre = slice(max(0, start - int(round(2.0 * _rate(t_cc)))), start)
    finite_plan = plan[sl][np.isfinite(plan[sl])]
    plan_range = f"{finite_plan.min():+.2f}..{finite_plan.max():+.2f}" if len(finite_plan) else "unresolved"
    print(f"  t={t_cc[start]-t_cc[0]:8.2f}s  duration={t_cc[end-1]-t_cc[start]:5.2f}s  " +
          f"engaged_for={engaged_for:6.1f}s  v={np.mean(vego[sl])*2.237:5.1f} mph  " +
          f"pitch={np.mean(pitch[sl]):+.4f} rad  " +
          f"CC={np.min(cc_accel[sl]):+.2f}..{np.max(cc_accel[sl]):+.2f}  " +
          f"plan={plan_range}  " +
          f"wire={np.min(wire[sl]):+.2f}..{np.max(wire[sl]):+.2f}  " +
          f"aEgo={np.min(aego[sl]):+.2f}..{np.max(aego[sl]):+.2f}  worst={worst:+.2f}  " +
          f"prior2s(CC/wire/aEgo)={np.min(cc_accel[pre]):+.2f}/" +
          f"{np.min(wire[pre]):+.2f}/{np.min(aego[pre]):+.2f}")


def main():
  parser = argparse.ArgumentParser()
  parser.add_argument("routes", nargs="+")
  args = parser.parse_args()
  for route in args.routes:
    inspect(route)


if __name__ == "__main__":
  main()
