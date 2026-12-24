#!/usr/bin/env python3
"""Validate a full-rate route and update the Odyssey evidence ledger.

Usage: ``uv run python .agents/validate_log.py <route> [description]``. Local route IDs use
private rlogs pulled from the device; qlog-rate data is detected and rate-sensitive metrics are
suppressed. The JSONL ledger is authoritative and this tool never edits tune-evidence.md.
"""
import argparse
import functools
import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from opendbc.car import ACCELERATION_DUE_TO_GRAVITY, DT_CTRL
from openpilot.tools.lib.logreader import LogReader
from private_paths import evidence_path, evidence_root, rlog_root
# Same reason: read the interface accel rails from the live params, not a copied number.
from opendbc.car.fw_query_definitions import StdQueries
from opendbc.car.honda.values import CarControllerParams as HondaParams, FW_QUERY_CONFIG as HondaFwQueries

# CUSTOM TOOLING: keep behavior-changing array math independent from route I/O and ledger policy,
# so synthetic traces can prove each metric both passes and fails before it grades a road drive.
from tuning_metrics import (
  active_zero_gas_metrics,
  brake_episode_metrics,
  brake_release_hold_metrics,
  causal_lpf as _causal_lpf,
  command_transition_metrics,
  consumed_plan,
  pedal_intervention_metrics,
  cruise_input_metrics,
  descent_hold_metrics,
  gas_reentry_pulse_metrics,
  uphill_negative_gas_tracking_metrics,
  uphill_near_zero_gas_step_metrics,
  uphill_tracking_bin_metrics,
  gas_release_band_metrics,
  hold_last as _hold_last,
  level_positive_response_metrics,
  mild_negative_brake_release_events,
  negative_live_gas_bridge_metrics,
  negative_request_gas_metrics,
  max_edges_in_window as _max_edges_in_window,
  physical_edges as _physical_edges,
  sample_rate as _rate,
  shadow_windfactor_metrics,
  sign_disagreement_metrics,
  steering_direct_metrics,
  steering_forwarding_metrics,
  stop_lurch_metrics,
  under_set_speed_metrics,
  windowed_jerk,
)

LEDGER_JSONL = evidence_path("log-validation-ledger.jsonl")
LEDGER_MD = evidence_path("log-validation-ledger.md")
ODYSSEY = "HONDA_ODYSSEY_5G_MMR"
ODYSSEY_PT_DBC = "acura_rdx_2020_can_generated"   # GEARBOX_AUTO/TRANS_TARGET_GEAR on bus 1
STEERING_CONTROL = 0xE4
ODYSSEY_STOCK_RADAR_MIN_STEER_SPEED = 70.0 / 3.6
ODYSSEY_STOCK_LKA_MAX = 2560

# These are immutable source artifacts, not values inferred from the local checkout.  Recording the
# parent gitlink and the selected model blob makes a route reproducible after a branch is rebased.
MODEL_PATHS = {
  "small": "openpilot/selfdrive/modeld/models/driving_supercombo.onnx",
  "big": "openpilot/selfdrive/modeld/models/big_driving_supercombo.onnx",
}
# Sunnypilot v2026.003 parents vendored the older tinygrad model instead of carrying the upstream
# ONNX path.  The manifest is the immutable pointer to the two model chunks in that parent tree.
# Keep this separate from MODEL_PATHS so current OpenPilot parents continue to resolve their ONNX
# blobs exactly as before.
MODEL_FALLBACK_PATHS = {
  "small": "openpilot/selfdrive/modeld/models/driving_tinygrad.pkl.chunkmanifest",
}
PROVENANCE_PARAM_KEYS = (
  "AlphaLongitudinalEnabled", "DisengageOnAccelerator", "ExperimentalMode",
  "LongitudinalPersonality", "OpenpilotEnabledToggle", "UpdaterTargetBranch",
)

# ---- thresholds (grounded in the converged baselines recorded in tune-evidence.md) ----
# Convergence regression guards. Baselines: track RMS ~0.22, passthrough RMS ~0.11
# on route 00000013 (tune-evidence.md "Tune status" historical notes).
TRACK_RMS_LIMIT = 0.35        # RMS(aEgo - aTarget) over active pid frames
PASSTHROUGH_RMS_LIMIT = 0.25  # RMS(wire accel - CarController input) over gas-domain frames
GASF_EFF_LO, GASF_EFF_HI = 0.05, 1.5   # effective gasfactor sane band (base 0.35-0.9 * trim)
GASF_DRIFT_LIMIT = 0.30       # within-drive drift (last10% mean - first10% mean); instability
WINDF_CLIP = 3.0              # windfactor upper clip rail (pinned = learner starved)
WINDF_FLOOR = 0.1             # lower clip rail; evaluate only at highway speed where aero matters
WINDF_FLOOR_EPS = 0.005
WINDF_FLOOR_FRAC_FLAG = 0.50  # majority of highway frames on the rail = base/learner mismatch

# Watchlist symptom thresholds. Each maps to a candidate tweak in tune-evidence.md.
OVERSHOOT_MARGIN = 0.30       # m/s^2: aEgo below command during brake recovery = overshoot
OVERSHOOT_FRAC_FLAG = 0.02    # >2% of braking frames overshooting -> Toyota future-error
CREEP_VEGO = 2.0              # m/s: below this is the hold-at-stop window
CREEP_AEGO = 0.15             # m/s^2 forward while planner asks <=0 -> creep
CREEP_MIN_FRAMES = 50         # ~0.5s at 100Hz sustained
BRAKE_ONSET_JERK = 2.0        # m/s^3: historical comparison cap; count would-be binds
JERK_SMOOTH_TAU = 0.20        # s: causal LPF before differentiating. Heavy on purpose - the
                              # command updates at 50Hz (carcontroller frame%2) but carControl
                              # logs at 100Hz, so frame-to-frame diff aliases (the artifact
                              # tune-evidence.md flagged that faked earlier "clipped live" claims).
JERK_WIN_S = 0.10             # s: differentiate over this window (central slope), not 1 frame
JERK_BIND_MIN_RUN = 5         # consecutive frames (~50ms) sustained over cap = a real bind

# --- added tuning-quality tests (session 2026-07-24) ---
# --- model-following fidelity (2026-07-29): the car port's ONE accountability ---
# controlsd passes carControl.actuators.accel into CarController.update, and the car port puts
# ACCEL_COMMAND on the wire. Everything here measures that exact boundary and nothing else - no
# aEgo, no car response, nothing the model or Honda's ECU owns. longitudinalPlan.aTarget is one
# stage upstream and is deliberately not substituted for the CarController input.
FOLLOW_GAS_RMS_LIMIT = 0.05   # RMS(ACCEL_COMMAND - carControl accel) in gas domain (measured ~0.011)
FOLLOW_BRAKE_RMS_PASSTHROUGH = 0.05  # Fresh test2 has no port-added brake authority.
FOLLOW_BRAKE_RMS_LEGACY = 0.15       # ody-op intentionally carries its historical supplement.
SIGN_DISAGREE_REQUEST = 0.02  # m/s^2 above which the controller input genuinely asks acceleration
SIGN_DISAGREE_NON_GRADE_FLAG = 0.01  # >1% sustained away from descents = unexplained domain hold
SIGN_DISAGREE_MAG_FLAG = 0.50  # m/s^2: route 34 stale-state failure was -2.04; healthy grade holds
                              # are near -0.1 and the designed hysteresis itself is 0.50.
BRAKE_TOGGLE_BURST_WINDOW_S = 10.0  # direct symptom window: route 2f's felt tapping had 18 physical
BRAKE_TOGGLE_BURST_FLAG = 4         # edges/10s; 0.50 routes measured 2-4, failed hold measured 10
FOLLOW_MIN_VEGO = 3.0         # m/s: below this the standstill hold dominates and the
                              # question is the planner's, not ours
UNDER_SET_SPEED_GAP_MIN = 0.5 * 0.44704  # m/s: diagnostic lower edge (0.5 mph below set)
UNDER_SET_SPEED_GAP_MAX = 1.5 * 0.44704  # m/s: diagnostic upper edge (1.5 mph below set)
UNDER_SET_SPEED_REQUEST_MIN = 0.05       # m/s^2: ignore near-zero request noise
UNDER_SET_SPEED_MIN_EPISODE_S = 2.0      # require a sustained hold, not a transition
LEVEL_RESPONSE_PITCH_MAX = 0.02          # rad: near-level exposure readout only
LEVEL_RESPONSE_REQUEST_MIN = 0.10        # m/s^2: material positive request for the readout
LEVEL_RESPONSE_MIN_EPISODE_S = 2.0       # require a sustained hold, not a transition
LOW_SPEED_CONFLICT_SEC_FLAG = 0.10  # positive request with BRAKE_REQUEST still live
CAN_COMMAND_PERIOD_S = 0.02   # ACC_CONTROL is emitted at 50 Hz while carControl logs at 100 Hz
LOW_SPEED_SKEW_S = CAN_COMMAND_PERIOD_S  # tolerate one complete command period at a request edge
ECON_STATUS_MAX_AGE_S = 1.0   # s: max zero-order-hold age for fresh ECON_STATUS packets
GAS_INACTIVE = -30000        # MUST track honda/hondacan.py create_acc_commands.
REENGAGE_WINDOW_S = 0.50      # route 34 leaked stale brake for 0.20s after longitudinal re-entry
REENGAGE_STALE_SEC_FLAG = 0.10
LOW_SPEED_DOMAIN_VEGO = 5.0   # m/s: region where an incorrect handoff can interfere with an
                              # engaged stop or start. Deliberately NOT FOLLOW_MIN_VEGO - that is
                              # an "is following a meaningful
                              # question" gate at 3.0, and using it here silently blinded the check
                              # to the 3-5 m/s part of the very region the bug lived in.
GAS_REENTRY_PULSE_ENTRY_MAX = 0.02  # m/s^2: diagnostic boundary for a tiny positive re-entry
GAS_REENTRY_PULSE_MAX_S = 1.0        # s: short event boundary used by the gas-pulse readout
GAS_REENTRY_PULSE_ENTRY_WINDOW_S = CAN_COMMAND_PERIOD_S
# Diagnostic exposure from the 2026-09-19 uphill gas-pulse screen; not a comfort limit.
UPHILL_GAS_STEP_SPEED_MIN = 10.0
UPHILL_GAS_STEP_PITCH_MIN = 0.02
UPHILL_GAS_STEP_PITCH_MAX = 0.06
UPHILL_GAS_STEP_REQUEST_ABS_MAX = 0.03
UPHILL_GAS_STEP_REQUEST_DELTA_MAX = 0.05
UPHILL_GAS_STEP_COMMAND_DELTA_MIN = 150.0
ACTIVE_ZERO_GAS_SHORT_S = 1.0       # s: expose short active-zero cycling; diagnostic only
ODYSSEY_GAS_BRIDGE_COMMAND = -60.0  # counts: exact command from the nested road candidate
ODYSSEY_GAS_BRIDGE_ENTRY = -0.101   # m/s^2: exact source entry bound, including float32 -0.10
NEGATIVE_REQUEST_GAS_THRESHOLD = -0.02  # m/s^2: diagnostic boundary; not a brake-domain rule
GAS_RELEASE_BAND_REQUEST_MIN = -0.20
GAS_RELEASE_BAND_REQUEST_MAX = -0.15
GAS_RELEASE_BAND_SPEED_MIN = 15.0
GAS_RELEASE_BAND_SPEED_MAX = 25.0
GAS_RELEASE_BAND_MIN_EPISODE_S = 0.6
STOP_LURCH_MIN_VEGO = 0.25     # m/s: below longcontrol's stopping threshold, standstill velocity/
                               # IMU noise can report a decel while the van is already stationary.
AEGO_JERK_RMS_FLAG = 0.35  # m/s^3: inspection threshold; physical jerk is unqualified.
DOWNHILL_PITCH = -0.012       # rad (~-0.7 deg / -1.2% grade, -0.12 m/s^2 of hill_brake): the grade
                              # breakout, where the defect concentrates (10-66 toggles/min vs 2.4 overall)
DESCENT_HOLD_MIN_S = 0.5      # gate unit (restated 2026-08-06): a hold-episode is >=0.5 s of
                              # longActive & request > 0.02 & BRAKE_REQUEST & pitch < DOWNHILL_PITCH
