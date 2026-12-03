#!/usr/bin/env python3
"""Decode and cache grid-aligned signals for exploratory route attribution.

    from extract import load
    d = load("<private-route-id>")     # first call decodes; later calls hit the cache
    mph = d["vego"] * 2.23694

The cache follows source paths and contents; metadata-only File Provider updates do not invalidate it.
It is for exploration only; validate_log reads source logs independently. Continuous
state signals are interpolated onto carControl time; received CAN uses independently timestamped
verified updates with zero-order hold and sample age. EPS torque remains raw counts, wheel-speed
spread is m/s. can_long_accel has unqualified scale and reference frame on this Odyssey;
keep it diagnostic rather than substituting it for net aEgo.
Published planner/model commands, reported actuator commands, and pedal/override/fault
flags are held from their publication times.
consumed_atarget/consumed_should_stop match the exact
plan named by same-cycle controlsState; missing references remain NaN.
"""
import argparse
import hashlib
import os
import sys
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tuning_metrics import consumed_plan, hold_last

from private_paths import rlog_root
from openpilot.tools.lib.logreader import LogReader

# BUMP THIS whenever the extracted signal set or resampling semantics change, or a stale cache will silently answer a
# question with the wrong columns. It is part of the cache key, so old caches are simply ignored.
SCHEMA = 16
CACHE = os.environ.get("EXTRACT_CACHE", "/tmp/comma_extract_cache")
ODYSSEY_PT_DBC = "acura_rdx_2020_can_generated"   # MUST track validate_log.py
ACC_CONTROL_ADDR = 0x1DF

# capnp enums cannot go in an allow_pickle=False npz, so they are cached as their raw ints and
# these map them back. Keep in sync with log.capnp if it ever gains a source/personality.
PLAN_SOURCE = {0: "cruise", 1: "lead0", 2: "lead1", 3: "lead2", 4: "e2e"}
PERSONALITY = {0: "aggressive", 1: "standard", 2: "relaxed"}
LEAD_FIELDS = ("present", "drel", "vrel", "vlead", "prob", "radar")
RECEIVED_SIGNALS = {
  "computer_braking": ("VSA_STATUS", "COMPUTER_BRAKING"),
  "user_brake": ("VSA_STATUS", "USER_BRAKE"),
  "engine_torque": ("GAS_PEDAL_2", "ENGINE_TORQUE_ESTIMATE"),
  "engine_torque_request": ("GAS_PEDAL_2", "ENGINE_TORQUE_REQUEST"),
  "rpm": ("POWERTRAIN_DATA", "ENGINE_RPM"),
  "gear": ("GEARBOX_AUTO", "TRANS_TARGET_GEAR"),
  "shift_activity": ("GEARBOX_AUTO", "TRANS_SHIFT_ACTIVITY"),
  "eps_motor_torque": ("STEER_MOTOR_TORQUE", "MOTOR_TORQUE"),
  "eps_output_disabled": ("STEER_MOTOR_TORQUE", "OUTPUT_DISABLED"),
  "eps_config_valid": ("STEER_MOTOR_TORQUE", "CONFIG_VALID"),
  "eps_control_active": ("STEER_STATUS", "STEER_CONTROL_ACTIVE"),
  "can_long_accel": ("KINEMATICS", "LONG_ACCEL"),
  **{f"wheel_{s.lower()}": ("WHEEL_SPEEDS", f"WHEEL_SPEED_{s}") for s in ("FL", "FR", "RL", "RR")},
}


def select_lead_field(plan_source, lead_one, lead_two):
  """Select the lead used by the published lead MPC plan, or NaN for non-lead plans."""
  source = np.asarray(plan_source)
  one = np.asarray(lead_one, dtype=float)
  two = np.asarray(lead_two, dtype=float)
  return np.where(source == 1, one, np.where(source == 2, two, np.nan))


def plan_to_control(grid, plan_t, values):
  """Hold published decisions without using a message before its recorded timestamp."""
  grid, plan_t = np.asarray(grid, dtype=float), np.asarray(plan_t, dtype=float)
  held = hold_last(grid, plan_t, np.asarray(values, dtype=float))
  if len(plan_t):
    held[grid < plan_t[0]] = np.nan
  return held