DOMAIN_PITCH_FILTER_TAU = 0.5  # Legacy ody-op compensated-domain model.
ODYSSEY_BRAKE_GRADE_GAIN = 0.3  # Source-matched historical brake calibration.
DOMAIN_WIND_SPEED_BP = [0.0, 13.4, 22.4, 31.3, 40.2]
DOMAIN_WIND_BRAKE_V = [0.000, 0.049, 0.136, 0.267, 0.441]
THREE_DOMAIN_ROAD_BRAKE_ENTRY = -0.30  # MUST track the current ODYSSEY_ROAD_BRAKE_ENTRY.
# These descendants retain the -0.30 fallback entry and response-qualified brake release.
# ACCEL_COMMAND translation is revision-specific; some also qualify entry from coast.
# Keep source-matched brake diagnostics enabled for each SHA.
REQUEST_BOUNDED_BRAKE_GRADE_COMMITS = {
  "6a5578d12c15", "6410ed017553", "b45dbbe7c061", "67068dfcbc88",
  "93ee3157bf10", "6d81db7b5fff", "6ed95de658e9", "aab32c0957b7", "339d23b9909b", "4bd512b7e92b", "bb5915f8d66c", "0474b3f6ca93", "5df4a11cd143",
}
MILD_CREEP_BRAKE_COMMITS = {
  "de09d811f22e", "4356682b22be", "ebc74ef659c3", "d3a549f4203a",
  "2f0623e73d37", "656df65f7f86", "74e0c83a689f", "8b7f8d14ce22", "b01b03f0460a", "164b2fdae22d",
  # These descendants retain raw road braking and mild-creep translation.
  "b3435c9b0471", "6d4b34f86ae9", "471679b1bbf5", "20d94ad68231", "ad0758964f2e", "9c7a2ed886b2", "22a330576690",
  "4fa53fdd874e", "7a656c446285", "3167c9873773",
  # Gas-feedback retention and factory-ECON descendants keep this brake translation and fallback.
  "dac4f6604220", "53b97cd6a85b", "d1c39963637d", "de10bce71bfb",
  "a0354a811793", "d51aac97c7b7", "3afb27fa1782",
  "6821a6494f28",  # stock steering restoration retains longitudinal translation
  "5c1b3df91069",  # same source tree after the upstream squash
  "809e76cdd791",  # brake-response filtering retains numeric brake translation
  "9d7186906fca",  # identical source after the upstream squash
  "cef930200e10",  # fixed steering range retains longitudinal translation
  "7a46c8cbbd58",  # qualified gas release retains brake translation and fallback
  "b67482512df5",  # gas-feedback qualification retains brake translation and fallback
  "dc8c6f148c8a",  # nonnegative gas exhaustion retains brake translation and fallback
  "60829157ffd6",  # coast observation continuity retains brake translation and fallback
  "c30238e6f540",  # calibrated gas ordering retains brake translation and fallback
  "c1b897f57d4a",  # settled handoff tolerance retains numeric brake translation
  "ba58977e0c5c",  # filtered excess release retains numeric brake translation
  # Gas/coast and steering descendants retain this translation and fallback, not domain timing.
  "bd99f2b80130", "fb79e144a7c2", "963d3a8437b2", "24057b269408", "49d8c1d8d966",
  "0573073eb45b",  # coast-retention changes domains, retaining numeric brake translation
  "27628fdcef86",  # grade calibration and qualified gas retain numeric brake translation
  "554d5ee23aa2",  # gas-memory retention keeps numeric brake translation and fallback
  "4deda8a8427e",  # added-gas withdrawal retains numeric brake translation
  "a741ce343036",  # single coast sample buffer preserves commands and forecasts
  # Later observer revisions retain this numeric brake translation and raw fallback.
  "852c47a9b867", "c91503afe54b", "e334273862e8", "3b910620868f",
  "b5a4597a01cd", "6a3be5fd57d9",
  "b6ebf89dd4ca",  # encoded handoff trend retains numeric brake translation and fallback
  "d573d25cd2d4", "90825bb62937",  # gas/coast revisions retain numeric brake translation and fallback
  "4887161dd7a2",  # shared coast eligibility preserves the same translation
  "5639f95ae502",  # pinned safety refactor preserves the Honda numeric translation
  "a3b3581fbbfb",  # settled-coast tolerance retains numeric brake translation
  "1201e4bc550a",  # coast tolerance after brake release retains numeric brake translation
  "59048440284a",  # zero-gas coast yield retains numeric brake translation
  "c9c59aba0f87",  # floor gas withdrawal retains numeric brake translation
  "74821f9f0082",  # gas floor and brake settling retains numeric brake translation
  "3e56d9caaf0f",  # coast median window and active-brake exit retains numeric brake translation
  "0aa941968e06",  # torque seed adjustment retains numeric brake translation
  "9cfe297482f7",  # simplified Odyssey gas/grade and upstream safety retain numeric brake translation
  "88f30c0ea76c",  # upstream merge retains Honda brake translation and fallback
  "b2536a54650b",  # ECON gas-feedback reset retains Honda brake translation and fallback
}
RAW_ROAD_BRAKE_COMMITS = {
  "fb4da310aabf", "9285a5a1007a", "d2f49cb5c1fa", "85312f596d7d", "fd613d8772b1", "fb32e3038311", "90362b277147",
  "15630df75391", "79eac9455954", "b648cfce1b7c", "27529eb3acb5",
} | MILD_CREEP_BRAKE_COMMITS
CREEP_BRAKE_CONTINUITY_COMMITS = {
  "fb194cf07ef1", "fc557b4ee5d2", "48f151363793", "ba7b308209e8",
  "cfe404adec77", "1b613c490a97", "9749eff86d25", "4854cdfb4a40", "e441ed11e5bc", "6dee887e0a7e",
  "0cdd66c97535", "dfff4b1170d1", "c59c156ae694", "90fb5c2faa12", "9c7a2ca3ef9f", "bc93a6b141a3",
} | REQUEST_BOUNDED_BRAKE_GRADE_COMMITS | RAW_ROAD_BRAKE_COMMITS
CREEP_BRAKE_TRANSLATION_COMMITS = {"ce98fbddd07b"} | CREEP_BRAKE_CONTINUITY_COMMITS
COAST_RESPONSE_BRAKE_ENTRY_COMMITS = {"7b4f974f9a63"} | CREEP_BRAKE_TRANSLATION_COMMITS
POST_E820_ODYSSEY_BRAKE_COMMITS = {
  "5cef5ca2ac7f", "c2d2577f46ca", "ee5895cc1d29", "4f37eb0f161b", "3ebee2f791c1",
  "9c176e58a6b0", "f17e8bed6460", "4423bf5498e7", "f5420370b975", "eb1058cd8e55", "49d96ade8881",
  "eb8173b3f661", "ee0847e57ec9", "5af078ef521b", "1890a7f9cc42",
} | COAST_RESPONSE_BRAKE_ENTRY_COMMITS
# Starting at 3ebee2f791c1, invalid pitch leaves ACCEL_COMMAND raw and resets
# the controller's pitch filter; subsequent finite samples resume from zero.
INVALID_PITCH_RESET_COMMITS = {
  "3ebee2f791c1", "9c176e58a6b0", "f17e8bed6460", "4423bf5498e7",
  "f5420370b975", "eb1058cd8e55", "49d96ade8881", "eb8173b3f661", "ee0847e57ec9", "5af078ef521b", "1890a7f9cc42",
} | COAST_RESPONSE_BRAKE_ENTRY_COMMITS
THREE_DOMAIN_ROAD_BRAKE_ENTRY_BY_COMMIT = {
  "3169fd4cc3fa": -0.30,  # deployed baseline; preserve the threshold it actually drove with
  "f453a51e0081": -0.30,  # low-speed brake-tracking arm; road-speed domain is unchanged
  "b472c9afe": -0.50,  # isolated road-speed brake-entry arm; road validation pending
  "41aaf59ee6f2": -0.50,  # same arm plus the isolated road-speed gas re-entry threshold
  "507559bc03ba": -0.50,  # tested baseline merge; Honda longitudinal source matches 41aaf59ee6f2
  "955bd74c3562": -0.50,  # radar-only child; Honda longitudinal source matches its 507559bc03ba parent
  "09a52a2bf003": -0.50,  # command-fidelity baseline; same retained three-domain thresholds
  "e86b4ba94621": -0.50,  # gas-seed ownership refactor; command domains are source-identical
  "6ff9761fc72e": -0.30,  # isolated earlier-entry arm selected from route-44 attribution
  "17e1f614d8b3": -0.30,  # lateral-only child; Honda longitudinal source matches 6ff9761fc72e
  "843b22ab0a74": -0.30,  # lateral comment only; Honda longitudinal source remains unchanged
  "2dcbb30f5a53": -0.30,  # stock-lateral restoration; Honda longitudinal source remains unchanged
  "929540bbcf79": -0.30,  # removes only the independent fresh-gas re-entry gate
  "5144f8b2fe94": -0.30,  # removes only the unproven Odyssey gasfactor calibration
  "9d6f42dd4fce": -0.30,  # adopts upstream gas mapping; command-domain selection is unchanged
  "f52c828fdf49": -0.30,  # scalar simplification preserves the same runtime domain thresholds
  "871b98a64f6e": -0.30,  # isolated asymmetric brake-onset rate limiter; domains are unchanged
  "aa8a2e60fbad": -0.30,  # comment-only descendant; runtime behavior matches 871b98a64f6e
  "0bd54951753f": -0.30,  # exact deployed comment-only descendant
  "31a1776c7bf4": -0.30,  # retires the unproven onset limiter; raw command domains are unchanged
  "825642c4218b": -0.30,  # current ody-op baseline after reverting the unproven agile arm
  "9e9eeeb25084": -0.30,  # lateral candidate; longitudinal domain selection matches the baseline
  "909b12c8e218": -0.30,  # current pinned opendbc source; command-domain behavior is unchanged
  "bee068d882d1": -0.30,  # active-zero gas candidate; brake-domain behavior is unchanged
  "c16579385f56": -0.30,  # reverts active zero; restores the retained three-domain baseline
  "409c25925c19": -0.30,  # -0.15 active-gas release; brake-domain behavior is unchanged
  "196119896d73": -0.30,  # reverts the failed -0.15 release screen; baseline restored
  "147e1d732eaa": -0.30,  # negative-live gas bridge; brake-domain behavior is unchanged
  "afc133f34": -0.30,  # bounds bridge recovery; brake-domain behavior is unchanged
  "0a81d3bd4a29": -0.30,  # uphill gas load candidate; brake-domain behavior is unchanged
  "8feab4fe7657": -0.30,  # request-bounded uphill gas load; brake-domain behavior is unchanged
  "359f3574d67f": -0.30,  # lateral-only trial; Odyssey brake-domain selection unchanged
  "69a81e7da7f": -0.30,  # removes uphill gas load; brake-domain selection unchanged
  "d50a3a4843ed": -0.30,  # request-ramped uphill gas load; brake-domain selection unchanged
  "ae81f00f905e": -0.30,  # stock-lateral restoration; longitudinal command mapping unchanged
  "bef3e9148377": -0.30,  # live Alpha handoff only; active-long command mapping unchanged
  "da430e9591b8": -0.30,  # upstream-rebased/squashed current Odyssey command mapping
  "9b4cbf40f63b": -0.30,  # 0.6 grade gain; brake-domain selection unchanged
  "899548275b8f": -0.30,  # 0.7 grade gain; brake-domain selection unchanged
  "0fbe4df19eea": -0.30,  # grade-relative brake command; raw domain selection unchanged
  "ff33e79f665a": -0.30,  # bounded uphill active-gas hold; raw brake selection unchanged
  "6915be202bb7": -0.30,  # signed positive-gas grade only; raw brake selection unchanged
  "47196b9a4a72": -0.30,  # bounded positive-gas trim only; raw brake selection unchanged
  "f697fa4c6588": -0.30,  # gas-response feedback only; brake selection unchanged
  "16f0ec75fa50": -0.30,  # cap-aware gas feedback only; brake selection unchanged
  "e82025624994": -0.30,  # response-qualified early release keeps the raw brake entry
  **dict.fromkeys(POST_E820_ODYSSEY_BRAKE_COMMITS, -0.30),
}
RAW_DOMAIN_COMMITS = {
  "f6e4f07bdc61",  # ody-op-test2 fresh brake-source reset
  "44f2987cb6ed",  # upstream stock comparison routes
  "06743dfb39cf",  # upstream opendbc pinned by the historical Sunnypilot v2026.003 vendor tree
}
THREE_DOMAIN_COMMITS = {
  "3169fd4cc3fa",  # upstream-pinned Odyssey port deployed for route 4c/4b
  "e46e9eaa6885",  # ody-op-test2 stateless coast and low-speed stop candidate
  "ece147ad7730",  # same candidate with the unproven gas handoff ramp removed
  "f453a51e0081",  # low-speed brake PID arm; source-matched domain model remains three-domain
  "b472c9afe",  # isolated -0.50 road-speed brake-entry arm
  "41aaf59ee6f2",  # same arm plus the isolated road-speed gas re-entry threshold
  "507559bc03ba",  # tested baseline merge, source-identical Honda longitudinal output
  "955bd74c3562",  # radar-only child, source-identical Honda longitudinal output
  "09a52a2bf003",  # command-fidelity baseline with low-speed PID and windfactor force removed
  "e86b4ba94621",  # per-car gas-seed ownership only; domain behavior matches 09a52a2bf003
  "6ff9761fc72e",  # isolated -0.30 entry arm; all other command-domain behavior is unchanged
  "17e1f614d8b3",  # lateral-only child; Honda longitudinal source matches 6ff9761fc72e
  "843b22ab0a74",  # lateral comment only; Honda longitudinal source remains unchanged
  "2dcbb30f5a53",  # stock-lateral restoration; Honda longitudinal source remains unchanged
  "929540bbcf79",  # removes only the independent fresh-gas re-entry gate
  "5144f8b2fe94",  # removes only the unproven Odyssey gasfactor calibration
  "9d6f42dd4fce",  # adopts upstream gas mapping; command-domain selection is unchanged
  "f52c828fdf49",  # scalar simplification preserves the same runtime domain thresholds
  "871b98a64f6e",  # isolated asymmetric brake-onset rate limiter; domains are unchanged
  "aa8a2e60fbad",  # comment-only descendant; runtime behavior matches 871b98a64f6e
  "0bd54951753f",  # exact deployed comment-only descendant
  "31a1776c7bf4",  # restores raw ACCEL_COMMAND after the bounded onset screen
  "825642c4218b",  # current ody-op baseline after reverting the unproven agile arm
  "9e9eeeb25084",  # lateral candidate; raw three-domain longitudinal output is unchanged
  "909b12c8e218",  # current pinned opendbc source; raw three-domain output is unchanged
  "bee068d882d1",  # active-zero gas candidate; raw brake-domain output is unchanged
  "c16579385f56",  # active-zero revert; raw three-domain baseline restored
  "409c25925c19",  # -0.15 active-gas release; raw brake-domain behavior is unchanged
  "196119896d73",  # release-boundary revert; raw three-domain baseline restored
  "147e1d732eaa",  # negative-live gas bridge; raw brake-domain behavior is unchanged
  "afc133f34",  # bounded bridge recovery; raw brake-domain behavior is unchanged
  "0a81d3bd4a29",  # uphill GAS_COMMAND-only candidate; raw three-domain output is unchanged
  "8feab4fe7657",  # request-bounded uphill GAS_COMMAND; raw three-domain output is unchanged
  "359f3574d67f",  # lateral-only child; raw three-domain output is unchanged
  "69a81e7da7f",  # retires uphill GAS_COMMAND load; raw three-domain output is unchanged
  "d50a3a4843ed",  # request-ramped uphill GAS_COMMAND; raw three-domain output is unchanged
  "ae81f00f905e",  # restores stock lateral authority; longitudinal domains are unchanged
  "bef3e9148377",  # adds live Alpha handoff gating; settled active-long domains are unchanged
  "da430e9591b8",  # upstream-rebased/squashed current Odyssey three-domain mapping
  "9b4cbf40f63b",  # 0.6 grade gain; raw three-domain output is unchanged
  "899548275b8f",  # 0.7 grade gain; raw three-domain output is unchanged
  "0fbe4df19eea",  # grade-relative brake command; three-domain selection is unchanged
  "ff33e79f665a",  # bounded uphill active-gas hold; raw brake selection is unchanged
  "6915be202bb7",  # signed positive-gas grade only; raw brake selection is unchanged
  "47196b9a4a72",  # bounded positive-gas trim only; raw brake selection is unchanged
  "f697fa4c6588",  # gas-response feedback only; brake selection unchanged
  "16f0ec75fa50",  # cap-aware gas feedback only; brake selection unchanged
  "e82025624994",  # response-qualified release only after an already-active brake
} | POST_E820_ODYSSEY_BRAKE_COMMITS
BRAKE_ONSET_RATE_LIMIT_COMMITS = {
  "871b98a64f6e",
  "aa8a2e60fbad",
  "0bd54951753f",
}
BRAKE_GRADE_TRANSLATION_COMMITS = ({
  "0fbe4df19eea",
  "ff33e79f665a",
  "6915be202bb7",
  "47196b9a4a72",
  "f697fa4c6588",
  "16f0ec75fa50",
  "e82025624994",
} | POST_E820_ODYSSEY_BRAKE_COMMITS) - RAW_ROAD_BRAKE_COMMITS
RESPONSE_QUALIFIED_BRAKE_RELEASE_COMMITS = {"e82025624994"} | POST_E820_ODYSSEY_BRAKE_COMMITS
# Before the upstream-rooted Odyssey port, selected fork commits carried internal learner values in
# carOutput.actuatorsOutput.gas/brake. The allowlist is deliberate: unknown revisions are treated
# as upstream actuator-output semantics until the source proves otherwise, so a new route cannot
# silently turn a raw gas command into a fake gasfactor measurement.
LEGACY_LEARNER_TELEMETRY_COMMITS = {
  "01df474580bd", "12daafe768b6", "13cfc73646e1", "13d2b66a4d51", "1b6048e980f7",
  "2ad060f0797b", "2cc9d0df854d", "618dc5995f80", "69ae9bf908dc", "6ad6819a7421",
  "6d2f79e69d6b", "6e6ca0b25458", "72e099164e11", "76bd3550e9e8", "7962b8b7cad3",
  "82afd9a22743", "99db0e56c49d", "b21cb2c323fe", "c1ce76fa857a", "d12c1a64a4eb",
  "d18a8fd538d4", "d1d5eb5c7255", "d8f962bf3189", "e29fe3dccd09", "ebc938710a88",
  "ec823173de2a", "ece147ad7730", "f53d878a19bf", "f6e4f07bdc61",
}
LOW_SPEED_BRAKE_PID_COMMITS = {
  "f453a51e0081",  # intentional ACCEL_COMMAND divergence below 3 m/s when brake is selected
  "41aaf59ee6f2",  # current exact-pinned test arm retains the same low-speed correction
  "507559bc03ba",  # tested baseline merge retains the same low-speed correction
  "955bd74c3562",  # radar-only child retains the same low-speed correction
}
COMPENSATED_DOMAIN_COMMITS = {
  "13cfc73646e1",  # ody-op telemetry cleanup, 0.50 release width
  "d18a8fd538d4",  # ody-op narrower-release candidate
  "e29fe3dccd09",  # current ody-op recovery baseline
  "dda5a5ed19a7",  # withdrawn test2 onset shaper on the ody-op domain model
}
# --- gas-active-only shadow windfactor (read-only; never changes recorded commands) ---
# These mirror the inline production drag/learner constants in honda/carcontroller.py. Keeping the
# shadow here is deliberate: it must earn a stable result on frozen logs before any production gate
# is considered. The steady-state gates make wind drag identifiable instead of letting the learner
# trade against braking, pedal input, saturation, a speed transient, or a grade transition.
# First readout: four substantial current-logic routes (`3c`, `3e`, `44`, `49`) supplied 110
# eligible minutes; every shadow moved 0.50 -> 0.10-0.14 while observed mean error stayed negative
# (-0.007 to -0.033 m/s^2). The narrower gate therefore does not rescue the existing drag scale;
# this is evidence to revisit identifiability/base drag, not permission to promote the shadow.
SHADOW_WIND_SPEED_BP = [0.0, 13.4, 22.4, 31.3, 40.2]
SHADOW_WIND_DRAG_V = [0.000, 0.049, 0.136, 0.267, 0.441]
SHADOW_WIND_INITIAL = 0.5
SHADOW_WIND_LEARN_DIVISOR = 500.0
SHADOW_WIND_UPDATE_PERIOD_S = 0.02
SHADOW_WIND_MIN_VEGO = 15.0
SHADOW_WIND_STEADY_AEGO = 0.30
SHADOW_WIND_STEADY_PITCH_RATE = 0.003
SHADOW_WIND_ACCEL_RAIL_MARGIN = 0.20
SHADOW_WIND_GAS_MAX = 2000.0  # Retired historical windfactor shadow constant (current Odyssey lookup is [0, 1600])
SHADOW_WIND_GAS_RAIL_MARGIN = 100.0

# --- coverage / driver interventions (session 2026-07-26) ---
# Coverage first: until this was recorded the ledger could not tell a clean row earned over 40
# engaged minutes from one earned over 30 seconds, so every cross-drive aggregate weighted them
# equally. It never flags - it decides how much a row is worth.
# Raised 3.0 -> 10.0 on 2026-07-27: route 0000001f had exactly 3.0 engaged minutes, so `< 3.0` was
# False and it was graded - 2 brake taps became "6.6 per 10 min" and flagged. A per-10-minute rate
# needs at least a 10 minute window to mean anything.
THIN_ENGAGED_MIN = 10.0       # min engaged: below this the drive is context, not evidence
# Pedal rates identify contexts to inspect; planned stops and upstream requests can explain them.
OVERRIDE_RATE_FLAG = 3.0      # gas presses near engagement / 10 min engaged
TAKEOVER_RATE_FLAG = 2.0      # brake presses near engagement / 10 min engaged
TAKEOVER_LOOKBACK_S = 0.5     # s: either pedal can drop longActive on the same cycle.

# --- interface accel rail saturation ---
# The wire command is clipped to BOSCH_ACCEL_MIN/MAX. Sitting on the upper rail means the planner
# wants more than the interface can deliver (reads as sluggish, and the carcontroller's own
# saturation guard freezes the learner - carcontroller.py "at accel max the signal is saturated"),
# which no other check here would surface.
RAIL_EPS = 0.02               # m/s^2 within the rail counts as pinned
RAIL_FRAC_FLAG = 0.02         # >2% of engaged frames pinned = we're asking past the interface

# --- device thermal (2026-07-26) ---
# Mirrors hardwared.py for deviceType "tizi" (comma 3X - confirmed from initData on this car).
# NOT imported from hardwared: that module calls HARDWARE.get_device_type() at import time and
# pulls in the alert stack, so it is not safe to import off-device. If you change device type,
# re-check hardwared.THERMAL_BANDS - the mici branch uses different numbers (96/100 and 85).
TEMP_CRITICAL = 94.0          # C: hardwared ThermalStatus.critical for tizi -> refuses to go onroad
TEMP_OVERHEATED = 88.0        # C: lower edge of the overheated band; real headroom is gone here
TEMP_OFFROAD_DANGER = 75.0    # C: OFFROAD_DANGER_TEMP (tizi). Above this while parked, openpilot
                              # calls the device too hot to take on any additional load.
# The SOAK check is the actionable one for "should I pull the device out of the car". loggerd is
# onroad-only (process_config `logging` = started and run), so a parked device logs NOTHING and the
# soak itself is invisible. The first deviceState sample of a drive is the closest available proxy:
# it is the temperature the device came up at, before load and fan have done anything, i.e. how hot
# the car left it. Above the offroad-danger line means it started with no thermal headroom.
TEMP_SOAK_FLAG = TEMP_OFFROAD_DANGER
# A hot start only means SOLAR SOAK if the device had time to cool first. Routes 00000015/00000016
# are back-to-back (15 ran ~08:44-09:43, 16 started ~09:45) and 16 came up at 73C purely as
# residual heat from the previous drive - reading that as "the car baked it" would be wrong. Only
# drives that started after a real park count toward the advisory.
COLD_START_GAP_H = 2.0        # h parked before temp_start reflects soak rather than leftover heat
SOAK_ADVISORY_C = 70.0        # C: cold-start silicon at/above this = the parked car is cooking it

# --- qlog-fallback detection (2026-07-26) ---
# carControl/carOutput/carState are 100Hz native; qlog keeps 1 in 10 (cereal/services.py), so 50Hz
# separates a real rlog from a decimated one with a wide margin either side.
NATIVE_RATE_MIN = 50.0        # Hz: below this on the control services, treat the route as qlog
SENDCAN_RATE_MIN = 20.0       # Hz: verified ACC_CONTROL is 50 Hz native; qlog is too sparse.
CAN_RATE_MIN = 20.0           # Hz: can is 100Hz native, 1-in-2053 on qlog (~3 msgs/segment)

def _series(msgs, which, extract):
  out_t, out_v = [], []
  for m in msgs:
    if m.which() == which:
      out_t.append(m.logMonoTime / 1e9)
      out_v.append(extract(m))
  return np.array(out_t), np.array(out_v, dtype=float)


def _cruise_button_series(msgs):
  """Return raw cruise button edges from carState without interpreting driver intent."""
  times, types, pressed = [], [], []
  for m in msgs:
    if m.which() != "carState":
      continue
    state = _safe_attr(m, "carState")
    events = _safe_attr(state, "buttonEvents", ()) or ()
    try:
      for event in events:
        times.append(m.logMonoTime / 1e9)
        types.append(str(_safe_attr(event, "type", "unknown")))
        pressed.append(bool(_safe_attr(event, "pressed", False)))
    except (TypeError, ValueError):
      # An older/partial schema should not make the route fail validation. The missing stream is
      # represented by empty arrays and the command/response metrics remain valid.
      continue
  return np.asarray(times, dtype=float), np.asarray(types, dtype=object), np.asarray(pressed, dtype=bool)


def _steering_forwarding_series(msgs):
  """Decode controller-side bus-0 steering and the stock radar's physical bus-1 output."""
  from opendbc.can.parser import CANParser

  sent_parser = CANParser(ODYSSEY_PT_DBC, [("STEERING_CONTROL", 0)], 0)
  forwarded_parser = CANParser(ODYSSEY_PT_DBC, [("STEERING_CONTROL", 0)], 1)
  sent = []
  forwarded = []
  for msg in msgs:
    if msg.which() == "sendcan":
      frames = [(frame.address, frame.dat, frame.src) for frame in msg.sendcan
                if frame.address == STEERING_CONTROL and frame.src == 0]
      if frames and STEERING_CONTROL in sent_parser.update([(msg.logMonoTime, frames)]):
        values = sent_parser.vl["STEERING_CONTROL"]
        sent.append((msg.logMonoTime / 1e9, values["STEER_TORQUE"],
                     values["STEER_TORQUE_REQUEST"], values["COUNTER"]))
    elif msg.which() == "can":
      frames = [(frame.address, frame.dat, frame.src) for frame in msg.can
                if frame.address == STEERING_CONTROL and frame.src == 1]
      if frames and STEERING_CONTROL in forwarded_parser.update([(msg.logMonoTime, frames)]):
        values = forwarded_parser.vl["STEERING_CONTROL"]
        forwarded.append((msg.logMonoTime / 1e9, values["STEER_TORQUE"],
                          values["STEER_TORQUE_REQUEST"], values["COUNTER"]))
  return np.asarray(sent, dtype=float), np.asarray(forwarded, dtype=float)


def _steering_direct_series(msgs):
  """Decode Bosch Alpha Long steering sent directly to the powertrain bus."""
  from opendbc.can.parser import CANParser

  parser = CANParser(ODYSSEY_PT_DBC, [("STEERING_CONTROL", 0)], 1)
  sent = []
  for msg in msgs:
    if msg.which() != "sendcan":
      continue
    frames = [(frame.address, frame.dat, frame.src) for frame in msg.sendcan
              if frame.address == STEERING_CONTROL and frame.src == 1]
    if frames and STEERING_CONTROL in parser.update([(msg.logMonoTime, frames)]):
      values = parser.vl["STEERING_CONTROL"]
      sent.append((msg.logMonoTime / 1e9, values["STEER_TORQUE"],
                   values["STEER_TORQUE_REQUEST"], values["COUNTER"]))
  return np.asarray(sent, dtype=float)


def _torque_state_field(m, field):
  state = m.controlsState.lateralControlState
  return float(getattr(state.torqueState, field)) if state.which() == "torqueState" else np.nan


def lateral_metrics(grid, lat_active, requested, output, output_can, vego, steering_pressed,
                    steer_fault_temp, steer_fault_perm, saturated, actual_lat_accel,
                    desired_lat_accel, steering_angle, steering_rate, dt):
  """Return lateral command, output, actuator-state, and override telemetry.

  These are bounded telemetry readouts, not a lane-tracking score. The command/output pair shows
  whether the controller is reaching the CAN range being tested; the torque-controller fields and
  steering sensors show saturation, faults, overrides, and model-estimated lateral response.
  """
  out = {
    "lat_active_sec": None, "lat_active_frac": None,
    "lat_request_abs_p95": None, "lat_output_abs_p95": None,
    "lat_output_torque_can_abs_p95": None, "lat_output_torque_can_abs_max": None,
    "lat_follow_rms": None, "lat_follow_mean": None,
    "lat_saturated_frac": None, "lat_model_rms": None, "lat_model_mean": None,
    "lat_high_authority_sec": None, "lat_high_authority_rms": None,
    "lat_high_authority_under_median": None, "lat_high_authority_under_frac": None,
    "lat_high_authority_output_abs_median": None, "lat_high_authority_output_abs_max": None,
    "steering_angle_abs_p95": None, "steering_rate_abs_p95": None,
    "steering_override_events": None, "steering_override_sec": None,
    "steer_fault_frames": None, "steer_fault_events": None,
  }
  if len(grid) == 0:
    return out

  active = lat_active & np.isfinite(requested)
  if active.sum() < 10:
    return out

  out["lat_active_sec"] = float(active.sum() * dt)
  out["lat_active_frac"] = float(active.mean())
  out["lat_request_abs_p95"] = float(np.nanpercentile(np.abs(requested[active]), 95))

  following = active & np.isfinite(output)
  if following.sum() >= 10:
    error = output[following] - requested[following]
    out["lat_output_abs_p95"] = float(np.nanpercentile(np.abs(output[following]), 95))
    out["lat_follow_rms"] = float(np.sqrt(np.nanmean(error ** 2)))
    out["lat_follow_mean"] = float(np.nanmean(error))

  can = active & np.isfinite(output_can)
  if can.sum() >= 10:
    can_abs = np.abs(output_can[can])
    out["lat_output_torque_can_abs_p95"] = float(np.nanpercentile(can_abs, 95))
    out["lat_output_torque_can_abs_max"] = float(np.nanmax(can_abs))

  sat = active & saturated
  out["lat_saturated_frac"] = float(sat.sum() / active.sum())

  model = active & np.isfinite(actual_lat_accel) & np.isfinite(desired_lat_accel)
  if model.sum() >= 10:
    error = actual_lat_accel[model] - desired_lat_accel[model]
    out["lat_model_rms"] = float(np.sqrt(np.nanmean(error ** 2)))
    out["lat_model_mean"] = float(np.nanmean(error))

  high_authority = (model & can & np.isfinite(vego) & (vego >= ODYSSEY_STOCK_RADAR_MIN_STEER_SPEED) &
                    ~steering_pressed & ~steer_fault_temp & ~steer_fault_perm &
                    (np.abs(output_can) >= ODYSSEY_STOCK_LKA_MAX - 1))
  if high_authority.sum() >= 10:
    desired = desired_lat_accel[high_authority]
    actual = actual_lat_accel[high_authority]
    output_abs = np.abs(output_can[high_authority])
    under_response = np.sign(desired) * (desired - actual)
    out["lat_high_authority_sec"] = float(high_authority.sum() * dt)
    out["lat_high_authority_rms"] = float(np.sqrt(np.nanmean((actual - desired) ** 2)))
    out["lat_high_authority_under_median"] = float(np.nanmedian(under_response))
    out["lat_high_authority_under_frac"] = float(np.nanmean(under_response > 0.0))
    out["lat_high_authority_output_abs_median"] = float(np.nanmedian(output_abs))
    out["lat_high_authority_output_abs_max"] = float(np.nanmax(output_abs))

  angle = active & np.isfinite(steering_angle)
  if angle.sum() >= 10:
    out["steering_angle_abs_p95"] = float(np.nanpercentile(np.abs(steering_angle[angle]), 95))
  rate = active & np.isfinite(steering_rate)
  if rate.sum() >= 10:
    out["steering_rate_abs_p95"] = float(np.nanpercentile(np.abs(steering_rate[rate]), 95))

  override = active & steering_pressed
  out["steering_override_sec"] = float(override.sum() * dt)
  out["steering_override_events"] = int(np.sum(np.diff(override.astype(np.int8), prepend=0) == 1))
  fault = active & (steer_fault_temp | steer_fault_perm)
  out["steer_fault_frames"] = int(fault.sum())
  out["steer_fault_events"] = int(np.sum(np.diff(fault.astype(np.int8), prepend=0) == 1))
  return out


def domain_achieved_following_metrics(requested, achieved, speed, domain, dt):
  """Compare achieved acceleration with OpenPilot's command in one Honda command domain.

  Wire fidelity and achieved response answer different attribution questions. This diagnostic is
  intentionally ungraded: route comparisons still need comparable speed, request, and grade
  exposure before they can support a tune decision.
  """
  out = {
    "achieved_sec": None, "achieved_rms": None, "achieved_error_mean": None,
    "achieved_under_median": None, "achieved_under_frac": None,
    "achieved_request_abs_median": None, "achieved_speed_median": None,
  }
  valid = domain & np.isfinite(requested) & np.isfinite(achieved) & np.isfinite(speed)
  if valid.sum() <= 50:
    return out

  command = requested[valid]
  response = achieved[valid]
  error = response - command
  out["achieved_sec"] = float(valid.sum() * dt)
  out["achieved_rms"] = float(np.sqrt(np.nanmean(error ** 2)))
  out["achieved_error_mean"] = float(np.nanmean(error))
  out["achieved_request_abs_median"] = float(np.nanmedian(np.abs(command)))
  out["achieved_speed_median"] = float(np.nanmedian(speed[valid]))

  material = np.abs(command) >= 0.05
  if material.sum() >= 10:
    under_response = np.sign(command[material]) * (command[material] - response[material])
    out["achieved_under_median"] = float(np.nanmedian(under_response))
    out["achieved_under_frac"] = float(np.nanmean(under_response > 0.0))
  return out


MILD_CREEP_DESCENDANT_ANCHOR = "b2536a54650b"
OPENDBC_REPO = Path(__file__).resolve().parent.parent / "opendbc_repo"
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


@functools.lru_cache(maxsize=256)
def _is_current_mild_creep_commit(commit: str) -> bool:
  """Recognize descendants of MILD_CREEP_DESCENDANT_ANCHOR whose carcontroller invariants still hold."""
  if commit in MILD_CREEP_BRAKE_COMMITS:
    return True
  if not commit or not _HEX_SHA_RE.fullmatch(commit) or not OPENDBC_REPO.is_dir():
    return False
  ancestor = subprocess.run(
    ["git", "-C", str(OPENDBC_REPO), "merge-base", "--is-ancestor", MILD_CREEP_DESCENDANT_ANCHOR, commit],
    capture_output=True, text=True, check=False,
  )
  if ancestor.returncode != 0:
    return False
  shown = subprocess.run(
    ["git", "-C", str(OPENDBC_REPO), "show", f"{commit}:opendbc/car/honda/carcontroller.py"],
    capture_output=True, text=True, check=False,
  )
  if shown.returncode != 0:
    return False
  src = shown.stdout
  return (
    "ODYSSEY_ROAD_BRAKE_ENTRY = -0.30" in src
    and "def odyssey_creep_brake_accel" in src
    and "np.interp(accel, [-0.8, -0.3, -0.1, 0.0], [0.0, -0.25, -0.25, 0.0])" in src
    and "np.interp(speed, [1.0, 2.0], [1.0, 0.0])" in src
    and "ODYSSEY_BRAKE_GRADE_GAIN" not in src
  )


def _domain_model(opendbc_commit, requested, speed, pitch, windfactor, dt):
  """Return the source-matched fallback entry input and threshold, without learned-state replay."""
  commit = (opendbc_commit or "")[:12]
  mild_creep = _is_current_mild_creep_commit(commit)
  if commit in THREE_DOMAIN_COMMITS or mild_creep:
    road_entry = THREE_DOMAIN_ROAD_BRAKE_ENTRY_BY_COMMIT.get(commit, THREE_DOMAIN_ROAD_BRAKE_ENTRY)
    entry_threshold = np.where(speed < LOW_SPEED_DOMAIN_VEGO, 0.0, road_entry)
    note = ("raw fallback entry with response-qualified coast braking and active-brake release"
            if commit in COAST_RESPONSE_BRAKE_ENTRY_COMMITS or mild_creep else
            "raw entry with response-qualified active-brake release" if commit in RESPONSE_QUALIFIED_BRAKE_RELEASE_COMMITS
            else "raw three-domain coast split")
    return requested, entry_threshold, True, note
  if commit in RAW_DOMAIN_COMMITS:
    return requested, np.full_like(requested, HondaParams.BOSCH_GAS_LOOKUP_BP[0]), True, "raw upstream split"
  if commit in COMPENSATED_DOMAIN_COMMITS:
    filtered_pitch = _causal_lpf(pitch, dt, DOMAIN_PITCH_FILTER_TAU, initial=0.0)
    base_drag = np.interp(speed, DOMAIN_WIND_SPEED_BP, DOMAIN_WIND_BRAKE_V)
    gas_pedal_force = requested + base_drag * windfactor + np.sin(filtered_pitch) * ACCELERATION_DUE_TO_GRAVITY
    switch_accel = np.where(speed < LOW_SPEED_DOMAIN_VEGO, requested, gas_pedal_force)
    entry_threshold = np.interp(speed, [5.0, 10.0], [0.01, -0.30])
    return switch_accel, entry_threshold, True, "legacy compensated ody-op split"
  return None, None, False, f"unmapped opendbc commit {commit or '?'}"


def _has_learner_telemetry(opendbc_commit):
  """Whether this opendbc revision emitted fork-only learner values in carOutput."""
  return (opendbc_commit or "")[:12] in LEGACY_LEARNER_TELEMETRY_COMMITS


def _brake_passthrough_expected(opendbc_commit):
  """Whether every brake-domain frame should carry the raw controller request."""
  commit = (opendbc_commit or "")[:12]
  if _is_current_mild_creep_commit(commit):
    return False
  return (commit in RAW_DOMAIN_COMMITS | THREE_DOMAIN_COMMITS
          and commit not in LOW_SPEED_BRAKE_PID_COMMITS | BRAKE_ONSET_RATE_LIMIT_COMMITS | BRAKE_GRADE_TRANSLATION_COMMITS |
                  CREEP_BRAKE_TRANSLATION_COMMITS)


def _expected_brake_command(opendbc_commit, requested, speed, pitch, pid, brake_request, dt, *,
                            gas_pressed=False, brake_pressed=False):
  """Reconstruct source-matched ACCEL_COMMAND without conflating translation with wire error."""
  requested = np.asarray(requested, dtype=float)
  expected = requested.copy()
  commit = (opendbc_commit or "")[:12]
  mild_creep = _is_current_mild_creep_commit(commit)
  if commit not in BRAKE_GRADE_TRANSLATION_COMMITS | CREEP_BRAKE_TRANSLATION_COMMITS and not mild_creep:
    return expected, np.zeros(len(expected), dtype=bool), False

  if commit in RAW_ROAD_BRAKE_COMMITS or mild_creep:
    expected = np.clip(expected, HondaParams.BOSCH_ACCEL_MIN, HondaParams.BOSCH_ACCEL_MAX)
  eligible = np.zeros(len(expected), dtype=bool)
  if commit in BRAKE_GRADE_TRANSLATION_COMMITS and not mild_creep:
    pitch = np.asarray(pitch, dtype=float)
    if commit in INVALID_PITCH_RESET_COMMITS:
      filtered_pitch = np.empty_like(pitch)
      pitch_valid = np.isfinite(pitch)
      pitch_state = 0.0
      alpha = dt / (DOMAIN_PITCH_FILTER_TAU + dt)
      for i, value in enumerate(pitch):
        pitch_state = pitch_state + alpha * (value - pitch_state) if pitch_valid[i] else 0.0
        filtered_pitch[i] = pitch_state
    else:
      filtered_pitch = _causal_lpf(pitch, dt, DOMAIN_PITCH_FILTER_TAU, initial=0.0)
      pitch_valid = np.ones(len(pitch), dtype=bool)
    eligible = (np.asarray(speed, dtype=float) >= LOW_SPEED_DOMAIN_VEGO) & np.asarray(pid, dtype=bool) & \
               np.asarray(brake_request, dtype=bool) & pitch_valid
    grade_accel = np.sin(filtered_pitch) * ACCELERATION_DUE_TO_GRAVITY * ODYSSEY_BRAKE_GRADE_GAIN
    if commit in REQUEST_BOUNDED_BRAKE_GRADE_COMMITS:
      grade_accel = np.maximum(grade_accel, requested)
    translated = np.minimum(requested + grade_accel, 0.0)
    if commit in REQUEST_BOUNDED_BRAKE_GRADE_COMMITS:
      translated = np.where(requested < 0.0, translated, requested)
    expected[eligible] = np.clip(translated[eligible], HondaParams.BOSCH_ACCEL_MIN, HondaParams.BOSCH_ACCEL_MAX)
  if commit in CREEP_BRAKE_TRANSLATION_COMMITS or mild_creep:
    state_eligible = True if (commit in CREEP_BRAKE_CONTINUITY_COMMITS or mild_creep) else np.asarray(pid, dtype=bool)
    creep = (np.asarray(speed) >= 0.0) & (np.asarray(speed) < 2.0) & state_eligible & \
            np.asarray(brake_request, dtype=bool) & ~np.asarray(gas_pressed, dtype=bool) & \
            ~np.asarray(brake_pressed, dtype=bool) & (requested > -0.8) & (requested < 0.0)
    correction = (np.interp(requested, [-0.8, -0.3, -0.1, 0.0], [0.0, -0.25, -0.25, 0.0])
                  if (commit in MILD_CREEP_BRAKE_COMMITS or mild_creep) else np.interp(requested, [-0.8, -0.3, 0.0], [0.0, -0.25, 0.0]))
    expected[creep] += correction[creep] * np.interp(np.asarray(speed)[creep], [1.0, 2.0], [1.0, 0.0])
    eligible |= creep
  return expected, eligible, True


def _jerk(smoothed, dt, active):
  """Windowed central-slope derivative of an already-smoothed accel signal, gated to engaged
  frames. Differentiate over ~JERK_WIN_S rather than adjacent frames: the command updates at 50Hz
  (carcontroller frame%2) but logs at 100Hz, and a naive np.gradient aliases that into phantom jerk
  (the artifact that faked the earlier "clipped live" claims - see tune-evidence.md). Also drops a window
  either side of every engage/disengage edge, where the signal steps for reasons no jerk limiter
  would ever see."""
  return windowed_jerk(smoothed, dt, active, JERK_WIN_S)


def _safe_attr(obj, name, default=None):
  """Read optional capnp fields without turning an older log schema into a validator failure."""
  try:
    return getattr(obj, name)
  except Exception:
    return default


def _text(value):
  if value is None:
    return None
  value = str(value)
  return value if value and value != "None" else None


def _full_sha(value):
  return bool(value and re.fullmatch(r"[0-9a-f]{40}", value))


def _git_tree_entries(parent_commit, paths):
  """Resolve exact tree entries from the logged parent commit, if it is locally available."""
  if not parent_commit or not paths:
    return {}
  repo = Path(__file__).resolve().parents[1]
  try:
    out = subprocess.run(["git", "-C", str(repo), "ls-tree", parent_commit, "--", *paths],
                         capture_output=True, text=True, timeout=10)
  except (OSError, subprocess.SubprocessError):
    return {}
  if out.returncode != 0:
    return {}
  entries = {}
  for line in out.stdout.splitlines():
    parts = line.split(maxsplit=3)
    if len(parts) == 4:
      mode, kind, sha, path = parts
      entries[path] = (mode, kind, sha)
  return entries


def _git_commit_message(commit):
  """Read a local commit message for provenance formats that encode a source parent in prose."""
  if not commit:
    return ""
  repo = Path(__file__).resolve().parents[1]
  try:
    out = subprocess.run(["git", "-C", str(repo), "show", "-s", "--format=%B", commit],
                         capture_output=True, text=True, timeout=10)
  except (OSError, subprocess.SubprocessError):
    return ""
  return out.stdout if out.returncode == 0 else ""


def _sunnypilot_vendor_opendbc_pointer(parent_commit):
  """Resolve a vendored Sunnypilot parent to the upstream opendbc commit it was built from.

  Sunnypilot v2026.003 stored ``opendbc_repo`` as a regular tree.  Its generated release commit
  message records the upstream OpenPilot base; that base's gitlink is the exact opendbc source.
  Refuse this fallback for an arbitrary tree or message so a prose mention cannot create false
  precision.  The caller still requires a clean initData source.
  """
  entry = _git_tree_entries(parent_commit, ("opendbc_repo",)).get("opendbc_repo")
  if not entry or entry[:2] != ("040000", "tree"):
    return None
  message = _git_commit_message(parent_commit)
  if not re.search(r"(?im)^\s*sunnypilot\s+v[^\r\n]*$", message):
    return None
  match = re.search(r"(?im)^\s*master\s+commit:\s*([0-9a-f]{40})\s*$", message)
  if not match:
    return None
  base_entry = _git_tree_entries(match.group(1), ("opendbc_repo",)).get("opendbc_repo")
  if base_entry and base_entry[:2] == ("160000", "commit") and _full_sha(base_entry[2]):
    return base_entry[2]
  return None


def _opendbc_pointer_full(parent_commit, dirty):
  """Return the exact nested opendbc commit pinned by a clean logged parent tree.

  Current OpenPilot parents use a gitlink directly.  The historical Sunnypilot vendor format is
  resolved through its recorded upstream base by _sunnypilot_vendor_opendbc_pointer().
  """
  # A dirty initData tree does not identify the source that was actually flashed.  Do not turn a
  # known parent commit into false precision by resolving its committed gitlink in that case.
  if not parent_commit or dirty is not False:
    return None
  entry = _git_tree_entries(parent_commit, ("opendbc_repo",)).get("opendbc_repo")
  if entry and entry[0] == "160000" and entry[1] == "commit" and _full_sha(entry[2]):
    return entry[2]
  return _sunnypilot_vendor_opendbc_pointer(parent_commit)


def _opendbc_pointer(parent_commit, dirty):
  """Display the resolved nested revision; dirty or unavailable source returns None."""
  pointer = _opendbc_pointer_full(parent_commit, dirty)
  return pointer[:12] if pointer else None


def _decode_param(value):
  """Decode a selected initData parameter without leaking arbitrary binary params."""
  try:
    raw = value if isinstance(value, bytes) else bytes(value)
  except (TypeError, ValueError):
    raw = str(value).encode("utf-8", errors="replace")
  try:
    text = raw.decode("utf-8").rstrip("\x00")
  except UnicodeDecodeError:
    return f"<binary:{len(raw)} bytes>"
  return text


def _init_settings(init_data):
  params = _safe_attr(init_data, "params")
  entries = _safe_attr(params, "entries", ()) or ()
  selected = {}
  for entry in entries:
    key = _text(_safe_attr(entry, "key"))
    if key in PROVENANCE_PARAM_KEYS:
      selected[key] = _decode_param(_safe_attr(entry, "value", b""))
  return selected


def _observed_field(msgs, service, field, transform=None):
  values = []
  for msg in msgs:
    if msg.which() != service:
      continue
    value = _safe_attr(_safe_attr(msg, service), field)
    if value is None:
      continue
    value = transform(value) if transform else _text(value)
    if value not in values:
      values.append(value)
  return (values[0] if len(values) == 1 else "mixed" if values else None), values


def _model_provenance(msgs, parent_entries):
  big_values = []
  for service in ("modelV2", "drivingModelData"):
    for msg in msgs:
      if msg.which() != service:
        continue
      value = _safe_attr(_safe_attr(msg, service), "big")
      if value is not None:
        value = bool(value)
        if value not in big_values:
          big_values.append(value)
  kinds = ["big" if value else "small" for value in big_values]
  kind = kinds[0] if len(kinds) == 1 else "mixed" if kinds else None
  small_entry = parent_entries.get(MODEL_PATHS["small"])
  if small_entry is None:
    small_entry = parent_entries.get(MODEL_FALLBACK_PATHS["small"])
  big_entry = parent_entries.get(MODEL_PATHS["big"])
  small_blob = small_entry[2] if small_entry and small_entry[1] == "blob" else None
  big_blob = big_entry[2] if big_entry and big_entry[1] == "blob" else None
  selected_blob = {"small": small_blob, "big": big_blob}.get(kind)
  return kind, kinds, selected_blob, small_blob, big_blob


def _honda_brake_firmware(msgs):
  """Report normal application-software IDs, excluding manufacturer-specific identifiers.

  These identify reported software, not hardware part numbers or the latest available firmware.
  """
  versions = set()
  for msg in msgs:
    if msg.which() != "carParams":
      continue
    cp = msg.carParams
    if _text(_safe_attr(cp, "brand")) != "honda":
      continue
    for fw in _safe_attr(cp, "carFw", ()) or ():
      ecu = _text(_safe_attr(fw, "ecu"))
      request = [bytes(q) for q in _safe_attr(fw, "request", ()) or ()]
      value = bytes(_safe_attr(fw, "fwVersion", b""))
      if (ecu in ("vsa", "electricBrakeBooster") and request == [StdQueries.UDS_VERSION_REQUEST] and
          re.fullmatch(HondaFwQueries.fw_version_regex, value)):
        versions.add((ecu, fw.address, fw.bus, value.rstrip(b"\x00").decode("ascii")))
  return [{"ecu": ecu, "address": hex(address), "bus": bus, "version": version}
          for ecu, address, bus, version in sorted(versions)]


def _provenance(msgs):
  """Which code actually drove the car, read from the log's own initData - NOT from the local
  checkout, which says nothing about what the device was running. Without this an A/B between
  branches produces ledger rows that are indistinguishable after the fact. Operating mode comes
  from recorded CarParams, with the legacy initData flag only as a fallback."""
  passive, passive_values = _observed_field(msgs, "carParams", "passive", transform=bool)
  brake_firmware = _honda_brake_firmware(msgs)
  for m in msgs:
    if m.which() == "initData":
      d = m.initData
      commit_full = _text(_safe_attr(d, "gitCommit"))
      dirty_value = _safe_attr(d, "dirty")
      dirty = bool(dirty_value) if dirty_value is not None else None
      source_entries = _git_tree_entries(
        commit_full, ("opendbc_repo", *MODEL_PATHS.values(), *MODEL_FALLBACK_PATHS.values())) \
        if dirty is False else {}
      opendbc_full = _opendbc_pointer_full(commit_full, dirty)
      model_kind, model_values, model_blob, small_blob, big_blob = _model_provenance(
        msgs, source_entries)
      experimental_mode, experimental_values = _observed_field(
        msgs, "selfdriveState", "deprecated", transform=lambda state: bool(state.experimentalMode))
      personality, personality_values = _observed_field(msgs, "selfdriveState", "personality")
      settings = _init_settings(d)
      exact = bool(_full_sha(commit_full) and dirty is False and _full_sha(opendbc_full)
                   and model_kind in ("small", "big") and _full_sha(model_blob))
      return {
        "git_branch": _text(_safe_attr(d, "gitBranch")),
        "git_commit": commit_full[:12] if commit_full else None,
        "git_commit_full": commit_full,
        "opendbc_commit": opendbc_full[:12] if opendbc_full else None,
        "opendbc_commit_full": opendbc_full,
        "git_dirty": dirty,
        "git_remote": _text(_safe_attr(d, "gitRemote")),
        "op_version": _text(_safe_attr(d, "version")),
        "passive": passive if passive_values else _safe_attr(d, "passive"),
        "model_kind": model_kind,
        "model_kind_values": model_values,
        "model_blob_full": model_blob,
        "model_small_blob_full": small_blob,
        "model_big_blob_full": big_blob,
        "experimental_mode": experimental_mode,
        "experimental_mode_values": experimental_values,
        "longitudinal_personality": personality,
        "longitudinal_personality_values": personality_values,
        "settings": settings,
        "provenance_exact": exact,
        "honda_brake_firmware": brake_firmware,
      }
  return {
    "git_branch": None, "git_commit": None, "git_commit_full": None,
    "opendbc_commit": None, "opendbc_commit_full": None, "git_dirty": None,
    "git_remote": None, "op_version": None, "passive": passive,
    "model_kind": None, "model_kind_values": [], "model_blob_full": None,
    "model_small_blob_full": None, "model_big_blob_full": None,
    "experimental_mode": None, "experimental_mode_values": [],
    "longitudinal_personality": None, "longitudinal_personality_values": [],
    "settings": {}, "provenance_exact": False, "honda_brake_firmware": brake_firmware,
  }