def _enum(held):
  """A zero-order-held enum column as ints, with absent streams as -1 rather than a NaN cast."""
  return np.where(np.isnan(held), -1, held).astype(int)


def _segments(route):
  root = rlog_root()
  segs = sorted((s for s in os.listdir(root) if route in s and os.path.isfile(os.path.join(root, s, "rlog.zst"))),
                key=lambda s: int(s.rsplit("--", 1)[-1]))
  if not segs:
    raise SystemExit(f"no local segments matching '{route}' under {root}\n" +
                     f"pull it first: .venv/bin/python .agents/pull_logs.py --route {route}")
  full = {s.rsplit("--", 1)[0] for s in segs}
  if len(full) != 1:
    raise SystemExit(f"'{route}' matches {len(full)} routes: {sorted(full)}")
  return full.pop(), [os.path.join(root, s, "rlog.zst") for s in segs]


def _source_signature(paths):
  sources = []
  for path in paths:
    with open(path, 'rb') as logfile:
      digest = hashlib.file_digest(logfile, 'sha256').hexdigest()
    sources.append((path, digest))
  return np.asarray(sources, dtype=str)


def _decode(paths):
  from opendbc.can.parser import CANParser
  sent = CANParser(ODYSSEY_PT_DBC, [("ACC_CONTROL", 0)], 1)
  recv = CANParser(ODYSSEY_PT_DBC, [(name, 0) for name in sorted({v[0] for v in RECEIVED_SIGNALS.values()})], 1)
  cc = {k: [] for k in ("t", "accel", "active", "pitch", "pid", "lat_active", "lat_torque")}
  cs = {k: [] for k in ("t", "vego", "aego", "gas_pressed", "brake_pressed", "vcruise",
                        "steer_angle", "steer_rate", "steering_torque", "steering_pressed",
                        "steer_fault_temp", "steer_fault_perm")}
  co = {k: [] for k in ("t", "accel", "gas_output", "brake_output", "torque", "torque_output_can")}
  ctl = {k: [] for k in ("t", "lat_active", "saturated", "actual_lat_accel", "desired_lat_accel", "plan_reference")}
  lp = {k: [] for k in ("t", "atarget", "accel_boost", "source", "allow_throttle", "has_lead", "should_stop")}
  sc = {k: [] for k in ("t", "gas", "accel", "brake_request")}
  rx = {k: {"t": [], "value": []} for k in RECEIVED_SIGNALS}
  rs = {k: [] for k in ("t", *(f"one_{field}" for field in LEAD_FIELDS),
                        *(f"two_{field}" for field in LEAD_FIELDS))}
  md = {k: [] for k in ("t", "e2e_accel", "e2e_should_stop", "des_curvature", "gas_press_prob")}
  ss = {k: [] for k in ("t", "experimental", "enabled", "personality")}

  for m in LogReader(paths):
    w = m.which()
    t = m.logMonoTime / 1e9
    if w == "carControl":
      a = m.carControl.actuators
      o = m.carControl.orientationNED
      cc["t"].append(t)
      cc["accel"].append(a.accel)
      cc["active"].append(float(m.carControl.longActive))
      cc["pitch"].append(o[1] if len(o) == 3 else 0.0)
      cc["pid"].append(float(str(a.longControlState) == "pid"))
      cc["lat_active"].append(float(m.carControl.latActive))
      cc["lat_torque"].append(a.torque)
    elif w == "carState":
      s = m.carState
      cs["t"].append(t)
      cs["vego"].append(s.vEgo)
      cs["aego"].append(s.aEgo)
      cs["gas_pressed"].append(float(s.gasPressed))
      cs["brake_pressed"].append(float(s.brakePressed))
      cs["vcruise"].append(s.vCruise)          # km/h, and 0 on cruiseState for Bosch+OP long
      cs["steer_angle"].append(s.steeringAngleDeg)
      cs["steer_rate"].append(s.steeringRateDeg)
      cs["steering_torque"].append(s.steeringTorque)
      cs["steering_pressed"].append(float(s.steeringPressed))
      cs["steer_fault_temp"].append(float(s.steerFaultTemporary))
      cs["steer_fault_perm"].append(float(s.steerFaultPermanent))
    elif w == "carOutput":
      a = m.carOutput.actuatorsOutput
      # carOutput.actuatorsOutput describes the actuator output. Learner state is not part of the
      # upstream CarOutput schema and is not reconstructed here; use raw sendcan for wire commands.
      co["t"].append(t)
      co["accel"].append(a.accel)
      co["gas_output"].append(a.gas)
      co["brake_output"].append(a.brake)
      co["torque"].append(a.torque)
      co["torque_output_can"].append(a.torqueOutputCan)
    elif w == "controlsState":
      ctl["plan_reference"].append(m.controlsState.longitudinalPlanMonoTime / 1e9)
      state = m.controlsState.lateralControlState
      ctl["t"].append(t)
      ctl["lat_active"].append(float(state.torqueState.active) if state.which() == "torqueState" else np.nan)
      ctl["saturated"].append(float(state.torqueState.saturated) if state.which() == "torqueState" else np.nan)
      ctl["actual_lat_accel"].append(float(state.torqueState.actualLateralAccel) if state.which() == "torqueState" else np.nan)
      ctl["desired_lat_accel"].append(float(state.torqueState.desiredLateralAccel) if state.which() == "torqueState" else np.nan)
    elif w == "longitudinalPlan":
      p = m.longitudinalPlan
      lp["t"].append(t)
      lp["atarget"].append(p.aTarget)
      lp["accel_boost"].append(p.deprecated.accelBoost)
      # Which candidate in longitudinal_planner won this frame. `cruise` while decelerating with no
      # lead means the a_cruise branch was clamped - see allow_throttle below.
      lp["source"].append(float(p.longitudinalPlanSource.raw))
      lp["allow_throttle"].append(float(p.allowThrottle))
      lp["has_lead"].append(float(p.hasLead))
      lp["should_stop"].append(float(p.shouldStop))
    elif w == "radarState":
      r = m.radarState
      rs["t"].append(t)
      for name, lead in (("one", r.leadOne), ("two", r.leadTwo)):
        for field, capnp_field in (("present", "present"), ("drel", "dRel"), ("vrel", "vRel"),
                                    ("vlead", "vLead"), ("prob", "modelProb"), ("radar", "radar")):
          rs[f"{name}_{field}"].append(float(getattr(lead, capnp_field)))
    elif w == "modelV2":
      a = m.modelV2.action
      md["t"].append(t)
      md["e2e_accel"].append(float(a.desiredAcceleration))
      md["e2e_should_stop"].append(float(a.shouldStop))
      md["des_curvature"].append(float(a.desiredCurvature))
      # Index 1 with a 1.0 fallback reproduces longitudinal_planner exactly; any other index is a
      # different prediction horizon and will not match the allow_throttle the planner acted on.
      g = m.modelV2.meta.disengagePredictions.gasPressProbs
      md["gas_press_prob"].append(float(g[1]) if len(g) > 1 else 1.0)
    elif w == "selfdriveState":
      s = m.selfdriveState
      ss["t"].append(t)
      # Historical flag only; the current planner no longer uses this switch.
      ss["experimental"].append(float(s.deprecated.experimentalMode))
      ss["enabled"].append(float(s.enabled))
      ss["personality"].append(float(s.personality.raw))
    elif w == "sendcan":
      # Stock radar sends no Alpha Long ACC_CONTROL. Do not tick that parser on unrelated
      # steering/HUD frames: its missing-message warnings obscure radar-mode analysis.
      frames = [(c.address, c.dat, c.src) for c in m.sendcan if c.address == ACC_CONTROL_ADDR and c.src == 1]
      if frames and ACC_CONTROL_ADDR in sent.update([(m.logMonoTime, frames)]):
        v = sent.vl["ACC_CONTROL"]
        sc["t"].append(t)
        sc["gas"].append(float(v["GAS_COMMAND"]))
        sc["accel"].append(float(v["ACCEL_COMMAND"]))
        sc["brake_request"].append(float(v["BRAKE_REQUEST"]))
    elif w == "can":
      recv.update([(m.logMonoTime, [(c.address, c.dat, c.src) for c in m.can])])
      for key, (name, signal) in RECEIVED_SIGNALS.items():
        stamp = recv.ts_nanos[name][signal] / 1e9
        if stamp > 0 and (not rx[key]["t"] or stamp > rx[key]["t"][-1]):
          rx[key]["t"].append(stamp)
          rx[key]["value"].append(float(recv.vl[name][signal]))
  return cc, cs, co, ctl, lp, sc, rx, rs, md, ss