def analyze(msgs, platform, alpha_longitudinal=None):
  r = {"platform": platform, "alpha_longitudinal": alpha_longitudinal, "notes": []}
  provenance = _provenance(msgs)
  r.update(provenance)
  if not r["provenance_exact"]:
    r["notes"].append("PROVENANCE INCOMPLETE: exact clean parent/opendbc/model identity was not " +
                      "resolvable from initData and the local object store.")

  # --- gather series on their native timebases ---
  t_cc, cc_accel = _series(msgs, "carControl", lambda m: m.carControl.actuators.accel)
  _, cc_pitch = _series(msgs, "carControl", lambda m: m.carControl.orientationNED[1]
                        if len(m.carControl.orientationNED) == 3 else 0.0)
  _, cc_active = _series(msgs, "carControl", lambda m: 1.0 if m.carControl.longActive else 0.0)
  _, cc_set_speed = _series(msgs, "carControl", lambda m: m.carControl.hudControl.setSpeed)
  button_t, button_types, button_pressed = _cruise_button_series(msgs)
  r.update(cruise_input_metrics(
    button_t, button_types, button_pressed, t_cc, cc_set_speed,
    route_start=t_cc[0] if len(t_cc) else None,
  ))
  _, cc_speed_visible = _series(msgs, "carControl",
                                lambda m: 1.0 if m.carControl.hudControl.speedVisible else 0.0)
  _, cc_pid = _series(msgs, "carControl",
                      lambda m: 1.0 if str(m.carControl.actuators.longControlState) == "pid" else 0.0)
  _, cc_stopping = _series(msgs, "carControl",
                           lambda m: 1.0 if str(m.carControl.actuators.longControlState) == "stopping" else 0.0)
  _, cc_lat_active = _series(msgs, "carControl", lambda m: 1.0 if m.carControl.latActive else 0.0)
  _, cc_lat_torque = _series(msgs, "carControl", lambda m: m.carControl.actuators.torque)
  t_co, co_accel = _series(msgs, "carOutput", lambda m: m.carOutput.actuatorsOutput.accel)
  _, co_gas_output = _series(msgs, "carOutput", lambda m: m.carOutput.actuatorsOutput.gas)
  _, co_brake_output = _series(msgs, "carOutput", lambda m: m.carOutput.actuatorsOutput.brake)
  _, co_lat_torque = _series(msgs, "carOutput", lambda m: m.carOutput.actuatorsOutput.torque)
  _, co_lat_torque_can = _series(msgs, "carOutput", lambda m: m.carOutput.actuatorsOutput.torqueOutputCan)
  t_cs, cs_aego = _series(msgs, "carState", lambda m: m.carState.aEgo)
  _, cs_vego = _series(msgs, "carState", lambda m: m.carState.vEgo)
  _, cs_gaspressed = _series(msgs, "carState", lambda m: 1.0 if m.carState.gasPressed else 0.0)
  _, cs_brakepressed = _series(msgs, "carState", lambda m: 1.0 if m.carState.brakePressed else 0.0)
  _, cs_steering_angle = _series(msgs, "carState", lambda m: m.carState.steeringAngleDeg)
  _, cs_steering_rate = _series(msgs, "carState", lambda m: m.carState.steeringRateDeg)
  _, cs_steering_pressed = _series(msgs, "carState", lambda m: 1.0 if m.carState.steeringPressed else 0.0)
  _, cs_steer_fault_temp = _series(msgs, "carState", lambda m: 1.0 if m.carState.steerFaultTemporary else 0.0)
  _, cs_steer_fault_perm = _series(msgs, "carState", lambda m: 1.0 if m.carState.steerFaultPermanent else 0.0)
  r["reported_steer_fault_frames"] = (int(np.count_nonzero((cs_steer_fault_temp > .5) | (cs_steer_fault_perm > .5)))
                                      if len(t_cs) else None)
  r["reported_steer_fault_perm_frames"] = (int(np.count_nonzero(cs_steer_fault_perm > .5))
                                           if len(t_cs) else None)
  econ_t, econ_v = [], []
  for m in msgs:
    if m.which() != "carState":
      continue
    state = m.carState
    if bool(getattr(m, "valid", True)) and bool(getattr(state, "canValid", False)) and bool(getattr(state, "ecoModeValid", False)):
      econ_t.append(m.logMonoTime / 1e9)
      econ_v.append(1.0 if bool(getattr(state, "ecoMode", False)) else 0.0)
  r["econ_valid_packets"] = len(econ_t) if len(t_cs) else None
  r["econ_on_packets"] = int(sum(econ_v)) if len(t_cs) else None
  t_lp, lp_atarget = _series(msgs, "longitudinalPlan", lambda m: m.longitudinalPlan.aTarget)
  _, lp_cruise = _series(
    msgs, "longitudinalPlan",
    lambda m: 1.0 if getattr(m.longitudinalPlan.longitudinalPlanSource, "raw", -1) == 0 else 0.0,
  )
  _, lp_allow_throttle = _series(msgs, "longitudinalPlan",
                                 lambda m: 1.0 if m.longitudinalPlan.allowThrottle else 0.0)
  _, lp_has_lead = _series(msgs, "longitudinalPlan",
                           lambda m: 1.0 if m.longitudinalPlan.hasLead else 0.0)
  t_ctl, ctl_lat_active = _series(msgs, "controlsState", lambda m: _torque_state_field(m, "active"))
  _, ctl_plan_reference = _series(msgs, "controlsState", lambda m: m.controlsState.longitudinalPlanMonoTime / 1e9)
  _, ctl_saturated = _series(msgs, "controlsState", lambda m: _torque_state_field(m, "saturated"))
  _, ctl_actual_lat_accel = _series(msgs, "controlsState", lambda m: _torque_state_field(m, "actualLateralAccel"))
  _, ctl_desired_lat_accel = _series(msgs, "controlsState", lambda m: _torque_state_field(m, "desiredLateralAccel"))

  # Detect a qlog-decimated route by SAMPLE RATE, not frame count. The old count-based check
  # (len(t_cc) < 100) never fired on a real qlog route: qlog keeps 1 carControl in 10, so an hour
  # of driving still has ~36000 frames and sailed past the threshold. Routes 00000005/06/0b were
  # validated through the /a fallback and silently recorded jerk, domain-chatter and kickdown
  # numbers computed from 10Hz/0.7Hz data, with no warning at all. Rate cleanly separates them:
  # native is 100Hz, qlog is 10Hz.
  r["cc_rate_hz"] = _rate(t_cc)
  r["co_rate_hz"] = _rate(t_co)
  r["qlog_fallback"] = bool(min(r["cc_rate_hz"], r["co_rate_hz"]) < NATIVE_RATE_MIN)
  if len(t_cc) < 100 or len(t_co) < 50 or len(t_cs) < 50:
    r["notes"].append("SPARSE LOG: too few carControl/carOutput/carState frames. " +
                      "Convergence numbers are indicative only.")
  if r["qlog_fallback"]:
    r["notes"].append(
      f"QLOG FALLBACK ({r['cc_rate_hz']:.0f}Hz carControl, {r['co_rate_hz']:.0f}Hz carOutput vs " +
      "100Hz native). Rate-dependent checks are SUPPRESSED, not merely flagged: jerk needs a " +
      f"{JERK_WIN_S}s window (one sample at 10Hz), domain chatter needs 100Hz sendcan (qlog keeps " +
      "1 in 139) and kickdown needs raw can (~3 msgs/segment). Convergence, coverage and " +
      "intervention numbers remain valid.")

  # everything onto the carControl timebase (the 100Hz control grid)
  grid = t_cc
  def onto(t, v):
    return np.interp(grid, t, v) if len(t) else np.full_like(grid, np.nan)

  def held(t, v):
    sampled = _hold_last(grid, t, v)
    if len(t):
      sampled[grid < t[0]] = np.nan
    return sampled
  aego = onto(t_cs, cs_aego)
  vego = onto(t_cs, cs_vego)
  wire = onto(t_co, co_accel)
  gas_output = onto(t_co, co_gas_output)
  brake_output = onto(t_co, co_brake_output)
  lat_active = cc_lat_active > 0.5
  lat_request = cc_lat_torque
  lat_output = onto(t_co, co_lat_torque)
  lat_output_can = onto(t_co, co_lat_torque_can)
  steering_angle = onto(t_cs, cs_steering_angle)
  steering_rate = onto(t_cs, cs_steering_rate)
  # Published flags are discrete; blending can move faults before disengagement.
  steering_pressed = held(t_cs, cs_steering_pressed) > 0.5
  steer_fault_temp = held(t_cs, cs_steer_fault_temp) > 0.5
  steer_fault_perm = held(t_cs, cs_steer_fault_perm) > 0.5
  ctl_active = held(t_ctl, ctl_lat_active) > 0.5
  saturated = held(t_ctl, ctl_saturated) > 0.5
  actual_lat_accel = onto(t_ctl, ctl_actual_lat_accel)
  desired_lat_accel = onto(t_ctl, ctl_desired_lat_accel)
  # A newly published plan may not have reached controlsd; use its recorded input reference.
  atarget = consumed_plan(grid, t_ctl, ctl_plan_reference, t_lp, lp_atarget)
  cruise_plan = consumed_plan(grid, t_ctl, ctl_plan_reference, t_lp, lp_cruise) > 0.5
  allow_throttle = consumed_plan(grid, t_ctl, ctl_plan_reference, t_lp, lp_allow_throttle) > 0.5
  has_lead = consumed_plan(grid, t_ctl, ctl_plan_reference, t_lp, lp_has_lead) > 0.5
  gaspressed = held(t_cs, cs_gaspressed) > 0.5
  brakepressed = held(t_cs, cs_brakepressed) > 0.5
  dt = float(np.median(np.diff(grid))) if len(grid) > 1 else 0.01

  if platform == ODYSSEY and not r["qlog_fallback"] and alpha_longitudinal is True:
    direct_sent = _steering_direct_series(msgs)
  else:
    direct_sent = np.empty((0, 4), dtype=float)
  r.update(steering_direct_metrics(
    direct_sent, t_co, co_lat_torque_can, stock_cap=ODYSSEY_STOCK_LKA_MAX,
  ))

  if platform == ODYSSEY and not r["qlog_fallback"] and alpha_longitudinal is not True:
    steering_sent, steering_forwarded = _steering_forwarding_series(msgs)
  else:
    steering_sent = steering_forwarded = np.empty((0, 4), dtype=float)
  r.update(steering_forwarding_metrics(
    steering_sent, steering_forwarded, t_cs, cs_vego, cs_steering_pressed,
    cs_steer_fault_temp, cs_steer_fault_perm,
    min_speed=ODYSSEY_STOCK_RADAR_MIN_STEER_SPEED,
    cap_command=ODYSSEY_STOCK_LKA_MAX - 1,
    extended_command=ODYSSEY_STOCK_LKA_MAX,
    settle_s=0.20,
    max_age_s=0.10,
  ))

  r.update(lateral_metrics(
    grid, lat_active, lat_request, lat_output, lat_output_can, vego, steering_pressed,
    steer_fault_temp, steer_fault_perm, saturated, actual_lat_accel, desired_lat_accel,
    steering_angle, steering_rate, dt,
  ))
  r["lat_controller_active_frac"] = float(np.nanmean(ctl_active)) if len(t_ctl) else None

  active = cc_active > 0.5
  pid = (cc_pid > 0.5) & active

  # === coverage ===
  # How much drive is behind every number below. Never flags - it sets how much this row is worth.
  r["log_min"] = float((grid[-1] - grid[0]) / 60.0) if len(grid) > 1 else 0.0
  r["engaged_min"] = float(active.sum() * dt / 60.0)
  if econ_t and len(grid):
    econ_t_arr = np.asarray(econ_t, dtype=float)
    econ_v_arr = np.asarray(econ_v, dtype=float)
    order = np.argsort(econ_t_arr, kind="mergesort")
    econ_t_arr = econ_t_arr[order]
    econ_v_arr = econ_v_arr[order]
    ix = np.searchsorted(econ_t_arr, grid, side="right") - 1
    safe_ix = np.maximum(ix, 0)
    econ_fresh = (ix >= 0) & ((grid - econ_t_arr[safe_ix]) <= ECON_STATUS_MAX_AGE_S)
    held = np.where(econ_fresh, econ_v_arr[safe_ix], 0.0)
    r["econ_engaged_min"] = float((active & econ_fresh & (held > 0.5)).sum() * dt / 60.0)
  else:
    r["econ_engaged_min"] = None
  r["engaged_frac"] = float(active.mean()) if len(active) else 0.0
  r["engaged_mi"] = float(np.nansum(vego[active]) * dt / 1609.34) if active.sum() else 0.0
  r["vego_max"] = float(np.nanmax(vego)) if len(vego) else 0.0
  thin = r["engaged_min"] < THIN_ENGAGED_MIN
  if thin:
    r["notes"].append(f"LIMITED RATE EXPOSURE: {r['engaged_min']:.1f} min engaged; " +
                      "rate-based checks are reported but not graded. Individual events remain evidence.")

  # Vehicle tracking uses the car-port input; plan tracking uses longcontrol's exact consumed input.
  # Older ledger rows may use publication timing. Reference coverage identifies resolved cycles.
  r["track_rms"] = float(np.sqrt(np.nanmean((aego[pid] - cc_accel[pid]) ** 2))) if pid.sum() > 10 else None
  matched_plan = active & np.isfinite(atarget)
  r["plan_reference_active_frames"] = int(matched_plan.sum())
  r["plan_reference_active_frac"] = float(matched_plan.sum() / active.sum()) if active.any() else None
  if np.any(active & ~matched_plan):
    r["notes"].append("Plan diagnostics exclude active cycles without a matched consumed-plan reference.")
  matched_pid = pid & matched_plan
  r["track_rms_plan"] = float(np.sqrt(np.nanmean((aego[matched_pid] - atarget[matched_pid]) ** 2))) if matched_pid.sum() > 10 else None
  r["plan_override_rms"] = float(np.sqrt(np.mean((atarget[matched_pid] - cc_accel[matched_pid]) ** 2))) if matched_pid.sum() > 10 else None

  # Passthrough should now hold in both domains. Preserve the historical gas-domain metric by
  # excluding frames where an older controller added material braking.
  brake_added = wire < (cc_accel - 0.02)
  gas_dom = active & ~brake_added
  if gas_dom.sum() > 10:
    r["passthrough_rms"] = float(np.sqrt(np.nanmean((wire[gas_dom] - cc_accel[gas_dom]) ** 2)))
  else:
    r["passthrough_rms"] = None

  is_ody = platform == ODYSSEY
  if is_ody:
    # Diagnostic only: isolate sustained, no-lead cruise speed error while the upstream planner
    # allows throttle. This makes the level-road follow-up reproducible without turning a grade
    # response into an opendbc verdict.
    r.update(under_set_speed_metrics(
      grid, cc_set_speed, vego, cc_accel, aego, cc_pitch, active,
      cc_speed_visible > 0.5, cruise_plan, allow_throttle, has_lead,
      gaspressed, brakepressed,
      speed_min=FOLLOW_MIN_VEGO,
      gap_min=UNDER_SET_SPEED_GAP_MIN,
      gap_max=UNDER_SET_SPEED_GAP_MAX,
      request_min=UNDER_SET_SPEED_REQUEST_MIN,
      min_episode_s=UNDER_SET_SPEED_MIN_EPISODE_S,
    ))
  learner_telemetry = is_ody and _has_learner_telemetry(provenance.get("opendbc_commit"))
  if learner_telemetry and active.sum() > 10:
    g = gas_output[active]
    r["gasf_eff_mean"] = float(np.nanmean(g))
    r["gasf_eff_min"] = float(np.nanmin(g))
    r["gasf_eff_max"] = float(np.nanmax(g))
    n = max(1, len(g) // 10)
    r["gasf_drift"] = float(np.nanmean(g[-n:]) - np.nanmean(g[:n]))
    w = brake_output[active]
    r["windf_mean"] = float(np.nanmean(w))
    r["windf_max"] = float(np.nanmax(w))
    highway = active & (vego > 20.0)
    r["windf_floor_frac_highway"] = (float(np.nanmean(brake_output[highway] <= WINDF_FLOOR + WINDF_FLOOR_EPS))
                                     if highway.sum() > 50 else None)
  else:
    for k in ("gasf_eff_mean", "gasf_eff_min", "gasf_eff_max", "gasf_drift", "windf_mean", "windf_max",
              "windf_floor_frac_highway"):
      r[k] = None
    if is_ody and not learner_telemetry:
      r["notes"].append("learner state unavailable: carOutput gas/brake are actuator outputs")

  # crashes: a managed DRIVING process dying (tune-evidence.md: controlsd death -> relayMalfunction,
  # three layers down). The specific signal is an errorLogMessage whose JSON `msg == "crash"`
  # (the manager's crash report). Do NOT substring-match "crash"/"exc_info": that false-flags
  # any caught exception a background daemon logs - e.g. route 00000005 logged
  # athenad.ws_recv.exception (WebSocketConnectionClosedException, the LTE flapping in the
  # ody-modem-not-ours memory note), a networking event with zero bearing on driving. Verified
  # msg=='crash' count on that route was 0. We also record WHICH process, so a real hit says
  # what died rather than just a count.
  crashes = 0
  crashed_procs = []
  for m in msgs:
    if m.which() == "errorLogMessage":
      txt = m.errorLogMessage or ""
      try:
        d = json.loads(txt)
      except Exception:
        continue
      if d.get("msg") == "crash":
        crashes += 1
        proc = d.get("ctx", {}).get("daemon") or d.get("name") or d.get("filename") or "?"
        crashed_procs.append(str(proc))
  r["crashes"] = crashes
  r["crashed_procs"] = crashed_procs

  # Pedal presses are inspection leads; command context and driver intent establish the cause.
  r.update(pedal_intervention_metrics(
    grid, active, t_cs, cs_gaspressed, cs_brakepressed, lookback_s=TAKEOVER_LOOKBACK_S,
  ))
  per10 = r["engaged_min"] / 10.0
  r["override_rate"] = float(r["override_events"] / per10) if per10 > 0 else 0.0
  r["takeover_rate"] = float(r["takeover_events"] / per10) if per10 > 0 else 0.0
  r["thin_sample"] = bool(thin)

  # === interface accel rail saturation ===
  # wire is already clipped to the Bosch rails, so equality with a rail means the planner asked
  # for more authority than the interface has. Distinct from every convergence metric: tracking
  # error can look fine while we sit pinned, because aTarget itself was never deliverable.
  # The rails are Honda Bosch values, so this check is meaningless off-platform.
  if is_ody and active.sum() > 10:
    r["rail_hi_frac"] = float((active & (wire >= HondaParams.BOSCH_ACCEL_MAX - RAIL_EPS)).sum() / active.sum())
    r["rail_lo_frac"] = float((active & (wire <= HondaParams.BOSCH_ACCEL_MIN + RAIL_EPS)).sum() / active.sum())

  # === watchlist symptoms (Odyssey telemetry semantics) ===
  cmd_smooth = _causal_lpf(cc_accel, dt, JERK_SMOOTH_TAU)

  # (2. pitch-transition lag REMOVED 2026-07-29. It measured aEgo vs aTarget through grade
  #  changes - a closed-loop outcome with Honda's ECU inside it, not our command fidelity. It
  #  flagged 0 of 5 substantial drives and could not have caught the real grade defect, which is
  #  on the command side and now lives in _following's downhill breakout.)

  # 3. creep at stop -> creep comp (but NOT Ford-style subtraction on Bosch; see tune-evidence.md)
  creep = active & (vego < CREEP_VEGO) & (cc_accel <= 0.0) & (aego > CREEP_AEGO)
  # longest sustained run
  run, best = 0, 0
  for c in creep:
    run = run + 1 if c else 0
    best = max(best, run)
  r["creep_frames"] = int(best)

  # 4. controller-input brake-onset jerk, retained as context for wire-side shaping.
  #    Differentiate over a ~0.1s window (central slope) rather than adjacent frames, so a
  #    50Hz command sampled at 100Hz doesn't manufacture jerk (the aliasing tune-evidence.md warned
  #    about). A bind must be sustained JERK_BIND_MIN_RUN frames to count.
  if r["qlog_fallback"]:
    # One sample per JERK_WIN_S at 10Hz - there is no window to differentiate over. Record None
    # rather than a number, so the ledger cannot present decimated data as a measurement.
    r["jerk_binds"] = r["jerk_onsets"] = r["jerk_max"] = None
  else:
    jerk = _jerk(cmd_smooth, dt, active)
    over_cap = jerk < -BRAKE_ONSET_JERK
    binds, run = 0, 0
    for o in over_cap:
      run = run + 1 if o else 0
      if run == JERK_BIND_MIN_RUN:
        binds += 1
    onset = jerk < -0.5
    onsets = int(np.sum(np.diff(onset.astype(int)) == 1))
    r["jerk_binds"] = int(binds)
    r["jerk_onsets"] = onsets
    r["jerk_max"] = float(-np.min(jerk)) if len(jerk) else 0.0   # peak sustained -jerk, for context

  # 4b. WIRE jerk - the A/B metric for brake-onset smoothing (added 2026-07-26).
  #     The check above differentiates cc_accel, which is the CarController's input and therefore an
  #     INPUT to the car controller: it answers "would a jerk cap bind?", and it reads identically
  #     no matter what our carcontroller does. The brake-onset experiment rate-limits ACCEL_COMMAND,
  #     i.e. the WIRE - so only this metric can show whether the experiment did anything. Same
  #     smoothing/window/edge-gating so the two are directly comparable, and the difference between
  #     them is exactly the shaping our controller applied.
  if r["qlog_fallback"]:
    r["wire_jerk_max"] = r["wire_jerk_p99"] = r["wire_jerk_onset_mean"] = r["wire_jerk_onsets"] = None
  else:
    wire_smooth = _causal_lpf(wire, dt, JERK_SMOOTH_TAU)
    wjerk = _jerk(wire_smooth, dt, active)
    r["wire_jerk_max"] = float(-np.min(wjerk)) if len(wjerk) else 0.0
    r["wire_jerk_p99"] = float(-np.percentile(wjerk, 1)) if len(wjerk) else 0.0
    # Onset-only mean: average commanded jerk over frames where the wire is actually deepening
    # brake. Historical replay quoted -0.78 -> -0.40 m/s^3 for an earlier shaper.
    deepening = active & (wjerk < -0.5)
    r["wire_jerk_onset_mean"] = float(np.mean(wjerk[deepening])) if deepening.sum() > 10 else 0.0
    r["wire_jerk_onsets"] = int(np.sum(np.diff(deepening.astype(int)) == 1))

  # === tuning-quality tests (2026-07-24) ===
  if is_ody:
    # 5. MODEL-FOLLOWING FIDELITY. Replaced the old whole-drive `domain chatter` count
    #    2026-07-29. That metric asked "how often did the domain flip?", which conflates flips the
    #    plan asked for with flips we invented, and averaged the answer over a whole drive - so a
    #    defect concentrated on descents (10-66 toggles/min) vanished into a 2.4/min average.
    #    These ask the only question the car port is accountable for: did the wire carry what the
    #    CarController was asked? See _following.
    following = _following(msgs, grid, cc_accel, active, pid, cc_pitch, vego, gaspressed,
                           brakepressed, aego,
                           gas_output if learner_telemetry else None,
                           brake_output if learner_telemetry else None,
                           dt, (cc_stopping > 0.5) & active,
                           provenance.get("opendbc_commit"),
                           cruise_plan, allow_throttle, has_lead)
    r.update(following)
    if not following.get("domain_model_valid"):
      r["notes"].append(f"DOMAIN MODEL SUPPRESSED: {following.get('domain_model_note')}")

  # device thermal - platform-independent, and survives qlog (deviceState is undecimated)
  r.update(_thermal(msgs))
  # real wall-clock start, so the cross-drive advisory can tell a park from a pit stop
  r.update(_wall_start(msgs))
  return r


def _wall_start(msgs):
  """Unix time the drive started, in seconds. Needed to tell a solar soak from leftover heat.

  Do NOT use initData.wallTimeNanos: the device boots with an unsynced RTC, so routes 00000015 and
  00000016 - which are actually an hour apart - both report 2026-06-05 10:37:02 there, 0.7s apart.
  The `clocks` stream carries the same field but keeps publishing after NTP corrects it, so anchor
  on the LAST clocks sample and back-compute the start from elapsed monotonic time."""
  first_mono = None
  last_mono = last_wall = None
  for m in msgs:
    if first_mono is None:
      first_mono = m.logMonoTime
    if m.which() == "clocks" and m.clocks.wallTimeNanos:
      last_mono, last_wall = m.logMonoTime, m.clocks.wallTimeNanos
  if last_wall is None or first_mono is None:
    return {"start_wall": None}
  return {"start_wall": float((last_wall - (last_mono - first_mono)) / 1e9)}


def _thermal(msgs):
  """Device thermal health from deviceState. Platform-independent. deviceState is 2Hz with qlog
  decimation 1, so this survives a qlog route intact - unlike the rate-dependent control metrics.
  Empty dict if no deviceState."""
  mx, offroad_equiv = [], []
  for m in msgs:
    if m.which() == "deviceState":
      d = m.deviceState
      if d.maxTempC:
        mx.append(float(d.maxTempC))
      # openpilot's own offroad gate uses max(memory, cpu, gpu) and deliberately EXCLUDES pmic,
      # so reproduce that exactly rather than reusing maxTempC (which includes pmic).
      parts = [float(d.memoryTempC or 0.0)]
      parts += [float(x) for x in (d.cpuTempC or [])]
      parts += [float(x) for x in (d.gpuTempC or [])]
      p = max(parts) if parts else 0.0
      if p > 0:
        offroad_equiv.append(p)
  if len(mx) < 10:
    return {}
  a = np.array(mx)
  r = {"temp_present": True,
       "temp_max": float(a.max()),
       "temp_median": float(np.median(a)),
       "temp_p95": float(np.percentile(a, 95)),
       # Soak proxy: the device's temperature at power-on, before load/fan have acted. A parked
       # device logs nothing (loggerd is onroad-only), so this is the only window onto how hot the
       # car left it.
       "temp_start": float(a[0]),
       "temp_frac_over_danger": float(np.mean(a > TEMP_OFFROAD_DANGER)),
       "temp_headroom": float(TEMP_CRITICAL - a.max())}
  if offroad_equiv:
    g = np.array(offroad_equiv)
    r["temp_offroad_equiv_max"] = float(g.max())    # what the 75C offroad gate would have seen
    r["temp_offroad_equiv_start"] = float(g[0])
  return r


def _honda_control_cycles(msgs):
  """Pair Honda controller calls with card's sampled control/state, in native clock order."""
  latest_control = sampled_control = sampled_state = None
  messages = sorted((m for m in msgs if m.which() in ("carControl", "carState", "sendcan")), key=lambda m: m.logMonoTime)
  for message in messages:
    kind = message.which()
    if kind == "carControl":
      latest_control = message.carControl
    elif kind == "carState":
      sampled_state = message.carState
      sampled_control = latest_control
    elif kind == "sendcan" and sampled_control is not None and sampled_state is not None:
      if any(frame.address in (0xE4, 0x194, 0x1DF) for frame in message.sendcan):
        yield message.logMonoTime, sampled_control, sampled_state, message.sendcan


def _following(msgs, grid, requested, active, pid, pitch, vego, gaspressed, brakepressed,
               aego, gasfactor, windfactor, dt, stop_state, opendbc_commit,
               cruise_plan, allow_throttle, has_lead):
  """DID THE CAR PORT FOLLOW ITS INPUT? - the question it is directly accountable for.

  controlsd passes carControl.actuators.accel into CarController.update; we put ACCEL_COMMAND on
  the wire. Any gap between those exact handoff signals is ours and nothing upstream can explain
  it. Compare native ACC_CONTROL packets with their consumed input. Retain every controller
  call for source-model filter history; physical/domain readouts keep their existing grid.

  Deliberately measures the BRAKE domain, which the historical `passthrough_rms` excluded. Exact
  source mapping retains the wider legacy threshold for revisions that intentionally modify the
  command below 3 m/s or during the bounded road-speed onset arm; only raw revisions are held to
  the tighter passthrough threshold.

  Returns brake-domain following error, positive-request domain exposure, lifecycle regressions,
  and BRAKE_REQUEST transition metrics.
  """
  source_commit = (opendbc_commit or "")[:12]
  out = {"overshoot_frac": None, "addon_mean": None, "honda_bite_frac": None,
         "follow_brake_rms": None, "follow_brake_mean": None, "follow_gas_rms": None,
         "follow_brake_cycles": 0, "follow_gas_cycles": 0,
         "brake_expected_wire_rms": None, "brake_expected_wire_mean": None,
         "brake_translation_sec": None, "brake_translation_delta_median": None,
         "brake_translation_delta_min": None, "brake_translation_delta_max": None,
         "gas_achieved_sec": None, "gas_achieved_rms": None,
         "gas_achieved_error_mean": None, "gas_achieved_under_median": None,
         "gas_achieved_under_frac": None, "gas_achieved_request_abs_median": None,
         "gas_achieved_speed_median": None,
         "brake_achieved_sec": None, "brake_achieved_rms": None,
         "brake_achieved_error_mean": None, "brake_achieved_under_median": None,
         "brake_achieved_under_frac": None, "brake_achieved_request_abs_median": None,
         "brake_achieved_speed_median": None,
         "brake_domain_frac": None, "coast_domain_frac": None,
         "coast_domain_sec": None, "coast_domain_events": None,
         "sign_disagree_frac": None, "sign_disagree_worst": None,
         "sign_disagree_downhill_frac": None, "sign_disagree_non_grade_frac": None,
         "sign_disagree_non_grade_worst": None, "sign_disagree_transition_frames": None,
         "brake_release_hold_sec": None, "brake_release_hold_events": None,
         "brake_release_hold_max": None, "brake_release_hold_force_margin_mean": None,
         "brake_release_hold_request_mean": None, "brake_release_hold_tracking_mean": None,
         "mild_negative_release_events": None, "mild_negative_release_rebrake_1s": None,
         "mild_negative_release_gas_reentry_1s": None,
         "mild_negative_release_post_error_0p6_mean": None,
         "mild_negative_release_details": [],
         "sign_disagree_sec": None, "sign_disagree_events": None, "sign_disagree_longest": None,
         "sign_disagree_withheld_integral": None, "sign_disagree_withheld_worst": None,
         "low_speed_conflict_sec": None, "low_speed_conflict_events": None,
         "low_speed_conflict_worst": None,
         "reengagement_events": None, "reengagement_stale_sec": None,
         "reengagement_stale_events": None, "reengagement_stale_worst": None,
         "gas_handoff_events": None, "gas_handoff_max": None,
         "gas_reentry_pulse_events": None, "gas_reentry_pulse_short_events": None,
         "gas_reentry_pulse_tiny_events": None,
         "gas_reentry_pulse_tiny_short_events": None,
         "gas_reentry_pulse_duration_median": None,
         "gas_reentry_pulse_tiny_duration_median": None,
         "gas_reentry_pulse_entry_request_max": None,
         "uphill_near_zero_gas_exposure_sec": None,
         "uphill_near_zero_gas_step_events": None,
         "uphill_near_zero_gas_step_median": None,
         **uphill_negative_gas_tracking_metrics(
           [], [], [], [], [], [], [], [], [], [], gas_inactive=GAS_INACTIVE),
         **uphill_tracking_bin_metrics([], [], [], [], [], [], [], [], [], [], [], [], [], []),
         "active_zero_gas_sec": None, "active_zero_gas_events": None,
         "active_zero_gas_short_events": None, "active_zero_gas_longest": None,
         "active_zero_gas_request_min": None, "active_zero_gas_request_max": None,
         "active_zero_gas_response_error_mean": None,
         "active_zero_gas_response_error_rms": None,
         "negative_request_gas_sec": None, "negative_request_gas_events": None,
         "negative_request_gas_longest": None, "negative_request_gas_request_min": None,
         "gas_bridge_sec": None, "gas_bridge_events": None, "gas_bridge_longest": None,
         "gas_bridge_request_min": None, "gas_bridge_request_max": None,
         "gas_bridge_response_error_mean": None, "gas_bridge_response_error_median": None,
         "gas_bridge_response_error_rms": None, "gas_bridge_felt_jerk_rms": None,
         "gas_bridge_felt_jerk_p95": None, "gas_bridge_brake_overlap_sec": None,
         "gas_bridge_low_speed_sec": None, "gas_bridge_exit_events": None,
         "gas_bridge_exit_jerk_median": None, "gas_bridge_exit_jerk_p90": None,
         "gas_bridge_event_details": [],
         "gas_release_band_gas_sec": None, "gas_release_band_gas_events": None,
         "gas_release_band_gas_error_mean": None,
         "gas_release_band_coast_sec": None, "gas_release_band_coast_events": None,
         "gas_release_band_coast_error_mean": None,
         "gas_release_band_coast_error_median": None,
         "gas_release_band_coast_error_rms": None,
         "gas_release_band_gas_speed_median": None,
         "gas_release_band_gas_pitch_median": None,
         "gas_release_band_coast_speed_median": None,
         "gas_release_band_coast_pitch_median": None,
         "direct_gas_to_brake": None, "direct_brake_to_gas": None,
         "brake_toggle_edges": None, "brake_toggle_per_min": None,
         "brake_toggle_max_10s": None, "brake_toggle_min_gap": None,
         "brake_episode_count": None, "brake_episode_duration_median": None,
         "brake_episode_ramp80_median": None, "brake_episode_onset_jerk_median": None,
         "downhill_brake_episode_count": None,
         "downhill_brake_episode_duration_median": None,
         "downhill_brake_episode_ramp80_median": None,
         "felt_jerk_rms": None, "cmd_jerk_rms": None, "felt_jerk_p99": None,
         "harshness_ratio": None, "felt_jerk_brake": None, "felt_jerk_gas": None,
         "stop_lurch_worst": None, "stop_lurch_excess": None,
         "stop_lurch_request": None, "stop_lurch_wire": None, "stop_lurch_speed": None,
         "stop_jerk_worst": None, "stop_sec": None,
         "downhill_min": None, "downhill_toggles_per_min": None,
         "descent_hold_episodes": None, "descent_hold_sec": None, "descent_hold_longest": None,
         "domain_model_valid": False, "domain_model_note": None,
         "brake_passthrough_expected": False,
         "windf_shadow_eligible_min": None, "windf_shadow_start": None,
         "windf_shadow_end": None, "windf_shadow_min": None, "windf_shadow_max": None,
         "windf_shadow_drift": None, "windf_shadow_floor_frac": None,
         "windf_shadow_error_mean": None, "windf_shadow_error_rms": None,
         "level_positive_sec": None, "level_positive_events": None,
         "level_positive_longest": None, "level_positive_request_median": None,
         "level_positive_aego_median": None, "level_positive_response_error_mean": None,
         "level_positive_response_error_rms": None, "level_positive_wire_rms": None,
         "level_positive_pitch_median": None}
  try:
    from opendbc.can.parser import CANParser
    cp = CANParser(ODYSSEY_PT_DBC, [("ACC_CONTROL", 0)], 1)
    inputs = []
    for timestamp, control, state, batch in _honda_control_cycles(msgs):
      row = [timestamp / 1e9, float(control.actuators.accel), float(state.aEgo), float(state.vEgo),
             float(control.orientationNED[1]) if len(control.orientationNED) == 3 else np.nan,
             bool(control.longActive), str(control.actuators.longControlState) == "pid",
             bool(state.gasPressed), bool(state.brakePressed), np.nan, np.nan, np.nan]
      # Odd controller calls still update the pitch filter, but emit no ACC packet.
      frames = [(f.address, f.dat, f.src) for f in batch if f.address == 0x1DF and f.src == 1]
      if frames and 0x1DF in cp.update([(timestamp, frames)]):
        v = cp.vl["ACC_CONTROL"]
        row[9:] = [int(v["BRAKE_REQUEST"]), float(v["GAS_COMMAND"]), float(v["ACCEL_COMMAND"])]
      inputs.append(row)
  except Exception:
    return out
  if not inputs:
    return out
  inputs = np.asarray(inputs, dtype=float)
  valid_acc = np.isfinite(inputs[:, 11])
  cycle = inputs[valid_acc]
  if len(cycle) < 50:
    return out
  t, br, gas, ac = cycle[:, 0], cycle[:, 9], cycle[:, 10], cycle[:, 11]
  # A long qlog route still has thousands of sendcan frames, so a count check passes while the
  # data is far too sparse to see a toggle. Gate on rate instead.
  if _rate(t) < SENDCAN_RATE_MIN:
    return out
  # ACC_CONTROL is a discrete held command, not a ramp between samples. A linear interpolation
  # created half-on brake bits and gas values that never existed on the bus.
  BR = _hold_last(grid, t, br) > 0.5
  AC = _hold_last(grid, t, ac)
  GAS = _hold_last(grid, t, gas)
  eng_all, vego_all = active.copy(), vego     # keep un-gated masks for stop/start metrics

  out.update(level_positive_response_metrics(
    grid, requested, aego, AC, vego, pitch, active, cruise_plan, allow_throttle, has_lead,
    gaspressed, brakepressed,
    speed_min=FOLLOW_MIN_VEGO,
    pitch_abs_max=LEVEL_RESPONSE_PITCH_MAX,
    request_min=LEVEL_RESPONSE_REQUEST_MIN,
    min_episode_s=LEVEL_RESPONSE_MIN_EPISODE_S,
  ))

  # CUSTOM TOOLING: lifecycle metrics live in a pure array function so synthetic golden traces
  # can prove the one-frame transport allowance, stale re-engagement detection, and gas handoff
  # measurement independently of CAN parsing and ledger mutation.
  out.update(command_transition_metrics(
    grid, requested, eng_all, vego_all, brakepressed, BR, GAS, AC,
    low_speed_vego=LOW_SPEED_DOMAIN_VEGO,
    request_threshold=SIGN_DISAGREE_REQUEST,
    command_period_s=CAN_COMMAND_PERIOD_S,
    reengage_window_s=REENGAGE_WINDOW_S,
    gas_inactive=GAS_INACTIVE,
  ))
  out.update(gas_reentry_pulse_metrics(
    grid, requested, eng_all, vego_all, BR, brakepressed, GAS,
    low_speed_vego=LOW_SPEED_DOMAIN_VEGO,
    gas_inactive=GAS_INACTIVE,
    entry_request_max=GAS_REENTRY_PULSE_ENTRY_MAX,
    short_duration_s=GAS_REENTRY_PULSE_MAX_S,
    entry_window_s=GAS_REENTRY_PULSE_ENTRY_WINDOW_S,
  ))
  out.update(uphill_near_zero_gas_step_metrics(
    grid, requested, eng_all, vego_all, pitch, BR, brakepressed, GAS,
    speed_min=UPHILL_GAS_STEP_SPEED_MIN,
    pitch_min=UPHILL_GAS_STEP_PITCH_MIN,
    pitch_max=UPHILL_GAS_STEP_PITCH_MAX,
    request_abs_max=UPHILL_GAS_STEP_REQUEST_ABS_MAX,
    request_delta_max=UPHILL_GAS_STEP_REQUEST_DELTA_MAX,
    gas_delta_min=UPHILL_GAS_STEP_COMMAND_DELTA_MIN,
  ))
  out.update(uphill_negative_gas_tracking_metrics(
    grid, requested, aego, vego_all, pitch, pid, gaspressed, brakepressed, BR, GAS,
    gas_inactive=GAS_INACTIVE,
  ))
  out.update(uphill_tracking_bin_metrics(
    grid, requested, aego, AC, vego, pitch, active, cruise_plan, allow_throttle,
    has_lead, gaspressed, brakepressed, BR, GAS,
  ))
  out.update(active_zero_gas_metrics(
    grid, requested, aego, eng_all, vego_all, BR, brakepressed, GAS,
    low_speed_vego=LOW_SPEED_DOMAIN_VEGO,
    short_duration_s=ACTIVE_ZERO_GAS_SHORT_S,
    dt=dt,
  ))
  out.update(negative_request_gas_metrics(
    grid, requested, eng_all, vego_all, brakepressed, BR, GAS,
    low_speed_vego=LOW_SPEED_DOMAIN_VEGO,
    request_threshold=NEGATIVE_REQUEST_GAS_THRESHOLD,
    gas_inactive=GAS_INACTIVE,
    dt=dt,
  ))
  out.update(negative_live_gas_bridge_metrics(
    grid, requested, aego, eng_all, vego_all, BR, brakepressed, GAS,
    low_speed_vego=LOW_SPEED_DOMAIN_VEGO,
    bridge_entry_min=ODYSSEY_GAS_BRIDGE_ENTRY,
    bridge_command=ODYSSEY_GAS_BRIDGE_COMMAND,
    gas_inactive=GAS_INACTIVE,
    smooth_tau=JERK_SMOOTH_TAU,
    jerk_window_s=JERK_WIN_S,
    dt=dt,
  ))
  out.update(gas_release_band_metrics(
    grid, requested, aego, eng_all, vego_all, pitch, brakepressed, BR, GAS,
    speed_min=GAS_RELEASE_BAND_SPEED_MIN,
    speed_max=GAS_RELEASE_BAND_SPEED_MAX,
    request_min=GAS_RELEASE_BAND_REQUEST_MIN,
    request_max=GAS_RELEASE_BAND_REQUEST_MAX,
    min_episode_s=GAS_RELEASE_BAND_MIN_EPISODE_S,
    gas_inactive=GAS_INACTIVE,
  ))
  out.update(brake_episode_metrics(
    grid, aego, BR, eng_all, brakepressed, vego_all, pitch,
    min_speed=LOW_SPEED_DOMAIN_VEGO,
    downhill_pitch=DOWNHILL_PITCH,
    min_duration_s=0.3,
    smooth_tau=JERK_SMOOTH_TAU,
    jerk_window_s=JERK_WIN_S,
  ))

  # Read-only candidate learner: unlike the live learner, this advances only while a real gas
  # command is on the wire and the plant is in a steady, unsaturated identification window. It
  # replays on frozen response, so report convergence/exposure but never claim ride-quality gain.
  base_drag = np.interp(vego_all, SHADOW_WIND_SPEED_BP, SHADOW_WIND_DRAG_V)
  out.update(shadow_windfactor_metrics(
    grid, requested, aego, vego_all, pitch, pid, gaspressed, brakepressed, BR, GAS,
    gas_inactive=GAS_INACTIVE,
    gas_max=SHADOW_WIND_GAS_MAX,
    accel_min=HondaParams.BOSCH_ACCEL_MIN,
    accel_max=HondaParams.BOSCH_ACCEL_MAX,
    base_drag=base_drag,
    initial_windfactor=SHADOW_WIND_INITIAL,
    windfactor_min=WINDF_FLOOR,
    windfactor_max=WINDF_CLIP,
    learn_divisor=SHADOW_WIND_LEARN_DIVISOR,
    update_period_s=SHADOW_WIND_UPDATE_PERIOD_S,
    min_speed=SHADOW_WIND_MIN_VEGO,
    steady_accel=SHADOW_WIND_STEADY_AEGO,
    steady_pitch_rate=SHADOW_WIND_STEADY_PITCH_RATE,
    accel_rail_margin=SHADOW_WIND_ACCEL_RAIL_MARGIN,
    gas_rail_margin=SHADOW_WIND_GAS_RAIL_MARGIN,
  ))

  # Gate to frames where following is even a meaningful question: moving, and the driver's foot
  # off the brake. Without the speed gate the standstill hold dominates - at a stop the request dives
  # while ACCEL_COMMAND sits on the stopping rail, which is correct behavior but reads as a
  # ~0.9 RMS "following error" and swamps the real signal (measured: 0.93 ungated vs 0.070 gated
  # on route 0000002f). Stopping is the planner's business anyway - see tune-evidence.md.
  active = active & (vego > FOLLOW_MIN_VEGO) & ~brakepressed
  if active.sum() < 200:
    return out

  eng_min = max(1e-3, active.sum() * dt / 60.0)
  bd = active & BR
  gd = active & ~BR & (GAS > GAS_INACTIVE)
  cd = active & ~BR & (GAS <= GAS_INACTIVE)
  out["brake_domain_frac"] = float(bd.sum() / active.sum())
  out["coast_domain_frac"] = float(cd.sum() / active.sum())
  out["coast_domain_sec"] = float(cd.sum() * dt)
  out["coast_domain_events"] = int(np.sum(np.diff(cd.astype(np.int8), prepend=0) == 1))
  wire_active = ((cycle[:, 5] > .5) & (cycle[:, 3] > FOLLOW_MIN_VEGO) &
                 (cycle[:, 8] < .5) & np.isfinite(cycle[:, 1]))
  wire_gas = wire_active & (cycle[:, 9] < .5) & (cycle[:, 10] > GAS_INACTIVE)
  wire_brake = wire_active & (cycle[:, 9] > .5)
  out["follow_gas_cycles"] = int(wire_gas.sum())
  out["follow_brake_cycles"] = int(wire_brake.sum())
  wire_error = cycle[:, 11] - cycle[:, 1]
  # Attribute added braking to consumed input and verified CAN, not interpolated carOutput.
  braking = ((cycle[:, 5] > .5) & (cycle[:, 6] > .5) & (cycle[:, 8] < .5) &
             (cycle[:, 9] > .5) & (cycle[:, 1] < -.3))
  if source_commit in LOW_SPEED_BRAKE_PID_COMMITS:
    braking &= ~((cycle[:, 3] > 1e-3) & (cycle[:, 3] < 3.))
  if braking.sum() * CAN_COMMAND_PERIOD_S > 20 * dt:
    already_past = cycle[:, 2] < cycle[:, 1] - OVERSHOOT_MARGIN
    out["overshoot_frac"] = float(np.mean(((wire_error < -.05) & already_past)[braking]))
    out["addon_mean"] = float(np.mean(wire_error[braking]))
    # Achieved excess is a response readout, not proof of friction-brake actuation.
    out["honda_bite_frac"] = float(np.mean((cycle[:, 2] - cycle[:, 11] < -.3)[braking]))
  # Preserve the existing exposure duration when moving from the control grid to 50 Hz CAN.
  if wire_gas.sum() * CAN_COMMAND_PERIOD_S > 50 * dt:
    out["follow_gas_rms"] = float(np.sqrt(np.mean(wire_error[wire_gas] ** 2)))
  if wire_brake.sum() * CAN_COMMAND_PERIOD_S > 50 * dt:
    out["follow_brake_rms"] = float(np.sqrt(np.mean(wire_error[wire_brake] ** 2)))
    out["follow_brake_mean"] = float(np.mean(wire_error[wire_brake]))
    expected_brake, translated, has_translation = _expected_brake_command(
      source_commit, inputs[:, 1], inputs[:, 3], inputs[:, 4], inputs[:, 6] > .5, inputs[:, 9] > .5, DT_CTRL,
      gas_pressed=inputs[:, 7] > .5, brake_pressed=inputs[:, 8] > .5,
    )
    if has_translation:
      expected_brake, translated = expected_brake[valid_acc], translated[valid_acc]
      expected_error = cycle[:, 11] - expected_brake
      out["brake_expected_wire_rms"] = float(np.sqrt(np.mean(expected_error[wire_brake] ** 2)))
      out["brake_expected_wire_mean"] = float(np.mean(expected_error[wire_brake]))
      translated &= wire_brake
      out["brake_translation_sec"] = float(translated.sum() * CAN_COMMAND_PERIOD_S)
      if translated.any():
        delta = expected_brake[translated] - cycle[:, 1][translated]
        out["brake_translation_delta_median"] = float(np.median(delta))
        out["brake_translation_delta_min"] = float(np.min(delta))
        out["brake_translation_delta_max"] = float(np.max(delta))

  # The wire checks above locate car-port divergence. These separate achieved-response readouts
  # answer the road question for each domain without averaging gas and brake together. Driver gas
  # overrides are excluded; the earlier active gate already excludes driver braking.
  clean = ~gaspressed
  for prefix, domain in (("gas", gd & clean), ("brake", bd & clean)):
    metrics = domain_achieved_following_metrics(requested, aego, vego_all, domain, dt)
    out.update({f"{prefix}_{name}": value for name, value in metrics.items()})

  # A positive request can lead the held 50 Hz command by one period. Keep transport skew visible
  # while grading only disagreement that survives the command-period grace.
  out.update(sign_disagreement_metrics(
    requested, AC, BR, active, pitch,
    request_threshold=SIGN_DISAGREE_REQUEST,
    downhill_pitch=DOWNHILL_PITCH,
    dt=dt,
    transition_grace_s=CAN_COMMAND_PERIOD_S,
  ))

  switch_accel, entry_threshold, model_valid, model_note = _domain_model(
    opendbc_commit, requested, vego_all, pitch, windfactor, dt,
  )
  out["domain_model_valid"] = model_valid
  out["domain_model_note"] = model_note
  out["brake_passthrough_expected"] = _brake_passthrough_expected(source_commit)
  if model_valid:
    out.update(brake_release_hold_metrics(
      switch_accel, entry_threshold, requested, aego, BR, active,
      dt=dt,
    ))
  if model_valid and (source_commit in RESPONSE_QUALIFIED_BRAKE_RELEASE_COMMITS or _is_current_mild_creep_commit(source_commit)):
    if len(cycle) >= 2:
      _, cycle_entry, cycle_model_valid, _ = _domain_model(
        opendbc_commit, cycle[:, 1], cycle[:, 3], cycle[:, 4], np.ones(len(cycle)),
        float(np.median(np.diff(cycle[:, 0]))))
      if cycle_model_valid:
        releases = mild_negative_brake_release_events(
          cycle[:, 0], cycle[:, 1], cycle[:, 2], cycle[:, 3], cycle[:, 4],
          cycle[:, 5], cycle[:, 6], cycle[:, 7], cycle[:, 8], cycle[:, 9], cycle[:, 10],
          gas_inactive=GAS_INACTIVE, entry_threshold=cycle_entry)
        post_errors = [row["post_error_0p6"] for row in releases if row["post_error_0p6"] is not None]
        out["mild_negative_release_events"] = len(releases)
        out["mild_negative_release_rebrake_1s"] = sum(row["rebrake_s"] is not None for row in releases)
        out["mild_negative_release_gas_reentry_1s"] = sum(row["gas_reentry_s"] is not None for row in releases)
        out["mild_negative_release_post_error_0p6_mean"] = float(np.mean(post_errors)) if post_errors else None
        out["mild_negative_release_details"] = releases

  # Transmitted request edges nominate domain events. Received brake feedback and vehicle
  # motion must establish whether they represent actuator cycling or harshness.
  brake_edges = _physical_edges(BR, active)
  brake_edge_times = grid[brake_edges]
  out["brake_toggle_edges"] = int(len(brake_edges))
  out["brake_toggle_per_min"] = float(len(brake_edges) / eng_min)
  out["brake_toggle_max_10s"] = int(
      _max_edges_in_window(brake_edge_times, BRAKE_TOGGLE_BURST_WINDOW_S))
  out["brake_toggle_min_gap"] = (
      float(np.min(np.diff(brake_edge_times))) if len(brake_edge_times) > 1 else None)

  # aEgo is an estimated response. Its jerk and command ratio do not establish physical
  # harshness or fault ownership; inspect causal commands and independently timed motion.
  # Retain the legacy "felt" field names for ledger compatibility.
  w = max(1, int(JERK_WIN_S / dt))
  aego_s = _causal_lpf(aego, dt, JERK_SMOOTH_TAU)
  fj = np.zeros_like(aego_s)
  fj[w:-w] = (aego_s[2 * w:] - aego_s[:-2 * w]) / (2 * w * dt)
  cj = np.zeros_like(aego_s)
  ac_s = _causal_lpf(AC, dt, JERK_SMOOTH_TAU)
  cj[w:-w] = (ac_s[2 * w:] - ac_s[:-2 * w]) / (2 * w * dt)
  edge = np.zeros_like(active)
  for i in np.where(np.diff(active.astype(int)) != 0)[0]:
    edge[max(0, i - 2 * w):i + 2 * w + 1] = True
  m = active & ~edge
  if m.sum() > 200:
    out["felt_jerk_rms"] = float(np.sqrt(np.nanmean(fj[m] ** 2)))
    out["cmd_jerk_rms"] = float(np.sqrt(np.nanmean(cj[m] ** 2)))
    out["felt_jerk_p99"] = float(np.nanpercentile(np.abs(fj[m]), 99))
    out["harshness_ratio"] = float(out["felt_jerk_rms"] / max(out["cmd_jerk_rms"], 1e-6))
    mb, mg = m & BR, m & ~BR
    if mb.sum() > 50:
      out["felt_jerk_brake"] = float(np.sqrt(np.nanmean(fj[mb] ** 2)))
    if mg.sum() > 50:
      out["felt_jerk_gas"] = float(np.sqrt(np.nanmean(fj[mg] ** 2)))

  # Retain low-speed exposure below the road-speed gate. Separately published requests, held
  # commands and vehicle response do not identify a cause without command pairing and timing.
  stopping = eng_all & (vego_all > STOP_LURCH_MIN_VEGO) & (vego_all < CREEP_VEGO) & (aego < 0.0)
  if stopping.sum() > 50:
    out.update(stop_lurch_metrics(
      requested, AC, aego, vego_all, eng_all, stop_state,
      min_speed=STOP_LURCH_MIN_VEGO,
      max_speed=CREEP_VEGO,
    ))
    sj = np.zeros_like(aego)
    aes = _causal_lpf(aego, dt, JERK_SMOOTH_TAU)
    sj[w:-w] = (aes[2 * w:] - aes[:-2 * w]) / (2 * w * dt)
    out["stop_jerk_worst"] = float(np.nanmax(np.abs(sj[stopping])))
    out["stop_sec"] = float(stopping.sum() * dt)

  # Grade breakout. The symptom concentrates on descents even though the fresh domain decision is
  # raw acceleration, so retain the terrain mask without asserting a mechanism.
  down = active & (pitch < DOWNHILL_PITCH)
  dn_min = down.sum() * dt / 60.0
  out["downhill_min"] = float(dn_min)
  if down.sum() > 50:
    # Count edges on the FULL timeline and mask, never `np.diff(BR[down])`. Compacting first
    # concatenates non-adjacent descents, so the BR state at the end of one window diffs against
    # the start of the next and invents a toggle that never physically happened. Measured
    # 2026-07-30: route 3b scored 12 toggles across 11 windows where only 6 were real, route 37
    # scored 7 where 3 were real - i.e. the metric that drove the entire DOMAIN_HYST_EXIT
    # investigation was inflated by roughly one toggle per extra descent window.
    downhill_edges = _physical_edges(BR, down)
    out["downhill_toggles"] = int(len(downhill_edges))
    out["downhill_windows"] = int(np.sum(np.diff(down.astype(np.int8), prepend=0) == 1))
    out["downhill_toggles_per_min"] = float(out["downhill_toggles"] / max(dn_min, 1e-3))

  # Positive-request brake holds are exposure; passive response determines actual brake need.
  out.update(descent_hold_metrics(
    requested, BR, eng_all, pitch,
    request_threshold=SIGN_DISAGREE_REQUEST,
    downhill_pitch=DOWNHILL_PITCH,
    min_episode_s=DESCENT_HOLD_MIN_S,
    dt=dt,
  ))
  return out


def _control_mode_description(r):
  """Describe operating configuration independently of longitudinal capability."""
  if r.get("passive") is True:
    return "dashcam (OpenPilot outputs disabled)"
  if r.get("passive") == "mixed":
    return "mixed active/dashcam configuration"
  alpha = r.get("alpha_longitudinal")
  if alpha is None:
    return None
  if r.get("passive") is None:
    return "longitudinal capability configured; operating mode unknown"
  return "Alpha Long enabled (OpenPilot longitudinal)" if alpha else "Alpha Long disabled (stock radar longitudinal)"


def verdicts(r):
  """Map metrics -> per-check PASS/FLAG and the watchlist status each implies."""
  v = []
  def add(name, ok, detail, status=None):
    v.append({"check": name, "ok": bool(ok), "detail": detail, "status": status})

  add("controlsd crashes", r["crashes"] == 0,
      f"{r['crashes']}" + (f" ({', '.join(r.get('crashed_procs', []))})" if r["crashes"] else ""))
  mode = _control_mode_description(r)
  if mode is not None:
    add("Control mode (diagnostic)", True, mode)
  if r["track_rms"] is not None:
    add("track RMS |aEgo-carControl|", r["track_rms"] <= TRACK_RMS_LIMIT,
        f"{r['track_rms']:.3f} (<= {TRACK_RMS_LIMIT})"
        + (f"; vs planner aTarget {r['track_rms_plan']:.3f}, longcontrol override " +
           f"{r['plan_override_rms']:.3f}" if r.get("plan_override_rms") is not None else ""))
  if r["passthrough_rms"] is not None:
    add("passthrough RMS", r["passthrough_rms"] <= PASSTHROUGH_RMS_LIMIT, f"{r['passthrough_rms']:.3f} (<= {PASSTHROUGH_RMS_LIMIT})")
  if r.get("lat_active_sec") is not None:
    add("lateral telemetry (diagnostic)", True,
        f"{r['lat_active_sec'] / 60.0:.1f} active min; request/output abs p95 " +
        f"{r['lat_request_abs_p95']:.3f}/{r.get('lat_output_abs_p95', float('nan')):.3f}; " +
        f"controller CAN abs p95/max {r.get('lat_output_torque_can_abs_p95', float('nan')):.0f}/" +
        f"{r.get('lat_output_torque_can_abs_max', float('nan')):.0f}; " +
        f"saturated {r['lat_saturated_frac'] * 100.0:.1f}%, " +
        f"steer overrides {r['steering_override_events']}, faults {r['steer_fault_events']}")
  if r.get("lat_direct_sent_frames"):
    paired = r["lat_direct_paired_frames"]
    direct_max = (f"{r['lat_direct_sent_max_abs']:.0f}" if r["lat_direct_sent_max_abs"] is not None else "n/a")
    add("lateral direct TX (diagnostic)", True,
        f"{paired}/{r['lat_direct_sent_frames']} bus-1 sends paired to carOutput; " +
        f"{r['lat_direct_extended_frames']} active frames >{ODYSSEY_STOCK_LKA_MAX}, " +
        f"active max {direct_max}; "
        + (f"exact {r['lat_direct_exact_frac'] * 100.0:.2f}%, " +
           f"MAE {r['lat_direct_mae']:.3f} counts" if paired else "no bounded output pairs"))
  if r.get("lat_radar_forward_observed_frames"):
    cap_sec = r.get("lat_radar_forward_cap_stable_sec") or 0.0
    cap_gain = r.get("lat_radar_forward_cap_gain_median")
    source_extended = r.get("lat_radar_forward_extended_source_sec") or 0.0
    output_extended = r.get("lat_radar_forward_extended_output_sec") or 0.0
    detail = f"{r['lat_radar_forward_observed_frames']} fresh ZOH observations; "
    if cap_gain is not None:
      detail += (f"constant command >=2559 {cap_sec:.2f}s, median gain {cap_gain:.3f}; " +
                 f">2560 controller/radar {source_extended:.2f}/{output_extended:.2f}s; ")
    else:
      detail += "insufficient constant high-command exposure for forwarding gain; "
    detail += f"{r['lat_radar_forward_stable_dropped_request_frames']} settled request drops"
    add("lateral radar forwarding (diagnostic)", True, detail)
  if r.get("lat_model_rms") is not None:
    add("lateral model tracking (diagnostic)", True,
        f"actual-desired lateral accel RMS {r['lat_model_rms']:.3f}, " +
        f"mean {r['lat_model_mean']:+.3f} m/s^2; steering angle/rate abs p95 " +
        f"{r.get('steering_angle_abs_p95', float('nan')):.1f}/" +
        f"{r.get('steering_rate_abs_p95', float('nan')):.1f}")
  if r.get("lat_high_authority_sec") is not None:
    add("lateral high-authority following (diagnostic)", True,
        f"{r['lat_high_authority_sec']:.2f}s at CAN median/max "
        + f"{r['lat_high_authority_output_abs_median']:.0f}/"
        + f"{r['lat_high_authority_output_abs_max']:.0f}; actual-desired RMS "
        + f"{r['lat_high_authority_rms']:.3f} m/s^2; sign-corrected under-response median "
        + f"{r['lat_high_authority_under_median']:+.3f} m/s^2, "
        + f"{r['lat_high_authority_under_frac'] * 100.0:.1f}% under")
  if r["gasf_eff_mean"] is not None:
    ok = GASF_EFF_LO <= r["gasf_eff_min"] and r["gasf_eff_max"] <= GASF_EFF_HI and abs(r["gasf_drift"]) <= GASF_DRIFT_LIMIT
    add("gasfactor stability", ok, f"mean {r['gasf_eff_mean']:.2f} [{r['gasf_eff_min']:.2f},{r['gasf_eff_max']:.2f}] drift {r['gasf_drift']:+.2f}")
  if r["windf_mean"] is not None:
    floor_frac = r.get("windf_floor_frac_highway")
    upper_bad = r["windf_max"] >= WINDF_CLIP
    lower_bad = floor_frac is not None and floor_frac > WINDF_FLOOR_FRAC_FLAG
    floor_detail = f", highway lower-rail {floor_frac*100:.0f}%" if floor_frac is not None else ", no highway sample"
    add("windfactor rail exposure", not (upper_bad or lower_bad),
        f"mean {r['windf_mean']:.2f} max {r['windf_max']:.2f}{floor_detail}",
        status="wind learner pinned - revisit base drag curve / coupled gas learner" if upper_bad or lower_bad else None)
  if r.get("windf_shadow_eligible_min") is not None:
    eligible = r["windf_shadow_eligible_min"]
    if eligible > 0.0:
      add("windfactor shadow (offline)", True,
          f"{eligible:.1f} eligible min, {r['windf_shadow_start']:.2f}->{r['windf_shadow_end']:.2f} " +
          f"[{r['windf_shadow_min']:.2f},{r['windf_shadow_max']:.2f}], observed error mean " +
          f"{r['windf_shadow_error_mean']:+.3f} RMS {r['windf_shadow_error_rms']:.3f} m/s^2 " +
          "[frozen response - not a command A/B]")
    else:
      add("windfactor shadow (offline)", True, "0.0 eligible min - no identifiable steady gas window")
  if "rail_hi_frac" in r:
    rail_bad = max(r["rail_hi_frac"], r["rail_lo_frac"]) > RAIL_FRAC_FLAG
    add("accel rail saturation", not rail_bad,
        f"{r['rail_hi_frac']*100:.1f}% pinned at +{HondaParams.BOSCH_ACCEL_MAX:.1f}, " +
        f"{r['rail_lo_frac']*100:.1f}% at {HondaParams.BOSCH_ACCEL_MIN:.1f} m/s^2",
        status="planner asking past the interface rails (learner freezes at accel max)" if rail_bad else None)

  # Driver interventions describe pedal use, not whether the car port followed its command.
  # Suppressed (reported, forced OK) on a thin sample, where one merge inflates the rate.
  thin = r.get("thin_sample", False)
  suffix = " [thin sample - not graded]" if thin else ""
  if "override_rate" in r:
    add("gas overrides", thin or r["override_rate"] <= OVERRIDE_RATE_FLAG,
        f"{r['override_events']} events of {r.get('gas_presses', 'unknown')} gas presses, {r['override_rate']:.1f}/10min engaged " +
        f"({r['override_frac']*100:.1f}% of engaged frames){suffix}",
        status="driver adding gas repeatedly - inspect commanded and achieved motion" if not thin and r["override_rate"] > OVERRIDE_RATE_FLAG else None)
    add("brake takeovers", thin or r["takeover_rate"] <= TAKEOVER_RATE_FLAG,
        f"{r['takeover_events']} events of {r.get('brake_presses', 0)} brake presses, " +
        f"{r['takeover_rate']:.1f}/10min engaged{suffix}",
        status="driver braking near engagement repeatedly - inspect intent and command path" if not thin and r["takeover_rate"] > TAKEOVER_RATE_FLAG else None)

  if r.get("overshoot_frac") is not None:
    add("port-added braking", r["overshoot_frac"] <= OVERSHOOT_FRAC_FLAG,
        f"{r['overshoot_frac']*100:.1f}% native brake frames still adding past target " +
        f"(addon mean {r.get('addon_mean', 0):+.3f}; achieved deceleration beyond wire {r.get('honda_bite_frac', 0)*100:.1f}%; actuator unverified)",
        status="car port added brake authority" if r["overshoot_frac"] > OVERSHOOT_FRAC_FLAG else None)
  add("creep at stop", r["creep_frames"] < CREEP_MIN_FRAMES,
      f"{r['creep_frames']} frames sustained",
      status="creep comp (NOT Ford subtraction - see tune-evidence.md)" if r["creep_frames"] >= CREEP_MIN_FRAMES else None)
  # Only a SUBSTANTIAL bind justifies un-parking: the planner's onset jerk normally sits
  # right at the 2.0 cap (holdback negligible - tune-evidence.md), so a lone marginal peak ~2.1
  # is noise. Flag on >=3 sustained binds or a peak well over the cap.
  # NOTE: the old graded "brake-onset jerk bind" check was removed 2026-07-27. It differentiated
  # cc_accel - the PLANNER's command, an INPUT to the car controller - so it read identically on
  # every branch and could never measure a carcontroller change. Its only consumer was the jerk
  # limiter and could not evaluate a wire-side experiment. The `jerk_*` fields are still computed
  # and still land in
  # the ledger (they answer "would a cap bind?", which is a real question about the planner and
  # costs nothing), they just no longer produce a verdict. `wire_jerk_*` below measures
  # ACCEL_COMMAND and is the check that can actually see our code.
  if r.get("wire_jerk_max") is not None:
    # Never flags: this reports wire command shape separately from the planner input and achieved
    # response, without assuming a particular shaping mechanism.
    add("wire jerk (A/B readout)", True,
        f"peak {r['wire_jerk_max']:.2f}, p99 {r['wire_jerk_p99']:.2f}, " +
        f"onset mean {r['wire_jerk_onset_mean']:.2f} m/s^3 over {r['wire_jerk_onsets']} onsets")

  # --- MODEL FOLLOWING: did the wire carry what CarController was asked? ---
  # This section replaced domain chatter / stop-approach quality / post-kickdown surge on
  # 2026-07-29. Those three graded the CAR's response (aEgo jerk, aEgo over target after a
  # downshift) or averaged a defect away over a whole drive. None of them could see, and none of
  # them did see, the driver-reported downhill brake tapping - which is a pure command-side
  # defect. Every check here compares ACCEL_COMMAND to carControl.actuators.accel and nothing else.
  if r.get("follow_gas_rms") is not None:
    add("following - gas domain", r["follow_gas_rms"] <= FOLLOW_GAS_RMS_LIMIT,
        f"RMS(wire - consumed request) {r['follow_gas_rms']:.4f} (<= {FOLLOW_GAS_RMS_LIMIT})",
        status="wire diverging from the controller input where nothing should diverge"
               if r["follow_gas_rms"] > FOLLOW_GAS_RMS_LIMIT else None)
  if r.get("follow_brake_rms") is not None:
    passthrough = r.get("brake_passthrough_expected", False)
    translation_rms = r.get("brake_expected_wire_rms")
    graded_rms = translation_rms if translation_rms is not None else r["follow_brake_rms"]
    brake_limit = FOLLOW_BRAKE_RMS_PASSTHROUGH if passthrough or translation_rms is not None else FOLLOW_BRAKE_RMS_LEGACY
    translation_detail = ""
    if translation_rms is not None:
      delta_median = r.get("brake_translation_delta_median")
      delta_detail = ("no eligible delta" if delta_median is None else
                      f"delta median/range {delta_median:+.3f} " +
                      f"[{r['brake_translation_delta_min']:+.3f},{r['brake_translation_delta_max']:+.3f}]")
      translation_detail = (f"; raw RMS/mean {r['follow_brake_rms']:.4f}/{r['follow_brake_mean']:+.4f}; " +
                            f"translation {r['brake_translation_sec']:.2f}s, {delta_detail}")
    add("following - brake domain", graded_rms <= brake_limit,
        f"source-matched RMS {graded_rms:.4f}, mean " +
        f"{(r.get('brake_expected_wire_mean') if translation_rms is not None else r['follow_brake_mean']):+.4f} m/s2 " +
        f"({r['brake_domain_frac']*100:.0f}% of engaged frames; <= {brake_limit:.2f}){translation_detail}",
        status="brake command diverging beyond its source-matched bound" if graded_rms > brake_limit else None)
  for prefix in ("gas", "brake"):
    if r.get(f"{prefix}_achieved_rms") is not None:
      under = r.get(f"{prefix}_achieved_under_median")
      under_detail = (
        f"; material-command under-response median {under:+.3f}, "
        + f"{r[f'{prefix}_achieved_under_frac'] * 100.0:.1f}% under"
        if under is not None else "; insufficient material-command exposure for under-response")
      add(f"achieved following - {prefix} domain (diagnostic)", True,
          f"{r[f'{prefix}_achieved_sec']:.2f}s; RMS(aEgo - request) "
          + f"{r[f'{prefix}_achieved_rms']:.3f}, mean "
          + f"{r[f'{prefix}_achieved_error_mean']:+.3f} m/s^2; median |request| "
          + f"{r[f'{prefix}_achieved_request_abs_median']:.3f} at "
          + f"{r[f'{prefix}_achieved_speed_median']:.1f} m/s{under_detail}")
  if r.get("under_set_speed_sec") is not None:
    if r["under_set_speed_events"]:
      add("under-set speed (diagnostic)", True,
          f"{r['under_set_speed_sec']:.2f}s over {r['under_set_speed_events']} event(s), " +
          f"longest {r['under_set_speed_longest']:.2f}s; gap " +
          f"{r['under_set_speed_gap_median'] * 2.237:.2f} mph, request " +
          f"{r['under_set_speed_request_median']:+.3f}, aEgo " +
          f"{r['under_set_speed_aego_median']:+.3f}, pitch " +
          f"{r['under_set_speed_pitch_median']:+.3f} rad; response error " +
          f"{r['under_set_speed_response_error_mean']:+.3f} m/s^2")
    else:
      add("under-set speed (diagnostic)", True,
          "0.00s over 0 event(s); no qualifying sustained no-lead cruise exposure")
  if r.get("level_positive_sec") is not None:
    if r["level_positive_events"]:
      add("near-level positive response (diagnostic)", True,
          f"{r['level_positive_sec']:.2f}s over {r['level_positive_events']} event(s), " +
          f"longest {r['level_positive_longest']:.2f}s; request " +
          f"{r['level_positive_request_median']:+.3f}, aEgo " +
          f"{r['level_positive_aego_median']:+.3f}, pitch " +
          f"{r['level_positive_pitch_median']:+.3f} rad; response error " +
          f"{r['level_positive_response_error_mean']:+.3f} m/s^2, wire RMS " +
          f"{r['level_positive_wire_rms']:.3f}")
    else:
      add("near-level positive response (diagnostic)", True,
          "0.00s over 0 event(s); no qualifying sustained near-level cruise exposure")
  if r.get("cruise_button_press_events") is not None:
    counts = ", ".join(f"{kind}={count}" for kind, count in
                        r.get("cruise_button_press_counts", {}).items()) or "none"
    up = r.get("cruise_set_speed_up_events", 0)
    down = r.get("cruise_set_speed_down_events", 0)
    max_up = r.get("cruise_set_speed_up_max_mps")
    max_down = r.get("cruise_set_speed_down_max_mps")
    speed_detail = f"{up} up/{down} down set-speed change(s)"
    if max_up is not None or max_down is not None:
      speed_detail += f" (largest +{max_up or 0.0:.2f}/-{abs(max_down or 0.0):.2f} m/s)"
    truncated = " [event list truncated]" if r.get("cruise_input_events_truncated") else ""
    add("cruise input (diagnostic)", True,
        f"{r['cruise_button_press_events']} button press(es): {counts}; {speed_detail}{truncated}")
  if r.get("coast_domain_frac") is not None:
    coast_detail = f"{r['coast_domain_sec']:.2f}s over {r['coast_domain_events']} event(s) "
    coast_detail += f"({r['coast_domain_frac']*100:.1f}% of moving engaged frames); gas inactive, brake released"
    add("coast domain (diagnostic)", True, coast_detail)
  if r.get("low_speed_conflict_sec") is not None:
    conflict_bad = r["low_speed_conflict_sec"] > LOW_SPEED_CONFLICT_SEC_FLAG
    add("low-speed brake/accel conflict", not conflict_bad,
        f"{r['low_speed_conflict_sec']:.2f}s over {r['low_speed_conflict_events']} event(s), " +
        f"worst wire-request {r['low_speed_conflict_worst']:+.2f} m/s^2",
        status="BRAKE_REQUEST latched with gas inactive against a positive start request" if conflict_bad else None)
  if r.get("reengagement_stale_sec") is not None:
    stale_bad = r["reengagement_stale_sec"] > REENGAGE_STALE_SEC_FLAG
    add("re-engagement brake lifecycle", not stale_bad,
        f"{r['reengagement_events']} engagement(s), {r['reengagement_stale_sec']:.2f}s stale brake " +
        f"over {r['reengagement_stale_events']} event(s), worst " +
        f"{r['reengagement_stale_worst']:+.2f} m/s^2",
        status="brake command leaked across inactive control" if stale_bad else None)
  if r.get("gas_handoff_events"):
    add("gas handoff command (diagnostic)", True,
        f"{r['gas_handoff_events']} inactive-to-live handoff(s), largest first command " +
        f"{r['gas_handoff_max']:.0f} counts (no calibrated handoff limit)")
  if r.get("gas_reentry_pulse_events") is not None:
    duration = (f"{r['gas_reentry_pulse_duration_median']:.2f}s"
                if r.get("gas_reentry_pulse_duration_median") is not None else "n/a")
    tiny_duration = (f"{r['gas_reentry_pulse_tiny_duration_median']:.2f}s"
                     if r.get("gas_reentry_pulse_tiny_duration_median") is not None else "n/a")
    entry_request = (f"{r['gas_reentry_pulse_entry_request_max']:+.3f} m/s^2"
                     if r.get("gas_reentry_pulse_entry_request_max") is not None else "n/a")
    add("gas re-entry pulses (diagnostic)", True,
        f"{r['gas_reentry_pulse_events']} coast re-entry(s), " +
        f"{r['gas_reentry_pulse_short_events']} under {GAS_REENTRY_PULSE_MAX_S:.1f}s, " +
        f"{r['gas_reentry_pulse_tiny_short_events']} tiny-request short pulse(s) " +
        f"(<= {GAS_REENTRY_PULSE_ENTRY_MAX:+.2f} m/s^2); median {duration}, " +
        f"tiny median {tiny_duration}, max entry request {entry_request} " +
        "(no calibrated limit)")
  if r.get("uphill_near_zero_gas_step_events") is not None:
    median = (f"{r['uphill_near_zero_gas_step_median']:.0f}"
              if r.get("uphill_near_zero_gas_step_median") is not None else "n/a")
    add("uphill near-zero live-gas steps (diagnostic)", True,
        f"{r['uphill_near_zero_gas_step_events']} step(s) over " +
        f"{r['uphill_near_zero_gas_exposure_sec']:.1f}s eligible adjacent samples; " +
        f"median jump {median} counts (no calibrated comfort limit)")
  for band, label in (("transition", "-0.20..-0.10"), ("near_zero", "-0.10..0")):
    events = r.get(f"uphill_negative_{band}_events")
    if events is not None:
      def value(metric_band, field, spec):
        measured = r.get(f"uphill_negative_{metric_band}_{field}")
        return format(measured, spec) if measured is not None else "n/a"

      add(f"uphill negative live-gas {label} tracking (diagnostic)", True,
          f"{events} event(s), {r[f'uphill_negative_{band}_sec']:.2f}s exposure; " +
          f"median request/pitch/gas {value(band, 'request_median', '+.3f')} m/s^2 / " +
          f"{value(band, 'pitch_median', '+.4f')} rad / " +
          f"{value(band, 'gas_median', '.0f')} counts; " +
          "aEgo(t+0.6s)-request mean/median/RMS " +
          f"{value(band, 'response_error_mean', '+.3f')}/" +
          f"{value(band, 'response_error_median', '+.3f')}/" +
          f"{value(band, 'response_error_rms', '.3f')} m/s^2 (unmatched route readout)")
  for band in ("moderate", "high"):
    episodes = r.get(f"uphill_{band}_episodes")
    if episodes is not None:
      response = r.get(f"uphill_{band}_response_error_median")
      response_text = f"{response:+.3f}" if response is not None else "n/a"
      wire = r.get(f"uphill_{band}_wire_rms")
      wire_text = f"{wire:.3f}" if wire is not None else "n/a"
      add(f"uphill {band} request tracking (diagnostic)", True,
          f"{episodes} episode(s), {r[f'uphill_{band}_sec']:.1f}s settled gas exposure; " +
          f"median aEgo-carControl {response_text}, wire-request RMS {wire_text} m/s^2 " +
          "(unmatched route readout)")
  if r.get("active_zero_gas_sec") is not None:
    request_min = (f"{r['active_zero_gas_request_min']:+.3f}"
                   if r.get("active_zero_gas_request_min") is not None else "n/a")
    request_max = (f"{r['active_zero_gas_request_max']:+.3f}"
                   if r.get("active_zero_gas_request_max") is not None else "n/a")
    response_mean = (f"{r['active_zero_gas_response_error_mean']:+.3f}"
                     if r.get("active_zero_gas_response_error_mean") is not None else "n/a")
    response_rms = (f"{r['active_zero_gas_response_error_rms']:.3f}"
                    if r.get("active_zero_gas_response_error_rms") is not None else "n/a")
    add("active-zero gas (diagnostic)", True,
        f"{r['active_zero_gas_sec']:.2f}s over {r['active_zero_gas_events']} event(s), " +
        f"{r['active_zero_gas_short_events']} under {ACTIVE_ZERO_GAS_SHORT_S:.1f}s, " +
        f"longest {r['active_zero_gas_longest']:.2f}s; request {request_min}..{request_max} m/s^2, " +
        f"aEgo-request mean/RMS {response_mean}/{response_rms} m/s^2 (no calibrated limit)")
  if r.get("negative_request_gas_sec") is not None:
    request_min = (f"{r['negative_request_gas_request_min']:+.3f} m/s^2"
                   if r.get("negative_request_gas_request_min") is not None else "n/a")
    add("negative-request live gas (diagnostic)", True,
        f"{r['negative_request_gas_sec']:.2f}s over {r['negative_request_gas_events']} event(s), " +
        f"longest {r['negative_request_gas_longest']:.2f}s; request min {request_min} " +
        f"(threshold < {NEGATIVE_REQUEST_GAS_THRESHOLD:+.2f} m/s^2; no calibrated limit)")
  if r.get("gas_bridge_sec") is not None:
    def bridge_metric(name, signed=False):
      value = r.get(name)
      if value is None:
        return "n/a"
      return f"{value:+.3f}" if signed else f"{value:.3f}"

    lifecycle_bad = r["gas_bridge_brake_overlap_sec"] > 0.0 or r["gas_bridge_low_speed_sec"] > 0.0
    add("negative-live gas bridge", not lifecycle_bad,
        f"{r['gas_bridge_sec']:.2f}s over {r['gas_bridge_events']} event(s), longest " +
        f"{r['gas_bridge_longest']:.2f}s; request " +
        f"{bridge_metric('gas_bridge_request_min', True)}.." +
        f"{bridge_metric('gas_bridge_request_max', True)} m/s^2; aEgo-request mean/median/RMS " +
        f"{bridge_metric('gas_bridge_response_error_mean', True)}/" +
        f"{bridge_metric('gas_bridge_response_error_median', True)}/" +
        f"{bridge_metric('gas_bridge_response_error_rms')} m/s^2; bridge jerk RMS/p95 " +
        f"{bridge_metric('gas_bridge_felt_jerk_rms')}/" +
        f"{bridge_metric('gas_bridge_felt_jerk_p95')} m/s^3; " +
        f"{r['gas_bridge_exit_events']} positive exit(s), jerk median/p90 " +
        f"{bridge_metric('gas_bridge_exit_jerk_median')}/" +
        f"{bridge_metric('gas_bridge_exit_jerk_p90')} m/s^3; brake/low-speed overlap " +
        f"{r['gas_bridge_brake_overlap_sec']:.2f}/{r['gas_bridge_low_speed_sec']:.2f}s",
        status="negative live gas escaped its road-speed non-brake boundary" if lifecycle_bad else None)
  if r.get("gas_release_band_coast_sec") is not None:
    def metric(name, signed=False):
      value = r.get(name)
      if value is None:
        return "n/a"
      return f"{value:+.3f}" if signed else f"{value:.3f}"

    add("active-gas release band response (diagnostic)", True,
        f"{r['gas_release_band_coast_sec']:.2f}s/{r['gas_release_band_coast_events']} sustained " +
        "coast episode(s), aEgo-request mean/median/RMS " +
        f"{metric('gas_release_band_coast_error_mean', True)}/" +
        f"{metric('gas_release_band_coast_error_median', True)}/" +
        f"{metric('gas_release_band_coast_error_rms')} m/s^2; " +
        f"coast speed/pitch median {metric('gas_release_band_coast_speed_median')}/" +
        f"{metric('gas_release_band_coast_pitch_median', True)}; " +
        f"{r['gas_release_band_gas_sec']:.2f}s/{r['gas_release_band_gas_events']} sustained gas " +
        f"episode(s), gas mean {metric('gas_release_band_gas_error_mean', True)} m/s^2; " +
        f"gas speed/pitch median {metric('gas_release_band_gas_speed_median')}/" +
        f"{metric('gas_release_band_gas_pitch_median', True)} " +
        f"(request {GAS_RELEASE_BAND_REQUEST_MIN:+.2f}..{GAS_RELEASE_BAND_REQUEST_MAX:+.2f} m/s^2; " +
        "no calibrated limit)")
  if r.get("direct_gas_to_brake") is not None:
    # Diagnostic only. Direct handoffs are observations, not a claimed comfort invariant.
    add("direct gas/brake handoffs (diagnostic)", True,
        f"{r['direct_gas_to_brake']} gas-to-brake, {r['direct_brake_to_gas']} brake-to-gas above 5 m/s",
        status=None)
  if r.get("brake_release_hold_sec") is not None:
    add("brake release hold (diagnostic)", True,
        f"{r['brake_release_hold_sec']:.2f}s over {r['brake_release_hold_events']} event(s), " +
        f"longest {r['brake_release_hold_max']:.2f}s; mean force margin " +
        f"{r['brake_release_hold_force_margin_mean']:+.2f}, request " +
        f"{r['brake_release_hold_request_mean']:+.2f}, aEgo-request " +
        f"{r['brake_release_hold_tracking_mean']:+.2f} m/s^2")
  if r.get("mild_negative_release_events") is not None:
    release_error = r.get("mild_negative_release_post_error_0p6_mean")
    release_error_text = f"{release_error:+.3f}" if release_error is not None else "n/a"
    add("mild-negative brake release (diagnostic)", True,
        f"{r['mild_negative_release_events']} transmitted brake-to-coast edge(s) while carControl stays negative; " +
        f"{r['mild_negative_release_rebrake_1s']} rebrake, " +
        f"{r['mild_negative_release_gas_reentry_1s']} gas re-entry within 1s; " +
        f"observed +0.6s mean aEgo-request {release_error_text} m/s^2 " +
        "(not a counterfactual benefit)")
  if r.get("brake_toggle_max_10s") is not None:
    burst_bad = r["brake_toggle_max_10s"] > BRAKE_TOGGLE_BURST_FLAG
    dn = (f", {r['downhill_toggles_per_min']:.0f}/min on descents over {r['downhill_min']:.1f} min"
          if r.get("downhill_toggles_per_min") is not None else "")
    gap = (f", minimum gap {r['brake_toggle_min_gap']:.2f}s"
           if r.get("brake_toggle_min_gap") is not None else "")
    add("brake-domain transition bursts", not burst_bad,
        f"{r['brake_toggle_edges']} transmitted BRAKE_REQUEST edges, peak {r['brake_toggle_max_10s']}/10s" +
        f"{gap}{dn}",
        status="rapid BRAKE_REQUEST cycling; inspect braking feedback and motion" if burst_bad else None)
  if r.get("brake_episode_count") is not None:
    duration = (f"{r['brake_episode_duration_median']:.2f}s"
                if r.get("brake_episode_duration_median") is not None else "n/a")
    ramp80 = (f"{r['brake_episode_ramp80_median']:.2f}s"
              if r.get("brake_episode_ramp80_median") is not None else "n/a")
    downhill = ""
    if r.get("downhill_brake_episode_count"):
      downhill = (f"; downhill {r['downhill_brake_episode_count']} episode(s), median duration " +
                  f"{r['downhill_brake_episode_duration_median']:.2f}s, 80% depth " +
                  f"{r['downhill_brake_episode_ramp80_median']:.2f}s")
    add("brake episode shape (diagnostic)", True,
        f"{r['brake_episode_count']} episode(s), median duration {duration}, 80% depth {ramp80}" +
        f"{downhill}")
  if r.get("felt_jerk_rms") is not None:
    # Keep estimated-response variation visible without attributing its RMS ratio.
    harsh = r["felt_jerk_rms"] > AEGO_JERK_RMS_FLAG
    split = ""
    if r.get("felt_jerk_brake") is not None and r.get("felt_jerk_gas") is not None:
      split = f" [brake {r['felt_jerk_brake']:.2f} vs gas {r['felt_jerk_gas']:.2f}]"
    add("aEgo jerk (diagnostic)", not harsh,
        f"aEgo jerk RMS {r['felt_jerk_rms']:.3f}, p99 {r['felt_jerk_p99']:.2f} vs commanded " +
        f"{r['cmd_jerk_rms']:.3f} = {r['harshness_ratio']:.1f}x RMS ratio{split}; physical motion and timing unqualified",
        status="inspect causal commands and independently timed physical motion" if harsh else None)
  if r.get("stop_lurch_worst") is not None:
    in_stop = r.get("stop_lurch_in_stopping")
    where = "" if in_stop is None else (" in longControlState=stopping" if in_stop
                                        else " in longControlState=pid")
    add("low-speed deceleration (diagnostic)", True,
        f"at {r['stop_lurch_speed']:.2f} m/s: request {r['stop_lurch_request']:+.2f}, " +
        f"wire {r['stop_lurch_wire']:+.2f}, aEgo {-r['stop_lurch_worst']:+.2f}; " +
        f"simultaneous request-aEgo {r['stop_lurch_excess']:+.2f} m/s^2{where}, " +
        f"peak jerk {r['stop_jerk_worst']:.2f} m/s^3; timing and actuator response unqualified")
  if r.get("sign_disagree_frac") is not None:
    non_grade = r.get("sign_disagree_non_grade_frac", 0.0)
    magnitude_bad = r["sign_disagree_worst"] < -SIGN_DISAGREE_MAG_FLAG
    sd_bad = non_grade > SIGN_DISAGREE_NON_GRADE_FLAG or magnitude_bad
    add("positive-request brake domain", not sd_bad,
        f"{r['sign_disagree_frac']*100:.2f}% sustained: " +
        f"{r.get('sign_disagree_downhill_frac', 0.0)*100:.2f}% downhill, " +
        f"{non_grade*100:.2f}% non-grade; {r.get('sign_disagree_sec', 0.0):.1f}s over " +
        f"{r.get('sign_disagree_events', 0)} event(s), longest " +
        f"{r.get('sign_disagree_longest', 0.0):.2f}s; " +
        f"{r.get('sign_disagree_withheld_integral', 0.0):.2f} m/s request integral under BRAKE_REQUEST " +
        f"(peak request {r.get('sign_disagree_withheld_worst', 0.0):+.2f}, " +
        f"wire error {r['sign_disagree_worst']:+.2f} m/s^2) " +
        f"({r.get('sign_disagree_transition_frames', 0)} transition frames ignored); " +
        "not a measured speed deficit",
        status=("inspect negative wire error against a positive request; verify physical response" if magnitude_bad
                else "inspect sustained brake-domain selection away from descents; verify physical response")
               if sd_bad else None)

  # --- device thermal (not the tune; it's whether the hardware is being cooked) ---
  if r.get("temp_present"):
    start = r["temp_start"]
    peak = r["temp_max"]
    soaked = start > TEMP_SOAK_FLAG
    hot = peak >= TEMP_OVERHEATED
    diag = None
    if hot:
      diag = (f"RUNNING HOT: peaked {peak:.0f}C, into the overheated band ({TEMP_OVERHEATED}C) and " +
              f"{r['temp_headroom']:.0f}C from critical ({TEMP_CRITICAL}C), where openpilot refuses " +
              "to go onroad. Check mount airflow and that the fan is working.")
    elif soaked:
      diag = (f"HOT SOAK: device came up at {start:.0f}C, already past the {TEMP_OFFROAD_DANGER:.0f}C " +
              "offroad-danger line before doing any work - it baked while parked. Sunshade, shade " +
              "parking, or pull the device on hot days. NOTE: with constant power the device stays " +
              "ON while parked, adds its own heat, and openpilot has NO thermal shutdown " +
              "(should_shutdown() is voltage/budget/time only) - it just runs the fan at 100%.")
    detail = (f"start {start:.0f}C, median {r['temp_median']:.0f}C, peak {peak:.0f}C " +
              f"({r['temp_headroom']:.0f}C headroom to critical)")
    if r.get("temp_frac_over_danger", 0) > 0.01:
      # Not a fault onroad - the onroad limit is TEMP_CRITICAL. Tracked because it is the best
      # cross-drive indicator of how hard the device is working thermally (season, mount, fan).
      detail += (f", {r['temp_frac_over_danger']*100:.0f}% over the {TEMP_OFFROAD_DANGER:.0f}C " +
                 f"offroad line (fine onroad, limit is {TEMP_CRITICAL:.0f}C)")
    add("device thermal", diag is None, detail, status=diag)
  return v


def _symptom_review_rows(rows, route):
  """List current-route flags with exact-source recurrence as context, never a tuning verdict."""
  route_key = _base_route(route)
  current = next(
      (r for r in reversed(rows) if _base_route(r.get("route", "")) == route_key),
      None,
  )
  if current is None or current.get("platform") != ODYSSEY:
    return []

  # Exact-source recurrence requires both revisions; broader pooling needs a behavior diff.
  parent_commit = current.get("git_commit_full")
  opendbc_commit = current.get("opendbc_commit_full")
  if parent_commit and opendbc_commit and current.get("provenance_exact"):
    ody = [r for r in rows if r.get("platform") == ODYSSEY
           and r.get("provenance_exact") and r.get("git_commit_full") == parent_commit
           and r.get("opendbc_commit_full") == opendbc_commit]
    source_label = "exact-source"
  else:
    ody = [current]
    source_label = "unresolved-source"

  # A single decisive safety event can matter, so no route-count or engaged-time gate applies.
  # Count only checks still emitted on this drive; historical verdicts are not tuning decisions.
  from collections import Counter
  flagged = Counter()
  current_flags = {c["check"] for c in current.get("verdicts", []) if not c["ok"]}
  for r in ody:
    for c in r.get("verdicts", []):
      if not c["ok"] and c["check"] in current_flags:
        flagged[c["check"]] += 1
  return [f"{check}: flagged on {flagged[check]}/{len(ody)} {source_label} route(s); inspect event and comparable exposure"
          for check in sorted(current_flags)]


def review_symptoms(route):
  """Read accumulated ledger for current flags and source-matched recurrence context."""
  if not LEDGER_JSONL.exists():
    return []
  rows = [json.loads(l) for l in LEDGER_JSONL.read_text().splitlines() if l.strip()]
  return _symptom_review_rows(rows, route)


def _base_route(route):
  # Key on the LOG ID alone (e.g. 00000015--aaaaaaaaaa), which identifies the drive however it was
  # addressed: API form (dongle/logid), local-file form (bare logid, used when logs are pulled off
  # the device over SSH), a trailing /a|/q|/r selector, or a segment slice all reduce to one row.
  # The old dongle/logid key broke on the local form - the same drive analysed from a local pull got
  # a SECOND ledger row rather than updating the first, double-counting it in every cross-drive
  # aggregate. Assumes a single device, where the log id is unique per drive.
  m = re.search(r"[0-9a-f]{8}--[0-9a-f]+", route)
  return m.group(0) if m else route


def _local_segment_names(route, root=None):
  """Return one route's transferred segments, excluding empty interrupted pulls."""
  root = Path(root) if root is not None else rlog_root()

  def _seg_idx(name):
    try:
      return int(name.rsplit("--", 1)[-1])
    except ValueError:
      return -1

  names = sorted((name for name in os.listdir(root)
                  if route in name and (root / name / "rlog.zst").is_file()), key=_seg_idx)
  full = {_base_route(name) for name in names}
  if len(full) > 1:
    raise ValueError(f"'{route}' matches {len(full)} distinct routes: {sorted(full)}")
  return names


def _local_segment_coverage(names):
  """Record the analyzed extent without implying that a retained suffix is a whole drive."""
  indices = sorted({int(name.rsplit("--", 1)[-1]) for name in names})
  return {"first": indices[0], "last": indices[-1], "count": len(indices),
          "starts_at_zero": indices[0] == 0,
          "missing_between": sorted(set(range(indices[0], indices[-1] + 1)) - set(indices))}


def _is_recorded_whole_route(coverage, messages):
  if not coverage["starts_at_zero"] or coverage["missing_between"] or len(messages) < 3:
    return False
  start, end = messages[1], messages[-1]
  return (start.which() == "sentinel" and start.sentinel.type == "startOfRoute" and
          end.which() == "sentinel" and end.sentinel.type == "endOfRoute")


def append_ledger(route, description, r, v):
  ts = datetime.now(UTC).strftime("%Y-%m-%d")
  row = {"date": ts, "route": route, "description": description or "",
         "platform": r["platform"], **{k: r[k] for k in r if k != "notes"},
         "verdicts": v}
  # Idempotent per route: drop any prior row for the same drive, then append this one, so
  # re-validating a route replaces its entry rather than double-counting in the cross-drive stats.
  rows = []
  if LEDGER_JSONL.exists():
    rows = [json.loads(l) for l in LEDGER_JSONL.read_text().splitlines() if l.strip()]
  # The date column is read as the drive date (rows have always been written the day of the
  # drive). A later re-validation - e.g. backfilling a new metric - must not restamp it to the
  # rerun day, and must not blank a description the original run recorded.
  prior = next((x for x in rows if _base_route(x.get("route", "")) == _base_route(route)), None)
  if prior is not None:
    row["date"] = prior.get("date", ts)
    if not description:
      row["description"] = prior.get("description", "")
  rows = [x for x in rows if _base_route(x.get("route", "")) != _base_route(route)]
  rows.append(row)
  with LEDGER_JSONL.open("w") as f:
    for x in rows:
      f.write(json.dumps(x) + "\n")
  write_ledger_md(rows)


def write_ledger_md(rows):
  """Render the human MD table from the (deduped) jsonl rows so the two always match. Separate
  from append_ledger so the table can be regenerated after an out-of-band edit to the jsonl."""
  def fmt(x):
    return f"{x:.3f}" if isinstance(x, float) else ("-" if x is None else str(x))

  def num(row, k, p=1):
    # Rows written before a metric existed simply don't have the key - render those as "-"
    # rather than backfilling a fake value.
    val = row.get(k)
    return f"{val:.{p}f}" if isinstance(val, (int, float)) else "-"
  header = (
    "# Log Validation Ledger\n\n" +
    "Auto-maintained by `.agents/validate_log.py`; authoritative data is the sibling `.jsonl`. " +
    "One row is retained per route. Group behavioral comparisons by resolved `opendbc`, not by " +
    "branch. Coverage and flags identify evidence to inspect; they do not authorize a tune change. " +
    "Exact parent/nested source, model blob, mode, and selected settings are retained in the JSONL " +
    "(`*_full`, `model_*`, and `settings` fields). " +
    "`follow gas`/`follow brk` are RMS(ACCEL_COMMAND - carControl.accel) by domain, and `burst/10s` " +
    "counts physical BRAKE_REQUEST edges. The ungraded `under-set speed (diagnostic)` exposure " +
    "fields and bounded route-relative cruise button/set-speed transitions are retained in the " +
    "JSONL.\n\n" +
    "| date | route | branch | opendbc | eng min | eng mi | crashes | track RMS | passthru RMS " +
    "| legacy gasf | legacy windf | follow gas | follow brk | burst/10s | ovr/10m | tko/10m | " +
    "lat CAN p95/max | lat sat | steer faults | FLAGS |\n" +
    "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n")
  lines = []
  for x in rows:
    flags = [c["check"] for c in x.get("verdicts", []) if not c["ok"]]
    # CUSTOM TOOLING: verdict names can contain `|`, which otherwise creates extra Markdown table
    # columns and shifts every field after FLAGS. Use an HTML entity so the label still renders.
    flags_text = (", ".join(flags) if flags else "none").replace("|", "&#124;")
    branch = x.get("git_branch") or "-"   # "-" = row predates provenance tracking
    odbc = x.get("opendbc_commit") or "-"
    lat_can = (f"{x['lat_output_torque_can_abs_p95']:.0f}/{x['lat_output_torque_can_abs_max']:.0f}"
               if isinstance(x.get('lat_output_torque_can_abs_p95'), (int, float)) else '-')
    lat_sat = (f"{x['lat_saturated_frac'] * 100:.1f}%"
               if isinstance(x.get('lat_saturated_frac'), (int, float)) else '-')
    steer_faults = (str(x['steer_fault_events'])
                    if isinstance(x.get('steer_fault_events'), (int, float)) else '-')
    lines.append(f"| {x['date']} | {x['route']} | {branch} | {odbc} | {num(x, 'engaged_min')} | " +
                 f"{num(x, 'engaged_mi')} | {x.get('crashes', '-')} | " +
                 f"{fmt(x.get('track_rms'))} | {fmt(x.get('passthrough_rms'))} | " +
                 f"{fmt(x.get('gasf_eff_mean'))} | {fmt(x.get('windf_mean'))} | " +
                 f"{fmt(x.get('follow_gas_rms'))} | {fmt(x.get('follow_brake_rms'))} | " +
                 f"{num(x, 'brake_toggle_max_10s', 0)} | " +
                 f"{num(x, 'override_rate')} | {num(x, 'takeover_rate')} | {lat_can} | {lat_sat} | " +
                 f"{steer_faults} | " +
                 f"{flags_text} |\n")
  LEDGER_MD.write_text(header + "".join(lines))


def main():
  ap = argparse.ArgumentParser(description="Validate a route against the Odyssey longitudinal watchlist")
  ap.add_argument("route")
  ap.add_argument("description", nargs="?")
  ap.add_argument("--no-ledger", action="store_true", help="print only, don't append to the ledger")
  args = ap.parse_args()
  if not args.no_ledger:
    evidence_root()

  segment_coverage = None
  if "/" in args.route or "|" in args.route:
    lr = LogReader(args.route)
  else:
    # Sort NUMERICALLY by segment index. os.listdir returns arbitrary order, and LogReader reads a
    # path list in the order given, so the unsorted version fed segments in shuffled order and
    # scrambled the whole timebase - producing negative log durations, absurd passthrough RMS and
    # degenerate 0.00 jerk. A lexical sort is not enough either: "--10" sorts before "--2".
    try:
      segs = _local_segment_names(args.route)
    except ValueError as e:
      raise SystemExit(str(e)) from e
    if not segs:
      raise SystemExit(f"no local segments matching '{args.route}' under {rlog_root()}")
    segment_coverage = _local_segment_coverage(segs)
    # RESOLVE the identifier to the full log id before it is ever used as a ledger key. A bare
    # prefix ("00000017") is a perfectly good way to name a local route, but _base_route's regex
    # needs the --hash, so an unresolved prefix falls through as a literal, misses the existing
    # row, and APPENDS A DUPLICATE instead of updating it. That happened on 2026-07-30 and
    # silently double-counted 26 drives in every cross-drive aggregate.
    args.route = _base_route(segs[0])
    lr = LogReader([os.path.join(rlog_root(), s, "rlog.zst") for s in segs])

  msgs = list(lr)
  if segment_coverage is not None:
    segment_coverage["whole_route"] = _is_recorded_whole_route(segment_coverage, msgs)
  cp = None
  for m in msgs:
    if m.which() == "carParams":
      cp = m.carParams
      break
  platform = cp.carFingerprint if cp else "UNKNOWN"

  alpha_longitudinal = (bool(cp.openpilotLongitudinalControl)
                        if cp is not None and platform == ODYSSEY else None)
  r = analyze(msgs, platform, alpha_longitudinal)
  r["local_segment_coverage"] = segment_coverage
  if segment_coverage and not segment_coverage["whole_route"]:
    r["notes"].append(f"PARTIAL route: segments {segment_coverage['first']}–{segment_coverage['last']}, " +
                      f"{segment_coverage['count']} available; metrics cover only recorded data.")
  if platform == ODYSSEY and alpha_longitudinal and not r.get("passive"):
    from compare_lateral_response import route_report, save_report
    authority = route_report(msgs, _base_route(args.route), provenance=_provenance(msgs))
    authority["segment_coverage"] = segment_coverage
    if not args.no_ledger and re.fullmatch(r"[0-9a-f]{8}--[0-9a-f]+", authority["route"]):
      if segment_coverage:
        from extract import _source_signature
        authority["sources"] = _source_signature([str(rlog_root()/s/"rlog.zst") for s in segs]).tolist()
      save_report(authority)
    r["steering_authority"] = {k: authority[k] for k in ("version", "tool_sha256", "wire", "exposure")}
  v = verdicts(r)

  print(f"\n=== validate_log: {args.route}  [{platform}] ===")
  if platform != ODYSSEY:
    print("  (not the Odyssey - watchlist telemetry semantics N/A; convergence + crashes only)")
  print(f"  coverage: {r['engaged_min']:.1f} min engaged / {r['log_min']:.1f} min logged " +
        f"({r['engaged_frac']*100:.0f}%), {r['engaged_mi']:.1f} mi engaged, " +
        f"max {r['vego_max']*2.237:.0f} mph")
  print(f"  code:     {r.get('git_branch') or '?'} @ {r.get('git_commit') or '?'}" +
        f"{' (DIRTY)' if r.get('git_dirty') else ''}")
  print(f"  source:   parent {r.get('git_commit_full') or '?'} / opendbc " +
        f"{r.get('opendbc_commit_full') or '?'}")
  print(f"  model:    {r.get('model_kind') or '?'} @ {r.get('model_blob_full') or '?'}")
  print(f"  state:    legacy_experimental={r.get('experimental_mode')!s} / " +
        f"personality={r.get('longitudinal_personality') or '?'}")
  mode = _control_mode_description(r)
  if mode is not None:
    print(f"  mode:     {mode}")
  if r.get("econ_valid_packets"):
    econ_min = f"{r['econ_engaged_min']:.1f} min engaged" if r.get("econ_engaged_min") is not None else "n/a"
    print(f"  econ:     {r['econ_on_packets']}/{r['econ_valid_packets']} valid packets ({econ_min})")
  for note in r["notes"]:
    print(f"  ! {note}")
  conv = {"controlsd crashes", "track RMS |aEgo-carControl|", "passthrough RMS",
          "gasfactor stability", "windfactor rail exposure", "windfactor shadow (offline)",
          "accel rail saturation"}
  driver = {"gas overrides", "brake takeovers"}
  configuration = {"Control mode (diagnostic)"}
  quality = {"following - gas domain", "following - brake domain",
             "achieved following - gas domain (diagnostic)",
             "achieved following - brake domain (diagnostic)",
             "under-set speed (diagnostic)",
             "cruise input (diagnostic)",
             "low-speed brake/accel conflict", "re-engagement brake lifecycle",
             "brake release hold (diagnostic)",
             "negative-request live gas (diagnostic)",
             "brake-domain transition bursts",
             "positive-request brake domain", "aEgo jerk (diagnostic)",
             "low-speed deceleration (diagnostic)"}
  lateral = {"lateral telemetry (diagnostic)", "lateral model tracking (diagnostic)",
             "lateral high-authority following (diagnostic)"}
  hardware = {"device thermal"}
  def show(group):
    for c in v:
      if c["check"] in group:
        print(f"    [{'OK  ' if c['ok'] else 'FLAG'}] {c['check']:<26} {c['detail']}")
        if not c["ok"] and c.get("status"):
          print(f"           -> {c['status']}")
  print("\n  CONVERGENCE / SAFETY")
  show(conv)
  if any(c["check"] in driver for c in v):
    print("\n  DRIVER PEDAL USE (recent engagement; inspect intent and command context)")
    show(driver)
  print("\n  WATCHLIST (cross-brand candidate tweaks)")
  show({c["check"] for c in v} - conv - driver - quality - hardware - lateral - configuration)
  print("\n  MODEL FOLLOWING (did the wire carry what CarController was asked?)")
  show(quality)
  if any(c["check"] in hardware for c in v):
    print("\n  DEVICE HARDWARE")
    show(hardware)
  if any(c["check"] in lateral for c in v):
    print("\n  LATERAL TELEMETRY (diagnostic, not lane-tracking proof)")
    show(lateral)
    if "steering_authority" in r:
      authority = r["steering_authority"]
      for exposure in authority["exposure"]:
        if exposure["width"] == 1 and exposure["driver_limit"] == 300:
          print(f"    steering authority: {exposure.get('blocks', 0)} supported one-second windows " +
                f"on {exposure.get('turns', 0)} turns {exposure.get('by_authority', {})}; " +
                f"{authority['wire']['extra_frames']} above-stock commands (diagnostic)")

  if not args.no_ledger:
    append_ledger(args.route, args.description, r, v)
    print(f"\n  ledger: appended to {LEDGER_MD.name} / {LEDGER_JSONL.name}")
    reviews = review_symptoms(args.route)
    if reviews:
      print("\n  EVENTS TO INSPECT (no tuning decision implied):")
      for s in reviews:
        print(f"    * {s}")
    report_thermal_advisory()


def report_thermal_advisory():
  """Cross-drive: should the device be coming out of the car while it's parked?

  A single hot start proves nothing - the device may simply not have cooled since the last drive
  (routes 00000015/00000016 are 2 minutes apart and the second came up at 73C for exactly that
  reason). So only COLD-START drives count: ones that began at least COLD_START_GAP_H after the
  previous drive ended, where temp_start really is the parked soak. Print-only; a human decides."""
  if not LEDGER_JSONL.exists():
    return
  rows = [json.loads(x) for x in LEDGER_JSONL.read_text().splitlines() if x.strip()]
  rows = [x for x in rows if x.get("start_wall") and x.get("temp_start") is not None]
  if not rows:
    return
  rows.sort(key=lambda x: x["start_wall"])

  cold = []
  for i, x in enumerate(rows):
    if i == 0:
      gap_h = None   # nothing before it; can't classify, so don't count it
    else:
      p = rows[i - 1]
      prev_end = p["start_wall"] + (p.get("log_min") or 0) * 60.0
      gap_h = (x["start_wall"] - prev_end) / 3600.0
    x["_gap_h"] = gap_h
    if gap_h is not None and gap_h >= COLD_START_GAP_H:
      cold.append(x)

  recent = cold[-5:]
  if not recent:
    print(f"\n  DEVICE THERMAL: no cold-start drive yet (need one starting >{COLD_START_GAP_H:.0f}h " +
          "after the previous drive ended). Until then a hot start can't be told from leftover " +
          "heat, so no parked-soak advice can be given.")
    return
  hot = [x for x in recent if x["temp_start"] >= SOAK_ADVISORY_C]
  worst = max(recent, key=lambda x: x["temp_start"])
  print(f"\n  DEVICE THERMAL ({len(recent)} cold-start drive(s), hottest start " +
        f"{worst['temp_start']:.0f}C after {worst['_gap_h']:.1f}h parked):")
  if hot:
    print(f"    *** PULL THE DEVICE WHEN PARKED *** {len(hot)} of the last {len(recent)} cold starts " +
          f"came up at/over {SOAK_ADVISORY_C:.0f}C, i.e. the parked car is soaking it to within " +
          f"reach of the {TEMP_OFFROAD_DANGER:.0f}C offroad-danger line before it does any work.")
    print("    Take it out of the car when not in use (or sunshade / shade-park) until the hot " +
          "weather passes. Re-check once cold starts drop back under " +
          f"{SOAK_ADVISORY_C:.0f}C.")
  else:
    print(f"    OK - hottest cold start is {worst['temp_start']:.0f}C, under the " +
          f"{SOAK_ADVISORY_C:.0f}C advisory line. Leaving it in the car is fine for now.")


if __name__ == "__main__":
  main()