def _build(route):
  full, paths = _segments(route)
  cc, cs, co, ctl, lp, sc, rx, rs, md, ss = _decode(paths)
  if len(cc["t"]) < 100:
    raise SystemExit(f"{full}: only {len(cc['t'])} carControl frames - not a usable route")

  t0 = cc["t"][0]
  grid = np.asarray(cc["t"]) - t0
  out = {"route": full, "t0": t0, "t": grid}

  def lin(src, key):
    if not len(src["t"]):
      return np.full(len(grid), np.nan)
    return np.interp(grid, np.asarray(src["t"]) - t0, np.asarray(src[key], dtype=float))

  def zoh(src, key):
    if not len(src["t"]):
      return np.full(len(grid), np.nan)
    return plan_to_control(grid, np.asarray(src["t"]) - t0, src[key])

  # CarController input - the car-port boundary. See AGENTS.md.
  out["request"] = np.asarray(cc["accel"], dtype=float)
  out["active"] = np.asarray(cc["active"], dtype=float) > 0.5
  out["pid"] = (np.asarray(cc["pid"], dtype=float) > 0.5) & out["active"]
  out["lat_active"] = np.asarray(cc["lat_active"], dtype=float) > 0.5
  out["lat_request_torque"] = np.asarray(cc["lat_torque"], dtype=float)
  out["pitch"] = np.asarray(cc["pitch"], dtype=float)
  for k in ("vego", "aego", "steer_angle", "steer_rate", "steering_torque"):
    out[k] = lin(cs, k)
  # Cruise setpoints are discrete published commands, including driver button changes.
  out["vcruise"] = zoh(cs, "vcruise")
  for k in ("gas_pressed", "brake_pressed", "steering_pressed", "steer_fault_temp", "steer_fault_perm"):
    out[k] = zoh(cs, k) > 0.5
  out["wire"] = zoh(co, "accel")
  out["gas_output"] = zoh(co, "gas_output")
  out["brake_output"] = zoh(co, "brake_output")
  out["lat_output_torque"] = zoh(co, "torque")
  out["lat_output_torque_can"] = zoh(co, "torque_output_can")
  out["lat_state_active"] = zoh(ctl, "lat_active") > 0.5
  out["lat_saturated"] = zoh(ctl, "saturated") > 0.5
  out["actual_lat_accel"] = lin(ctl, "actual_lat_accel")
  out["desired_lat_accel"] = lin(ctl, "desired_lat_accel")
  # aTarget is a published decision consumed through SubMaster, not a continuous trajectory to
  # interpolate. Linear interpolation invents planner values between messages and can conceal the
  # exact plan -> longcontrol divergence at a state-machine transition.
  out["atarget"] = plan_to_control(grid, np.asarray(lp["t"]) - t0, lp["atarget"])
  for key in ("atarget", "should_stop", "has_lead"):
    out["consumed_" + key] = consumed_plan(cc["t"], ctl["t"], ctl["plan_reference"], lp["t"], lp[key])
  out["consumed_plan_source"] = _enum(consumed_plan(cc["t"], ctl["t"], ctl["plan_reference"], lp["t"], lp["source"]))
  # Total learned boost state, not the speed/model-weighted increment applied to acceleration.
  out["accel_boost"] = plan_to_control(grid, np.asarray(lp["t"]) - t0, lp["accel_boost"])
  # Discrete CAN: zero-order hold only.
  out["gas_command"] = zoh(sc, "gas")
  out["accel_command"] = zoh(sc, "accel")
  out["brake_request"] = zoh(sc, "brake_request") > 0.5
  for key, samples in rx.items():
    out[key] = zoh(samples, "value")
    timestamps = np.asarray(samples["t"]) - t0
    out[key + "_age"] = grid - plan_to_control(grid, timestamps, timestamps)
  wheels = np.asarray([out[f"wheel_{s}"] for s in ("fl", "fr", "rl", "rr")])
  out["wheel_speed_spread"] = (np.max(wheels, axis=0) - np.min(wheels, axis=0)) / 3.6
  out["wheel_speed_spread_age"] = np.max([out[f"wheel_{s}_age"] for s in ("fl", "fr", "rl", "rr")], axis=0)

  # UPSTREAM. Same hold-vs-interpolate rule as the CAN block, for the same reason: every one of
  # these is a DECISION a service published at its own rate, and a service downstream of it acts on
  # the last message it received, not on a blend of two. Interpolating allow_throttle would invent
  # a half-off throttle gate; interpolating a lead's dRel across an appear/disappear transition
  # would invent a car closing from 0 m. So booleans, enums and lead geometry are all held.
  # Enums come back as raw ints; decode with PLAN_SOURCE / PERSONALITY. -1 means the stream was
  # absent, which is distinguishable from cruise(0) - NaN would not survive the int cast.
  out["plan_source"] = _enum(zoh(lp, "source"))
  out["personality"] = _enum(zoh(ss, "personality"))
  for k in ("allow_throttle", "has_lead", "should_stop"):
    out[k] = zoh(lp, k) > 0.5
  # Keep the historical lead_* names as leadOne aliases for existing exploratory scripts. New
  # analyses should use lead_one_*, lead_two_*, or lead_selected_* below. The planner's MPC source
  # is lead0/lead1 (raw enum 1/2); cruise and e2e plans intentionally expose no selected lead.
  for field in LEAD_FIELDS:
    out[f"lead_one_{field}"] = zoh(rs, f"one_{field}")
    out[f"lead_two_{field}"] = zoh(rs, f"two_{field}")
  out["lead_present"] = out["lead_one_present"] > 0.5
  out["lead_radar"] = out["lead_one_radar"] > 0.5
  for k in ("drel", "vrel", "vlead", "prob"):
    out["lead_" + k] = out["lead_one_" + k]
  for field in LEAD_FIELDS:
    selected = select_lead_field(out["plan_source"], out[f"lead_one_{field}"], out[f"lead_two_{field}"])
    out[f"lead_selected_{field}"] = selected
  out["e2e_should_stop"] = zoh(md, "e2e_should_stop") > 0.5
  for k in ("experimental", "enabled"):
    out[k] = zoh(ss, k) > 0.5
  for k in ("e2e_accel", "des_curvature"):
    out[k] = plan_to_control(grid, np.asarray(md["t"]) - t0, md[k])
  # Interpolated for readability; allow_throttle records the planner's actual decision.
  out["gas_press_prob"] = lin(md, "gas_press_prob")
  return out


def load(route, refresh=False):
  """Decoded, grid-aligned signals for a route. Cached on disk after the first call."""
  full, paths = _segments(route)
  sources = _source_signature(paths)
  os.makedirs(CACHE, exist_ok=True)
  path = os.path.join(CACHE, f"{full}.v{SCHEMA}.npz")
  if os.path.exists(path) and not refresh:
    with np.load(path, allow_pickle=False) as z:
      if "_sources" in z and np.array_equal(z["_sources"], sources):
        d = {k: z[k] for k in z.files if k != "_sources"}
        d["route"] = full
        d["t0"] = float(d["t0"])
        return d
  d = _build(full)
  if not np.array_equal(sources, _source_signature(_segments(full)[1])):
    raise RuntimeError(f"{full}: logs changed during extraction; retry after the transfer finishes")
  np.savez_compressed(path, _sources=sources, **{k: v for k, v in d.items() if k != "route"})
  return d


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("routes", nargs="+", help="local route IDs or unique prefixes")
  parser.add_argument("--refresh", action="store_true", help="ignore an existing cache entry")
  args = parser.parse_args(argv)
  for route in args.routes:
    d = load(route, refresh=args.refresh)
    eng = d["active"].sum() * 0.01
    print(f"{d['route']}: {len(d['t'])} frames, {d['t'][-1] / 60:.1f} min logged, " +
          f"{eng / 60:.1f} min engaged, {len(d) - 2} signals cached")


if __name__ == "__main__":
  main()
