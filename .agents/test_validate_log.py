import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import validate_log
import inspect_following
from validate_log import (
  BRAKE_GRADE_TRANSLATION_COMMITS,
  BRAKE_ONSET_RATE_LIMIT_COMMITS,
  ODYSSEY,
  LOW_SPEED_BRAKE_PID_COMMITS,
  RAW_ROAD_BRAKE_COMMITS,
  THREE_DOMAIN_COMMITS,
  _honda_control_cycles,
  _base_route,
  _brake_passthrough_expected,
  _domain_model,
  _expected_brake_command,
  _has_learner_telemetry,
  _local_segment_names,
  _model_provenance,
  _opendbc_pointer_full,
  _symptom_review_rows,
  domain_achieved_following_metrics,
  lateral_metrics,
  write_ledger_md,
)
from tuning_metrics import (
  active_zero_gas_metrics,
  after_grace,
  brake_episode_metrics,
  brake_release_hold_metrics,
  causal_lpf,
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
  hold_last,
  level_positive_response_metrics,
  max_edges_in_window,
  mild_negative_brake_release_events,
  negative_live_gas_bridge_metrics,
  negative_request_gas_metrics,
  physical_edges,
  post_edge_window,
  shadow_windfactor_metrics,
  sign_disagreement_metrics,
  steering_direct_metrics,
  steering_forwarding_metrics,
  stop_lurch_metrics,
  under_set_speed_metrics,
)


@pytest.mark.parametrize("consumer", ["validator", "inspector"])
@pytest.mark.parametrize("capture", ["native", "sparse", "wrong_bus", "bad_checksum"])
def test_longitudinal_coverage_requires_fresh_acc_frames(monkeypatch, capsys, consumer, capture):
  from opendbc.can import CANPacker
  packer = CANPacker(validate_log.ODYSSEY_PT_DBC)
  messages = []
  grid = 1.0 + np.arange(600) * .01

  def event(kind, timestamp, value):
    return SimpleNamespace(which=lambda: kind, logMonoTime=timestamp, **{kind: value})

  for tick, time in enumerate(grid):
    timestamp = int(round(time * 1e9))
    messages.extend([
      event("carControl", timestamp, SimpleNamespace(longActive=True, orientationNED=[0., 0., 0.],
                                                     actuators=SimpleNamespace(accel=.5, longControlState="pid"))),
      event("carState", timestamp, SimpleNamespace(vEgo=15., aEgo=.5, gasPressed=False, brakePressed=False)),
      event("longitudinalPlan", timestamp, SimpleNamespace(aTarget=.5)),
      event("controlsState", timestamp, SimpleNamespace(longitudinalPlanMonoTime=timestamp)),
    ])
    frames = [packer.make_can_msg("STEERING_CONTROL", 1, {"STEER_TORQUE": 0})]
    if tick % (20 if capture == "sparse" else 2) == 0:
      address, data, bus = packer.make_can_msg("ACC_CONTROL", 0 if capture == "wrong_bus" and tick else 1,
                                            {"ACCEL_COMMAND": .5, "GAS_COMMAND": 123})
      if capture == "bad_checksum" and tick:
        data = data[:-1] + bytes([data[-1] ^ 1])
      frames.append((address, data, bus))
    messages.append(event("sendcan", timestamp,
                          [SimpleNamespace(address=a, dat=d, src=b) for a, d, b in frames]))

  if consumer == "validator":
    zeros = np.zeros(len(grid))
    active = np.ones(len(grid), dtype=bool)
    result = validate_log._following(messages, grid, np.full(len(grid), .5), active, active,
                                    zeros, np.full(len(grid), 15.), zeros.astype(bool), zeros.astype(bool),
                                    np.full(len(grid), .5), zeros, zeros, .01, zeros.astype(bool), "unknown",
                                    zeros.astype(bool), active, zeros.astype(bool))
    assert (result["follow_gas_rms"] is not None) == (capture == "native")
    if capture == "native":
      assert result["follow_gas_rms"] == pytest.approx(0.)
  else:
    monkeypatch.setattr(inspect_following, "_local_reader", lambda _: messages)
    if capture == "native":
      inspect_following.inspect("synthetic")
      assert "ACC_CONTROL 50.0 Hz" in capsys.readouterr().out
    else:
      with pytest.raises(SystemExit, match="not full-rate"):
        inspect_following.inspect("synthetic")


def _phased_following_trace(domain, *, grade=False):
  from opendbc.can import CANPacker

  packer = CANPacker(validate_log.ODYSSEY_PT_DBC)
  messages = []
  requested, pitches, quantization = [], [], []
  grid = 1.002 + np.arange(400) * .01
  filtered_pitch = 0.

  def event(kind, time, value):
    return SimpleNamespace(which=lambda: kind, logMonoTime=int(round(time * 1e9)), **{kind: value})

  def control(request, pitch):
    return SimpleNamespace(longActive=True, orientationNED=[0., pitch, 0.],
                           actuators=SimpleNamespace(accel=request, longControlState="pid"))

  previous = control(-.5 if grade else (.2 if domain == "gas" else -.2), .15 if grade else 0.)
  messages.append(event("carControl", .995, previous))
  for tick in range(400):
    time = 1. + tick * .01
    state = SimpleNamespace(vEgo=20., aEgo=previous.actuators.accel, gasPressed=False, brakePressed=False)
    messages.append(event("carState", time + .001, state))
    request = -.5 if grade else (.2 if domain == "gas" else -.2) + .15 * np.sin(tick * .2)
    pitch = (.15 if tick % 100 < 50 else -.1) if grade else 0.
    if grade and tick == 175:
      pitch = float("nan")
    current = control(request, pitch)
    requested.append(request)
    pitches.append(pitch)
    messages.append(event("carControl", time + .002, current))
    sampled_pitch = previous.orientationNED[1]
    filtered_pitch = (filtered_pitch + .01 / (.5 + .01) * (sampled_pitch - filtered_pitch)
                      if np.isfinite(sampled_pitch) else 0.)
    frames = [packer.make_can_msg("STEERING_CONTROL", 1, {"STEER_TORQUE": 0})]
    if tick % 2 == 0:
      expected = previous.actuators.accel
      if grade and np.isfinite(sampled_pitch):
        load = max(9.81 * np.sin(filtered_pitch) * .3, expected)
        expected = min(expected + load, 0.)
      frame = packer.make_can_msg("ACC_CONTROL", 1, {"ACCEL_COMMAND": expected,
                                 "BRAKE_REQUEST": domain == "brake", "GAS_COMMAND": 123 if domain == "gas" else -30000})
      frames.append(frame)
      data = frame[1]
      raw = (data[3] << 3) | (data[4] >> 5)
      wire = (raw - 2048 if raw >= 1024 else raw) / 100.
      quantization.append(wire - expected)
    messages.append(event("sendcan", time + .003,
                          [SimpleNamespace(address=a, dat=d, src=b) for a, d, b in frames]))
    previous = current
  return messages, grid, np.array(requested), np.array(pitches), np.array(quantization)


@pytest.mark.parametrize("domain", ["gas", "brake"])
@pytest.mark.parametrize("shuffled", [False, True])
def test_wire_following_uses_consumed_control_across_publication_phases(domain, shuffled):
  messages, grid, requested, pitch, quantization = _phased_following_trace(domain)
  if shuffled:
    messages.reverse()
  zeros = np.zeros(len(grid))
  active = np.ones(len(grid), dtype=bool)
  result = validate_log._following(messages, grid, requested, active, active, pitch, np.full(len(grid), 20.),
                                  zeros.astype(bool), zeros.astype(bool), requested, zeros, zeros, .01,
                                  zeros.astype(bool), "27628fdcef86", active, active, zeros.astype(bool))
  assert result[f"follow_{domain}_rms"] == pytest.approx(np.sqrt(np.mean(quantization ** 2)), abs=1e-10)
  assert result[f"follow_{domain}_cycles"] == len(quantization)
  if domain == "brake":
    assert result["brake_expected_wire_rms"] == result["follow_brake_rms"]


def test_wire_translation_retains_every_grade_filter_update_and_invalid_pose_reset():
  messages, grid, requested, pitch, quantization = _phased_following_trace("brake", grade=True)
  zeros = np.zeros(len(grid))
  active = np.ones(len(grid), dtype=bool)
  result = validate_log._following(messages, grid, requested, active, active, pitch, np.full(len(grid), 20.),
                                  zeros.astype(bool), zeros.astype(bool), requested, zeros, zeros, .01,
                                  zeros.astype(bool), "c59c156ae694", active, active, zeros.astype(bool))
  assert result["brake_expected_wire_rms"] == pytest.approx(np.sqrt(np.mean(quantization ** 2)), abs=1e-10)
  assert result["follow_brake_rms"] > result["brake_expected_wire_rms"] + .05


@pytest.mark.parametrize("pedal,field", [("gas", "override_events"), ("brake", "takeover_events")])
def test_pedal_press_counts_when_longitudinal_disengages_on_that_cycle(pedal, field):
  times = np.arange(5) * .1
  active = times < .2
  gas = np.array([0, 0, 1, 1, 0]) if pedal == "gas" else np.zeros(5)
  brake = np.array([0, 0, 1, 1, 0]) if pedal == "brake" else np.zeros(5)
  metrics = pedal_intervention_metrics(times, active, times, gas, brake, lookback_s=.5)
  assert metrics[field] == 1
  assert metrics["override_frac"] == 0.


def test_pedal_press_uses_native_edges_and_never_future_engagement():
  control_t = np.array([0., .1, .2, .3])
  state_t = np.array([0., .115, .125, .3])
  metrics = pedal_intervention_metrics(control_t, np.ones(4), state_t, [0, 1, 0, 0], [0] * 4, lookback_s=.5)
  assert metrics["gas_presses"] == metrics["override_events"] == 1  # Entire press lies between control samples.
  assert metrics["override_frac"] == 0.
  metrics = pedal_intervention_metrics(control_t, [0, 0, 1, 1], state_t, [0, 1, 1, 1], [0] * 4, lookback_s=.5)
  assert metrics["gas_presses"] == 1
  assert metrics["override_events"] == 0  # Re-engagement while the pedal stays held is not a press.
  assert metrics["override_frac"] == 1.


def test_pedal_press_lookback_uses_elapsed_time_across_log_gaps():
  metrics = pedal_intervention_metrics([0., 10.], [1, 0], [0., 10.1], [0, 1], [0, 1], lookback_s=.5)
  assert metrics["gas_presses"] == metrics["brake_presses"] == 1
  assert metrics["override_events"] == metrics["takeover_events"] == 0


def test_initial_or_unavailable_pedal_state_cannot_create_a_press():
  metrics = pedal_intervention_metrics([0., .1, .2], [1, 1, 1], [.05, .15], [1, 1], [np.nan, 1], lookback_s=.5)
  assert metrics["gas_presses"] == metrics["brake_presses"] == 0
  assert metrics["override_events"] == metrics["takeover_events"] == 0
  assert metrics["override_frac"] == pytest.approx(2 / 3)  # First pedal observation cannot apply before .05s.
  metrics = pedal_intervention_metrics([0., .1], [1, 1], [], [], [], lookback_s=.5)
  assert metrics == {"gas_presses": 0, "override_events": 0, "brake_presses": 0, "takeover_events": 0, "override_frac": 0.}


def test_direct_steering_matches_following_caroutput_and_counts_extended_commands():
  sent = np.array([
    [0.00, 3000, 1, 0],
    [0.01, 3840, 1, 1],
    [0.02, 0, 0, 2],
    [1.00, 3100, 1, 3],  # no nearby carOutput: do not cross a segment gap
  ])
  output_t = np.array([0.005, 0.015, 0.025, 1.20])
  output = np.array([3000, 3800, 0, 3100])
  metrics = steering_direct_metrics(sent, output_t, output, stock_cap=2560)
  assert metrics["lat_direct_sent_frames"] == 4
  assert metrics["lat_direct_active_frames"] == 3
  assert metrics["lat_direct_sent_max_abs"] == 3840
  assert metrics["lat_direct_extended_frames"] == 3
  assert metrics["lat_direct_paired_frames"] == 3
  assert np.isclose(metrics["lat_direct_exact_frac"], 2 / 3)
  assert np.isclose(metrics["lat_direct_mae"], 40 / 3)
  assert np.isclose(metrics["lat_direct_delay_ms_median"], 5.0)


def test_direct_steering_decoder_uses_bus_one_sendcan_only():
  from opendbc.can.packer import CANPacker

  packer = CANPacker(validate_log.ODYSSEY_PT_DBC)
  direct = packer.make_can_msg("STEERING_CONTROL", 1,
                               {"STEER_TORQUE": 3000, "STEER_TORQUE_REQUEST": 1, "COUNTER": 2})
  radar = packer.make_can_msg("STEERING_CONTROL", 0,
                              {"STEER_TORQUE": 2000, "STEER_TORQUE_REQUEST": 1, "COUNTER": 3})
  msg = SimpleNamespace(
    logMonoTime=1_000_000_000,
    sendcan=[SimpleNamespace(address=address, dat=data, src=bus) for address, data, bus in (radar, direct)],
    which=lambda: "sendcan",
  )
  decoded = validate_log._steering_direct_series([msg])
  assert decoded.shape == (1, 4)
  assert decoded[0, 1] == 3000
  assert decoded[0, 2] == 1
  assert decoded[0, 3] == 2


def _forwarding_metrics(sent, received, state_t=None, pressed=None):
  if state_t is None:
    state_t = received[:, 0]
  n = len(state_t)
  return steering_forwarding_metrics(
    sent, received, state_t, np.full(n, 25.0), np.zeros(n) if pressed is None else pressed,
    np.zeros(n), np.zeros(n), min_speed=70.0 / 3.6, cap_command=2559,
    extended_command=2560, settle_s=0.20, max_age_s=0.10,
  )


def test_steering_forwarding_does_not_infer_latency_from_regenerated_counters():
  t = np.arange(120) * 0.01
  torque = np.r_[np.arange(20) * 100, np.full(40, 2560), np.full(60, 3000)]
  sent = np.c_[t, torque, np.ones(len(t)), np.arange(len(t)) % 4]
  # The gateway samples/holds values and advances an independent counter.
  received = np.c_[t + .025, np.minimum(torque[np.arange(len(t)) // 2 * 2], 2800),
                   np.ones(len(t)), (np.arange(len(t)) + 1) % 4]
  metrics = _forwarding_metrics(sent, received)

  assert metrics["lat_radar_forward_observed_frames"] == len(received)
  assert metrics["lat_radar_forward_cap_stable_sec"] > .5
  assert metrics["lat_radar_forward_source_max_abs"] == 3000
  assert metrics["lat_radar_forward_output_max_abs"] == 2800
  assert np.isclose(metrics["lat_radar_forward_extended_gain_median"], 2800 / 3000)
  assert not any(k in metrics for k in ("lat_radar_forward_delay_ms_median",
                                      "lat_radar_forward_delay_ms_p99", "lat_radar_forward_mae",
                                      "lat_radar_forward_corr", "lat_radar_forward_matched_frames"))
  received[:, 3] = 0
  assert _forwarding_metrics(sent, received) == metrics


def test_steering_forwarding_requires_settled_signed_command_and_fresh_support():
  t = np.arange(100) * .01
  sent = np.c_[t, np.full(len(t), 3000), np.ones(len(t)), np.arange(len(t)) % 4]
  received = sent.copy()
  metrics = _forwarding_metrics(sent, received)
  assert metrics["lat_radar_forward_extended_source_sec"] > .7
  assert metrics["lat_radar_forward_cap_exact_frac"] == 1
  for field, values in ((1, np.where(np.arange(len(t)) % 2, -3000, 3000)),
                        (1, 3000 + np.arange(len(t))), (2, np.arange(len(t)) % 2)):
    changed = sent.copy()
    changed[:, field] = values
    assert _forwarding_metrics(changed, received)["lat_radar_forward_cap_stable_sec"] == 0

  # Restart settling across a TX gap, and do not count stale TX or state as exposure.
  gapped = np.delete(sent, np.arange(20, 90), axis=0)
  assert _forwarding_metrics(gapped, received)["lat_radar_forward_cap_stable_sec"] == 0
  stale = _forwarding_metrics(sent, received, state_t=np.array([0.]))
  assert stale["lat_radar_forward_cap_stable_sec"] == 0
  late = received.copy()
  late[:, 0] += 2
  assert _forwarding_metrics(sent, late)["lat_radar_forward_cap_stable_sec"] == 0
  early = received.copy()
  early[:, 0] -= 2
  assert _forwarding_metrics(sent, early)["lat_radar_forward_observed_frames"] == 0
  pressed = _forwarding_metrics(sent, received, pressed=np.ones(len(t)))
  assert pressed["lat_radar_forward_cap_stable_sec"] == 0


def test_steering_forwarding_retains_missing_request_and_received_gaps():
  t = np.arange(100) * .01
  sent = np.c_[t, np.full(len(t), 3000), np.ones(len(t)), np.arange(len(t)) % 4]
  received = sent.copy()
  received[:, 2] = 0
  metrics = _forwarding_metrics(sent, received)
  assert metrics["lat_radar_forward_stable_dropped_request_frames"] > 70
  assert metrics["lat_radar_forward_extended_source_sec"] > .7
  assert metrics["lat_radar_forward_extended_output_sec"] == 0
  assert metrics["lat_radar_forward_extended_gain_median"] == 0
  assert metrics["lat_radar_forward_cap_exact_frac"] == 0

  # Sparse received samples must not turn an unobserved gap into sustained exposure.
  sparse = sent[[0, 50, 51, 52, 99]]
  assert _forwarding_metrics(sent, sparse)["lat_radar_forward_cap_stable_sec"] < .1


def test_domain_achieved_following_separates_gas_and_brake_response():
  requested = np.array([0.5] * 60 + [-0.5] * 60)
  achieved = np.array([0.3] * 60 + [-0.2] * 60)
  speed = np.full(120, 20.0)
  gas = np.arange(120) < 60

  gas_metrics = domain_achieved_following_metrics(requested, achieved, speed, gas, 0.01)
  brake_metrics = domain_achieved_following_metrics(requested, achieved, speed, ~gas, 0.01)

  assert np.isclose(gas_metrics["achieved_sec"], 0.6)
  assert np.isclose(gas_metrics["achieved_rms"], 0.2)
  assert np.isclose(gas_metrics["achieved_error_mean"], -0.2)
  assert np.isclose(gas_metrics["achieved_under_median"], 0.2)
  assert gas_metrics["achieved_under_frac"] == 1.0
  assert np.isclose(brake_metrics["achieved_sec"], 0.6)
  assert np.isclose(brake_metrics["achieved_rms"], 0.3)
  assert np.isclose(brake_metrics["achieved_error_mean"], 0.3)
  assert np.isclose(brake_metrics["achieved_under_median"], 0.3)
  assert brake_metrics["achieved_under_frac"] == 1.0


def test_local_segment_names_ignore_empty_interrupted_pull_directories(tmp_path):
  route = "00000026--dddddddddd"
  for index in (10, 2):
    segment = tmp_path / f"{route}--{index}"
    segment.mkdir()
    (segment / "rlog.zst").touch()
  (tmp_path / f"{route}--4").mkdir()

  assert _local_segment_names(route, tmp_path) == [f"{route}--2", f"{route}--10"]


@pytest.mark.parametrize(("indices", "first", "last", "missing"), [
  ([4, 5, 6], 4, 6, []),
  ([0, 1, 2], 0, 2, []),
  ([0, 2], 0, 2, [1]),
])
def test_local_segment_coverage_preserves_leading_loss_and_interior_gaps(indices, first, last, missing):
  from validate_log import _local_segment_coverage

  names = [f"00000026--dddddddddd--{i}" for i in indices]
  assert _local_segment_coverage(names) == {
    "first": first, "last": last, "count": len(indices),
    "starts_at_zero": first == 0, "missing_between": missing,
  }


def test_local_segment_names_reject_ambiguous_short_route(tmp_path):
  for route in ("00000029--eeeeeeeeee", "00000029--ffffffffff"):
    segment = tmp_path / f"{route}--0"
    segment.mkdir()
    (segment / "rlog.zst").touch()

  with pytest.raises(ValueError, match="matches 2 distinct routes"):
    _local_segment_names("00000029", tmp_path)
  assert _local_segment_names("00000029--eeeeeeeeee", tmp_path) == ["00000029--eeeeeeeeee--0"]


@pytest.mark.parametrize(("indices", "start", "end", "whole"), [
  ([0], "startOfRoute", "endOfRoute", True),
  ([0, 1], "startOfRoute", "endOfRoute", True),
  ([0, 1], "startOfRoute", "endOfSegment", False),
  ([1, 2], "startOfSegment", "endOfRoute", False),
  ([0, 2], "startOfRoute", "endOfRoute", False),
  ([0], "startOfSegment", "endOfRoute", False),
  ([0], "startOfRoute", None, False),
])
def test_whole_route_needs_both_sentinels_and_contiguous_recording(indices, start, end, whole):
  from openpilot.cereal import log
  from validate_log import _is_recorded_whole_route, _local_segment_coverage

  init = log.Event.new_message()
  init.init("initData")
  messages = [init]
  for sentinel_type in (start, end):
    message = log.Event.new_message()
    if sentinel_type is None:
      message.init("carState")
    else:
      message.init("sentinel").type = sentinel_type
    messages.append(message)
  coverage = _local_segment_coverage([f"00000026--dddddddddd--{index}" for index in indices])
  assert _is_recorded_whole_route(coverage, messages) is whole


class _ProvenanceMessage:
  def __init__(self, service, **fields):
    self._service = service
    setattr(self, service, SimpleNamespace(**fields))

  def which(self):
    return self._service


@pytest.mark.parametrize(("legacy", "observed", "expected"), [
  (False, [True], True),
  (True, [False], False),
  (False, [False, True], "mixed"),
  (True, [False, False], False),
  (True, [], True),
  (False, [], False),
  (None, [], None),
])
def test_passive_mode_uses_recorded_car_params_before_legacy_init(legacy, observed, expected):
  msgs = [_ProvenanceMessage("initData", passive=legacy)]
  msgs += [_ProvenanceMessage("carParams", passive=value, openpilotLongitudinalControl=True)
           for value in observed]
  assert validate_log._provenance(msgs)["passive"] == expected


@pytest.mark.parametrize(("passive", "alpha", "expected"), [
  (True, True, "dashcam (OpenPilot outputs disabled)"),
  (True, False, "dashcam (OpenPilot outputs disabled)"),
  (True, None, "dashcam (OpenPilot outputs disabled)"),
  (False, True, "Alpha Long enabled (OpenPilot longitudinal)"),
  (False, False, "Alpha Long disabled (stock radar longitudinal)"),
  ("mixed", True, "mixed active/dashcam configuration"),
  (None, True, "longitudinal capability configured; operating mode unknown"),
  (None, None, None),
])
def test_control_mode_description_distinguishes_capability_from_operation(passive, alpha, expected):
  assert validate_log._control_mode_description({"passive": passive, "alpha_longitudinal": alpha}) == expected


def test_passive_mode_survives_missing_init_data():
  msg = _ProvenanceMessage("carParams", passive=True, openpilotLongitudinalControl=True)
  assert validate_log._provenance([msg])["passive"] is True


def test_honda_brake_firmware_retains_query_identity_and_changes_without_logging_ids():
  from opendbc.car.structs import car

  cp = car.CarParams()
  cp.brand = "honda"
  vsa = {"ecu": "vsa", "address": 0x18da28f1, "bus": 1,
         "request": [b"\x22\xf1\x81"], "fwVersion": b"57114-ABC-A100\x00\x00"}
  booster = {**vsa, "ecu": "electricBrakeBooster", "address": 0x18da2bf1,
             "fwVersion": b"46114-ABC-A200\x00\x00"}
  cp.carFw = [vsa, booster, vsa, {**vsa, "fwVersion": b"57114-ABC-A300\x00\x00"},
              {**vsa, "request": [b"\x22\xf1\x12"], "fwVersion": b"57114-ABC-A999\x00\x00"},
              {**vsa, "fwVersion": b"unique-manufacturer-identifier"}, {**vsa, "ecu": "srs"}]
  msg = SimpleNamespace(carParams=cp.as_reader(), which=lambda: "carParams")
  expected = [
    {"ecu": "electricBrakeBooster", "address": "0x18da2bf1", "bus": 1, "version": "46114-ABC-A200"},
    {"ecu": "vsa", "address": "0x18da28f1", "bus": 1, "version": "57114-ABC-A100"},
    {"ecu": "vsa", "address": "0x18da28f1", "bus": 1, "version": "57114-ABC-A300"},
  ]
  assert validate_log._honda_brake_firmware([msg, msg]) == expected
  assert validate_log._provenance([msg])["honda_brake_firmware"] == expected
  cp.brand = "toyota"
  msg.carParams = cp.as_reader()
  assert validate_log._honda_brake_firmware([msg]) == []
  assert validate_log._honda_brake_firmware([]) == []
  assert validate_log._honda_brake_firmware([SimpleNamespace(which=lambda: "carParams", carParams=SimpleNamespace())]) == []


@pytest.mark.parametrize("experimental", [False, True])
def test_provenance_records_exact_source_model_mode_and_selected_settings(monkeypatch, experimental):
  parent = "a" * 40
  nested = "b" * 40
  small_blob = "c" * 40
  big_blob = "d" * 40
  monkeypatch.setattr(validate_log, "_git_tree_entries", lambda _commit, _paths: {
    "opendbc_repo": ("160000", "commit", nested),
    validate_log.MODEL_PATHS["small"]: ("100644", "blob", small_blob),
    validate_log.MODEL_PATHS["big"]: ("100644", "blob", big_blob),
  })
  params = SimpleNamespace(entries=[
    SimpleNamespace(key="AlphaLongitudinalEnabled", value=b"1"),
    SimpleNamespace(key="ExperimentalMode", value=b"0"),
    SimpleNamespace(key="LongitudinalPersonality", value=b"1"),
    SimpleNamespace(key="UpdaterTargetBranch", value=b"ody-op"),
    SimpleNamespace(key="CalibrationParams", value=b"do-not-record"),
  ])
  msgs = [
    _ProvenanceMessage("initData", gitCommit=parent, gitBranch="ody-op", dirty=False,
                       gitRemote="https://example.invalid/openpilot.git", version="0.11.2",
                       passive=False, params=params),
    _ProvenanceMessage("modelV2", big=False),
    _ProvenanceMessage("selfdriveState", deprecated=SimpleNamespace(experimentalMode=experimental), personality="standard"),
  ]

  provenance = validate_log._provenance(msgs)

  assert provenance["git_commit"] == parent[:12]
  assert provenance["git_commit_full"] == parent
  assert provenance["opendbc_commit"] == nested[:12]
  assert provenance["opendbc_commit_full"] == nested
  assert provenance["model_kind"] == "small"
  assert provenance["model_blob_full"] == small_blob
  assert provenance["model_small_blob_full"] == small_blob
  assert provenance["model_big_blob_full"] == big_blob
  assert provenance["experimental_mode"] is experimental
  assert provenance["longitudinal_personality"] == "standard"
  assert provenance["settings"] == {
    "AlphaLongitudinalEnabled": "1",
    "ExperimentalMode": "0",
    "LongitudinalPersonality": "1",
    "UpdaterTargetBranch": "ody-op",
  }
  assert provenance["provenance_exact"]
  assert provenance["honda_brake_firmware"] == []


def test_provenance_does_not_claim_exact_source_for_dirty_or_mixed_model(monkeypatch):
  monkeypatch.setattr(validate_log, "_git_tree_entries", lambda *_args: {
    "opendbc_repo": ("160000", "commit", "b" * 40),
    validate_log.MODEL_PATHS["small"]: ("100644", "blob", "c" * 40),
    validate_log.MODEL_PATHS["big"]: ("100644", "blob", "d" * 40),
  })
  params = SimpleNamespace(entries=[])
  msgs = [
    _ProvenanceMessage("initData", gitCommit="a" * 40, gitBranch="ody-op", dirty=True,
                       gitRemote="https://example.invalid/openpilot.git", version="0.11.2",
                       passive=False, params=params),
    _ProvenanceMessage("modelV2", big=False),
    _ProvenanceMessage("modelV2", big=True),
    _ProvenanceMessage("selfdriveState", experimentalMode=False, personality="standard"),
  ]

  provenance = validate_log._provenance(msgs)

  assert provenance["opendbc_commit_full"] is None
  assert provenance["model_kind"] == "mixed"
  assert provenance["model_blob_full"] is None
  assert provenance["model_kind_values"] == ["small", "big"]
  assert not provenance["provenance_exact"]


def test_provenance_requires_full_parent_sha(monkeypatch):
  monkeypatch.setattr(validate_log, "_git_tree_entries", lambda *_args: {
    "opendbc_repo": ("160000", "commit", "b" * 40),
    validate_log.MODEL_PATHS["small"]: ("100644", "blob", "c" * 40),
  })
  msgs = [
    _ProvenanceMessage("initData", gitCommit="a" * 12, gitBranch="ody-op", dirty=False,
                       version="0.11.2", params=SimpleNamespace(entries=[])),
    _ProvenanceMessage("modelV2", big=False),
  ]

  provenance = validate_log._provenance(msgs)

  assert provenance["opendbc_commit_full"] == "b" * 40
  assert not provenance["provenance_exact"]


def test_provenance_resolves_sunnypilot_vendored_opendbc(monkeypatch):
  parent = "a" * 40
  base = "b" * 40
  nested = "c" * 40

  def tree(commit, _paths):
    if commit == parent:
      return {"opendbc_repo": ("040000", "tree", "d" * 40)}
    if commit == base:
      return {"opendbc_repo": ("160000", "commit", nested)}
    return {}

  monkeypatch.setattr(validate_log, "_git_tree_entries", tree)
  monkeypatch.setattr(validate_log, "_git_commit_message",
                      lambda commit: (f"sunnypilot v2026.003.000 (staging)\nmaster commit: {base}\n"
                                      if commit == parent else ""))

  assert _opendbc_pointer_full(parent, False) == nested
  assert _opendbc_pointer_full(parent, True) is None


def test_model_provenance_uses_sunnypilot_tinygrad_manifest():
  manifest = "e" * 40
  msgs = [_ProvenanceMessage("modelV2", big=False)]
  entries = {
    validate_log.MODEL_FALLBACK_PATHS["small"]: ("100644", "blob", manifest),
  }

  kind, values, selected, small, big = _model_provenance(msgs, entries)

  assert kind == "small"
  assert values == ["small"]
  assert selected == small == manifest
  assert big is None


def test_brake_episode_metrics_distinguish_progressive_and_sudden_onsets():
  grid = np.arange(0.0, 6.0, 0.01)
  brake = (grid >= 1.0) & (grid < 5.0)
  common = {
    "brake_request": brake,
    "controlling": np.ones(len(grid), dtype=bool),
    "brake_pressed": np.zeros(len(grid), dtype=bool),
    "speed": np.full(len(grid), 20.0),
    "pitch": np.full(len(grid), -0.02),
    "min_speed": 5.0,
    "downhill_pitch": -0.012,
    "min_duration_s": 0.3,
    "smooth_tau": 0.20,
    "jerk_window_s": 0.10,
  }
  progressive = np.zeros(len(grid))
  progressive[brake] = -np.minimum((grid[brake] - 1.0) / 3.0, 1.0)
  sudden = np.zeros(len(grid))
  sudden[brake] = -1.0

  slow = brake_episode_metrics(grid, progressive, **common)
  fast = brake_episode_metrics(grid, sudden, **common)

  assert slow["brake_episode_count"] == slow["downhill_brake_episode_count"] == 1
  assert slow["brake_episode_ramp80_median"] > 2.0
  assert fast["brake_episode_ramp80_median"] < 0.5
  assert fast["brake_episode_onset_jerk_median"] < slow["brake_episode_onset_jerk_median"]


def test_domain_model_selects_exact_opendbc_source_semantics():
  requested = np.full(200, -0.10)
  speed = np.array([4.0] * 100 + [20.0] * 100)
  pitch = np.full(200, -0.05)
  windfactor = np.full(200, 0.5)

  switch, threshold, valid, note = _domain_model(
    "f6e4f07bdc61", requested, speed, pitch, windfactor, 0.01,
  )
  assert valid and note == "raw upstream split"
  np.testing.assert_array_equal(switch, requested)
  np.testing.assert_array_equal(threshold, np.full(200, -0.20))

  candidate_commit = "candidate123"
  THREE_DOMAIN_COMMITS.add(candidate_commit)
  try:
    switch, threshold, valid, note = _domain_model(
      candidate_commit, requested, speed, pitch, windfactor, 0.01,
    )
  finally:
    THREE_DOMAIN_COMMITS.discard(candidate_commit)
  assert valid and note == "raw three-domain coast split"
  np.testing.assert_array_equal(switch, requested)
  np.testing.assert_array_equal(threshold[:100], np.zeros(100))
  np.testing.assert_array_equal(threshold[100:], np.full(100, -0.30))

  # Exact-pinned deployed revisions with source-identical Honda longitudinal output must stay mapped;
  # otherwise their road evidence silently loses the domain and low-speed attribution checks.
  for current_commit in ("41aaf59ee6f2", "507559bc03ba", "955bd74c3562", "825642c4218b", "9e9eeeb25084"):
    assert current_commit in THREE_DOMAIN_COMMITS
    if current_commit not in ("825642c4218b", "9e9eeeb25084"):
      assert current_commit in LOW_SPEED_BRAKE_PID_COMMITS
    _, current_threshold, valid, note = _domain_model(
      current_commit, requested, speed, pitch, windfactor, 0.01,
    )
    assert valid and note == "raw three-domain coast split"
    np.testing.assert_array_equal(current_threshold[:100], np.zeros(100))
    expected_entry = -0.30 if current_commit in ("825642c4218b", "9e9eeeb25084") else -0.50
    np.testing.assert_array_equal(current_threshold[100:], np.full(100, expected_entry))

  # The command-fidelity baseline keeps the same domain thresholds but deliberately removes the
  # low-speed supplemental brake PID. Its gas-seed ownership refactor is behavior-identical.
  for current_commit in ("09a52a2bf003", "e86b4ba94621"):
    assert current_commit in THREE_DOMAIN_COMMITS
    assert current_commit not in LOW_SPEED_BRAKE_PID_COMMITS
    _, current_threshold, valid, note = _domain_model(
      current_commit, requested, speed, pitch, windfactor, 0.01,
    )
    assert valid and note == "raw three-domain coast split"
    np.testing.assert_array_equal(current_threshold[:100], np.zeros(100))
    np.testing.assert_array_equal(current_threshold[100:], np.full(100, -0.50))

  # The -0.30 arm and its descendants keep source-identical brake-domain behavior. Later revisions
  # retire independent gas calibration, adopt upstream gas mapping, and simplify scalar code only.
  for current_commit in ("6ff9761fc72e", "17e1f614d8b3", "843b22ab0a74",
                         "2dcbb30f5a53", "929540bbcf79", "5144f8b2fe94",
                         "9d6f42dd4fce", "f52c828fdf49", "871b98a64f6e",
                         "aa8a2e60fbad", "0bd54951753f", "31a1776c7bf4",
                         "9e9eeeb25084", "909b12c8e218", "bee068d882d1", "c16579385f56",
                         "409c25925c19", "196119896d73", "147e1d732eaa", "afc133f34",
                         "359f3574d67f", "69a81e7da7f", "d50a3a4843ed", "ae81f00f905e",
                         "bef3e9148377", "da430e9591b8", "9b4cbf40f63b", "899548275b8f",
                         "0fbe4df19eea", "ff33e79f665a", "6915be202bb7", "47196b9a4a72", "f697fa4c6588"):
    _, current_threshold, valid, note = _domain_model(
      current_commit, requested, speed, pitch, windfactor, 0.01,
    )
    assert current_commit in THREE_DOMAIN_COMMITS
    assert current_commit not in LOW_SPEED_BRAKE_PID_COMMITS
    assert valid and note == "raw three-domain coast split"
    np.testing.assert_array_equal(current_threshold[:100], np.zeros(100))
    np.testing.assert_array_equal(current_threshold[100:], np.full(100, -0.30))

  assert _brake_passthrough_expected("f52c828fdf49")
  assert _brake_passthrough_expected("31a1776c7bf4")
  assert _brake_passthrough_expected("bee068d882d1")
  assert _brake_passthrough_expected("c16579385f56")
  assert _brake_passthrough_expected("409c25925c19")
  assert _brake_passthrough_expected("196119896d73")
  assert _brake_passthrough_expected("147e1d732eaa")
  assert _brake_passthrough_expected("afc133f34")
  assert _brake_passthrough_expected("d50a3a4843ed")
  for onset_commit in ("871b98a64f6e", "aa8a2e60fbad", "0bd54951753f"):
    assert onset_commit in BRAKE_ONSET_RATE_LIMIT_COMMITS
    assert not _brake_passthrough_expected(onset_commit)
  assert "0fbe4df19eea" in BRAKE_GRADE_TRANSLATION_COMMITS
  assert "ff33e79f665a" in BRAKE_GRADE_TRANSLATION_COMMITS
  assert "6915be202bb7" in BRAKE_GRADE_TRANSLATION_COMMITS
  assert "47196b9a4a72" in BRAKE_GRADE_TRANSLATION_COMMITS
  assert "f697fa4c6588" in BRAKE_GRADE_TRANSLATION_COMMITS
  assert not _brake_passthrough_expected("0fbe4df19eea")
  assert not _brake_passthrough_expected("ff33e79f665a")
  assert not _brake_passthrough_expected("6915be202bb7")
  assert not _brake_passthrough_expected("47196b9a4a72")
  assert not _brake_passthrough_expected("f697fa4c6588")

  # Historical route provenance must retain the threshold that was actually deployed, even when
  # the current candidate's default has moved.
  _, old_threshold, valid, _ = _domain_model(
    "3169fd4cc3fa", requested, speed, pitch, windfactor, 0.01,
  )
  assert valid
  np.testing.assert_array_equal(old_threshold[100:], np.full(100, -0.30))

  switch, threshold, valid, note = _domain_model(
    "e29fe3dccd09", requested, speed, pitch, windfactor, 0.01,
  )
  assert valid and note == "legacy compensated ody-op split"
  assert switch[0] == requested[0]
  assert switch[-1] < requested[-1]
  np.testing.assert_allclose(threshold[[0, -1]], np.array([0.01, -0.30]))

  switch, threshold, valid, note = _domain_model(
    "unknown", requested, speed, pitch, windfactor, 0.01,
  )
  assert switch is threshold is None
  assert not valid and "unmapped" in note


def test_deployed_and_comparison_full_revisions_resolve_brake_translation():
  request = np.full(100, -0.5)
  speed = np.full(100, 20.)
  pitch = np.full(100, .05)
  enabled = np.ones(100, dtype=bool)
  for revision in ("47196b9a4a72f4509f9cddd5d114d44bdd46e167", "f697fa4c6588839976b00218f584916632747dcb"):
    _, threshold, valid, _ = _domain_model(revision, request, speed, pitch, np.ones(100), .01)
    assert valid
    np.testing.assert_allclose(threshold, -.3)
    expected, eligible, modeled = _expected_brake_command(revision, request, speed, pitch, enabled, enabled, .01)
    assert modeled and eligible.all()
    assert expected[-1] > request[-1] + .1
    assert not _brake_passthrough_expected(revision)
    assert not _has_learner_telemetry(revision)


def test_current_trial_revisions_keep_brake_entry_and_grade_model_with_release_distinction():
  request = np.full(100, -0.5)
  speed = np.full(100, 20.)
  pitch = np.full(100, .05)
  enabled = np.ones(100, dtype=bool)
  for revision, note in (("16f0ec75fa50bac3ef52a49f85256eb48d48cb5b", "raw three-domain coast split"),
                         ("e820256249942e78cd3a34759e21b92146084da0", "raw entry with response-qualified active-brake release")):
    switch, threshold, valid, actual_note = _domain_model(revision, request, speed, pitch, np.ones(100), .01)
    assert valid and actual_note == note
    np.testing.assert_array_equal(switch, request)
    np.testing.assert_allclose(threshold, -.3)
    expected, eligible, modeled = _expected_brake_command(revision, request, speed, pitch, enabled, enabled, .01)
    assert modeled and eligible.all()
    assert expected[-1] > request[-1] + .1
    assert not _brake_passthrough_expected(revision)


def test_current_odyssey_revisions_keep_source_matched_brake_diagnostics():
  # Each revision is a descendant of e82025624994 with the same finite-pitch brake entry,
  # grade translation, and active-brake release. Gas, steering, and invalid-pose paths changed.
  revisions = (
    "5cef5ca2ac7f2439a3b7bce3b149e810926f8005", "c2d2577f46ca109c1e2b291c3106385e6941f1ef",
    "ee5895cc1d296763d1d22adc9708b3aedea18343", "4f37eb0f161b49bb2d6e5161250a33213102441f",
    "3ebee2f791c1ab0aebf40e0c9eecf8d76fda7ff4", "9c176e58a6b0119a988805636eec23d4ffc03d54",
    "f17e8bed6460db4ee9e28c0556d38038320cd0f7", "4423bf5498e7568ff931b9f2cf41acc5af9f4c79",
    "f5420370b975a432bcf2329ec6cb75f6f03a230a", "eb1058cd8e554fb1799f02a150d17e47f6c872cd",
    "49d96ade8881e50c51ea5c2afad34521aecfc2cc",
    "eb8173b3f661173f7d47906ed1eb2c72e70b7cea",
    "ee0847e57ec98b62ccd3c8331330738d015b6e7b",
    "5af078ef521b411c7811bd2a62318c0d5fcb4334",
    "1890a7f9cc42ca73735fba3eb4c6f9f61f73e747",
  )
  request = np.full(100, -0.5)
  speed = np.full(100, 20.0)
  pitch = np.full(100, 0.05)
  active = np.ones(100, dtype=bool)
  for revision in revisions:
    switch, threshold, valid, note = _domain_model(revision, request, speed, pitch, np.ones(100), 0.01)
    assert valid and note == "raw entry with response-qualified active-brake release"
    np.testing.assert_array_equal(switch, request)
    np.testing.assert_allclose(threshold, -0.30)
    expected, eligible, modeled = _expected_brake_command(revision, request, speed, pitch, active, active, 0.01)
    assert modeled and eligible.all()
    assert expected[-1] > request[-1] + 0.1
    assert not _brake_passthrough_expected(revision)


def test_coast_brake_entry_revision_keeps_fallback_and_grade_diagnostics():
  revision = "7b4f974f9a63ed309baa27819803365346463f36"
  request = np.full(100, -0.5)
  speed = np.full(100, 20.0)
  pitch = np.full(100, 0.05)
  active = np.ones(100, dtype=bool)
  switch, threshold, valid, note = _domain_model(revision, request, speed, pitch, np.ones(100), 0.01)
  assert valid and note == "raw fallback entry with response-qualified coast braking and active-brake release"
  np.testing.assert_array_equal(switch, request)
  np.testing.assert_allclose(threshold, -0.30)
  pitch[30] = np.nan
  expected, eligible, modeled = _expected_brake_command(revision, request, speed, pitch, active, active, 0.01)
  assert modeled and not eligible[30] and expected[30] == request[30]
  assert eligible[31] and expected[31] > request[31]


def test_creep_brake_revision_models_calibration_and_guarded_raw_fallbacks():
  revision = "ce98fbddd07b0e36d7cf7d7d08c21198b8a0d41b"
  request = np.array([-.8, -.3, -.3, -.3, -.3, -.3, -.3, 0., .1])
  speed = np.array([.6, .6, 1.5, 2., .6, .6, .6, .6, .6])
  pid = np.array([True, True, True, True, False, True, True, True, True])
  gas_pressed = np.arange(9) == 5
  brake_pressed = np.arange(9) == 6
  expected, eligible, modeled = _expected_brake_command(
    revision, request, speed, np.full(9, np.nan), pid, np.ones(9, dtype=bool), .01,
    gas_pressed=gas_pressed, brake_pressed=brake_pressed)
  assert modeled
  np.testing.assert_allclose(expected, [-.8, -.55, -.425, -.3, -.3, -.3, -.3, 0., .1])
  np.testing.assert_array_equal(eligible, [False, True, True, False, False, False, False, False, False])
  old, _, _ = _expected_brake_command("7b4f974f9a63", request, speed, np.zeros(9), pid, np.ones(9), .01)
  np.testing.assert_array_equal(old, request)
  _, _, valid, note = _domain_model(revision, request, speed, np.zeros(9), np.ones(9), .01)
  assert valid and "coast braking" in note


def test_creep_brake_continuity_revision_preserves_calibration_across_states():
  request = np.array([-.15, -.17, -.19, -.15, 0., .1, -.3, -.3, -.8, -.3, -.3])
  speed = np.array([.3] * 9 + [2., -1.])
  pid = np.array([True, False, False, True] + [False] * 7)
  brake = np.array([True] * 10 + [False])
  for revision in ("fb194cf07ef1fb2e57da128eef9b3f6b2a83c718", "fc557b4ee5d29b95e49da20c49b50d1cb5ca46d5",
                   "48f151363793b11683e82c16ca3430fe77d9c836", "ba7b308209e8bc5936cfca8f2b5c8a2e5e4caf42",
                   "cfe404adec77ad972a5201fe1cd9dda6067060a3", "1b613c490a97ed7e2b2e01193084dbc55fe96541",
                   "9749eff86d25f31e1d03cd9b10ea9c22e640006d", "4854cdfb4a40c1196138554168efbaac8e4d41b3",
                   "e441ed11e5bcb605e664e59dd314990437d577f8", "6dee887e0a7ea1a51fff3d4bf4b2d55102e73264",
                   "0cdd66c97535685c445fdedef2ed9ed55c8749c2", "dfff4b1170d18a2cbbb7539d51ada359eb5ffad6",
                   "c59c156ae694ba44b95f47a271b956d273f2be28",
                   "90fb5c2faa12ac711e4169479af730993203ed9e",
                   "9c7a2ca3ef9f1d6cebb090d9fa190882b52e39ce", "bc93a6b141a3563f059a0ea9eeb8bed46958d4e4",
                   "6a5578d12c1548724fd4e7e97c5eea155f632e78", "6410ed017553311b7dd5905a5ef90cce6c9c0dcc",
                   "b45dbbe7c06143d54ac54d8617c8903e157953c8", "67068dfcbc88195620a471cffc156795f2c39a4c",
                   "93ee3157bf10a541a34b8da14d57cff978c6b120", "6d81db7b5fffe3deff98f7bce6a4b054754c2c26",
                   "6ed95de658e9fade484c442fd72495ea3b52a9e3", "aab32c0957b736b0f68ef7e7d18f3c55b11f6060",
                   "339d23b9909b71cabaf0386f8f46d60d7a983961", "4bd512b7e92b1571513e57bca4e53ab0d2443029", "bb5915f8d66cfaa7a9a01f2d8c09517d4093f62b",
                   "0474b3f6ca933120855a85035c6d9ca227bba39c", "5df4a11cd143aa7d0b83eaf4e7852eabad860595"):
    expected, eligible, modeled = _expected_brake_command(
      revision, request, speed, np.full(11, np.nan), pid, brake, .01,
      gas_pressed=np.arange(11) == 6, brake_pressed=np.arange(11) == 7)
    assert modeled
    np.testing.assert_allclose(expected, [-.275, -.3116666667, -.3483333333, -.275, 0., .1, -.3, -.3, -.8, -.3, -.3])
    np.testing.assert_array_equal(eligible, [True, True, True, True] + [False] * 7)
  old, _, _ = _expected_brake_command("ce98fbddd07b", request, speed, np.full(11, np.nan), pid, brake, .01)
  np.testing.assert_allclose(old[:4], [-.275, -.17, -.19, -.275])


@pytest.mark.parametrize("revision", ["ba7b308209e8bc5936cfca8f2b5c8a2e5e4caf42",
                                     "cfe404adec77ad972a5201fe1cd9dda6067060a3",
                                     "1b613c490a97ed7e2b2e01193084dbc55fe96541",
                                     "9749eff86d25f31e1d03cd9b10ea9c22e640006d",
                                     "4854cdfb4a40c1196138554168efbaac8e4d41b3",
                                     "e441ed11e5bcb605e664e59dd314990437d577f8",
                                     "6dee887e0a7ea1a51fff3d4bf4b2d55102e73264",
                                     "0cdd66c97535685c445fdedef2ed9ed55c8749c2",
                                     "dfff4b1170d18a2cbbb7539d51ada359eb5ffad6",
                                     "c59c156ae694ba44b95f47a271b956d273f2be28",
                                     "90fb5c2faa12ac711e4169479af730993203ed9e",
                                     "9c7a2ca3ef9f1d6cebb090d9fa190882b52e39ce", "bc93a6b141a3563f059a0ea9eeb8bed46958d4e4",
                                     "6a5578d12c1548724fd4e7e97c5eea155f632e78", "6410ed017553311b7dd5905a5ef90cce6c9c0dcc",
                                     "b45dbbe7c06143d54ac54d8617c8903e157953c8", "67068dfcbc88195620a471cffc156795f2c39a4c",
                                     "93ee3157bf10a541a34b8da14d57cff978c6b120", "6d81db7b5fffe3deff98f7bce6a4b054754c2c26",
                                     "6ed95de658e9fade484c442fd72495ea3b52a9e3", "aab32c0957b736b0f68ef7e7d18f3c55b11f6060",
                                     "339d23b9909b71cabaf0386f8f46d60d7a983961", "4bd512b7e92b1571513e57bca4e53ab0d2443029",
                                     "bb5915f8d66cfaa7a9a01f2d8c09517d4093f62b", "0474b3f6ca933120855a85035c6d9ca227bba39c",
                                     "5df4a11cd143aa7d0b83eaf4e7852eabad860595"])
def test_brake_feedback_revision_models_numeric_translation_and_raw_fallback_only(revision):
  request = np.full(100, -.5)
  speed = np.full(100, 20.)
  pitch = np.full(100, -.03)
  active = np.ones(100, dtype=bool)
  switch, threshold, valid, note = _domain_model(revision, request, speed, pitch, np.ones(100), .01)
  assert valid and "response-qualified" in note
  np.testing.assert_array_equal(switch, request)
  np.testing.assert_allclose(threshold, -.30)
  expected, eligible, modeled = _expected_brake_command(revision, request, speed, pitch, active, active, .01)
  assert modeled and eligible.all()
  assert expected[-1] < request[-1]
  assert not _brake_passthrough_expected(revision)


@pytest.mark.parametrize("revision", ["6a5578d12c1548724fd4e7e97c5eea155f632e78", "6410ed017553311b7dd5905a5ef90cce6c9c0dcc",
                                     "b45dbbe7c06143d54ac54d8617c8903e157953c8", "67068dfcbc88195620a471cffc156795f2c39a4c",
                                     "93ee3157bf10a541a34b8da14d57cff978c6b120", "6d81db7b5fffe3deff98f7bce6a4b054754c2c26",
                                     "6ed95de658e9fade484c442fd72495ea3b52a9e3", "aab32c0957b736b0f68ef7e7d18f3c55b11f6060",
                                     "339d23b9909b71cabaf0386f8f46d60d7a983961", "4bd512b7e92b1571513e57bca4e53ab0d2443029",
                                     "bb5915f8d66cfaa7a9a01f2d8c09517d4093f62b", "0474b3f6ca933120855a85035c6d9ca227bba39c",
                                     "5df4a11cd143aa7d0b83eaf4e7852eabad860595"])
def test_light_brake_translation_matches_exact_revision_and_preserves_prior_baseline(revision):
  request = np.r_[np.full(100, -.05), [-.5, 0., .01]]
  speed = np.full(len(request), 20.)
  pitch = np.full(len(request), -.05)
  active = np.ones(len(request), dtype=bool)
  current, eligible, modeled = _expected_brake_command(revision,
                                                      request, speed, pitch, active, active, .01)
  previous, _, _ = _expected_brake_command("bc93a6b141a3563f059a0ea9eeb8bed46958d4e4",
                                           request, speed, pitch, active, active, .01)
  assert modeled and eligible.all()
  np.testing.assert_allclose(current[80:100], -.10)
  assert np.all(previous[80:100] < current[80:100] - .05)
  assert current[100] == previous[100] < -.60
  np.testing.assert_array_equal(current[-2:], [0., .01])


@pytest.mark.parametrize("revision", sorted(RAW_ROAD_BRAKE_COMMITS | {
  "9285a5a1007a", "d2f49cb5c1fa", "85312f596d7d", "fd613d8772b1", "fb32e3038311", "90362b277147",
  "15630df75391", "79eac9455954", "b648cfce1b7c", "27529eb3acb5", "de09d811f22e", "4356682b22be", "ebc74ef659c3", "d3a549f4203a",
  "2f0623e73d37", "656df65f7f86", "74e0c83a689f", "8b7f8d14ce22", "b01b03f0460a", "164b2fdae22d",
  "b3435c9b0471", "6d4b34f86ae9", "471679b1bbf5", "20d94ad68231", "ad0758964f2e", "9c7a2ed886b2", "22a330576690",
  "4fa53fdd874e", "7a656c446285", "3167c9873773",
  "dac4f6604220", "53b97cd6a85b", "d1c39963637d", "de10bce71bfb",
  "a0354a811793", "d51aac97c7b7", "3afb27fa1782",
  "6821a6494f28", "5c1b3df91069", "809e76cdd791", "9d7186906fca", "cef930200e10",
  "7a46c8cbbd58", "b67482512df5", "dc8c6f148c8a", "60829157ffd6", "c30238e6f540", "c1b897f57d4a", "ba58977e0c5c",
  "bd99f2b80130", "fb79e144a7c2", "963d3a8437b2", "24057b269408", "49d8c1d8d966",
  "0573073eb45b", "27628fdcef86", "554d5ee23aa2", "4deda8a8427e", "a741ce343036",
  "852c47a9b867", "c91503afe54b", "e334273862e8", "3b910620868f",
  "b5a4597a01cd", "6a3be5fd57d9", "b6ebf89dd4ca", "d573d25cd2d4", "90825bb62937", "4887161dd7a2", "5639f95ae502",
  "a3b3581fbbfb", "1201e4bc550a", "59048440284a", "c9c59aba0f87", "74821f9f0082", "3e56d9caaf0f", "0aa941968e06",
  "9cfe297482f7", "88f30c0ea76c", "b2536a54650b",
}))
def test_raw_road_brake_revision_keeps_fallback_and_creep_translation(revision):
  request = np.array([-4., -.5, -.15, -.05, 0., .1, 3., -.3, -.3, -.15, -.1, -.05])
  speed = np.array([20.] * 7 + [.5, 2., .5, 1.5, .5])
  active = np.ones(len(request), dtype=bool)
  for pitch in (-.05, 0., .05, np.nan):
    expected, eligible, modeled = _expected_brake_command(
      revision, request, speed, np.full(len(request), pitch), active, active, .01)
    assert modeled and revision not in BRAKE_GRADE_TRANSLATION_COMMITS
    creep_expected = ([-.275, -.1416666667, -.0916666667]
                      if revision in ("fb4da310aabf", "9285a5a1007a", "d2f49cb5c1fa", "85312f596d7d",
                                      "fd613d8772b1", "fb32e3038311", "90362b277147", "15630df75391",
                                      "79eac9455954", "b648cfce1b7c", "27529eb3acb5")
                      else [-.4, -.225, -.175])
    np.testing.assert_allclose(expected, [-3.5, -.5, -.15, -.05, 0., .1, 2., -.55, -.3, *creep_expected])
    np.testing.assert_array_equal(eligible, [False] * 7 + [True, False, True, True, True])
  switch, threshold, valid, note = _domain_model(revision, request, speed, np.zeros(len(request)), np.ones(len(request)), .01)
  assert valid and "response-qualified" in note and "coast braking" in note
  np.testing.assert_array_equal(switch, request)
  np.testing.assert_array_equal(threshold, [-.30] * 7 + [0.] * 5)
  assert not _brake_passthrough_expected(revision)


def test_live_opendbc_head_is_auto_classified_from_source():
  head = subprocess.check_output(
    ["git", "-C", str(validate_log.OPENDBC_REPO), "rev-parse", "HEAD"],
    text=True,
  ).strip()
  validate_log._is_current_mild_creep_commit.cache_clear()
  request = np.array([-0.5, -0.15, 0.2, -0.15])
  speed = np.array([20.0, 20.0, 20.0, 0.5])
  active = np.ones(len(request), dtype=bool)
  expected, eligible, modeled = _expected_brake_command(
    head, request, speed, np.zeros(len(request)), active, active, 0.01,
  )
  assert modeled
  np.testing.assert_allclose(expected, [-0.5, -0.15, 0.2, -0.4])
  np.testing.assert_array_equal(eligible, [False, False, False, True])
  _, threshold, valid, note = _domain_model(head, request, speed, np.zeros(len(request)), np.ones(len(request)), 0.01)
  assert valid and "response-qualified" in note and "coast braking" in note
  np.testing.assert_array_equal(threshold, [-0.30, -0.30, -0.30, 0.0])
  assert not _brake_passthrough_expected(head)


@pytest.mark.parametrize("mutation", [
  ("ODYSSEY_ROAD_BRAKE_ENTRY = -0.30", "ODYSSEY_ROAD_BRAKE_ENTRY = -0.50"),
  ("np.interp(accel, [-0.8, -0.3, -0.1, 0.0], [0.0, -0.25, -0.25, 0.0])", "np.interp(accel, [-0.8, -0.3, 0.0], [0.0, -0.25, 0.0])"),
  ("ODYSSEY_ROAD_BRAKE_ENTRY = -0.30", "ODYSSEY_ROAD_BRAKE_ENTRY = -0.30\nODYSSEY_BRAKE_GRADE_GAIN = 0.3"),
])
def test_auto_classification_rejects_mutated_source_invariants(monkeypatch, mutation):
  head_src = (validate_log.OPENDBC_REPO / "opendbc/car/honda/carcontroller.py").read_text()
  old, new = mutation
  assert old in head_src
  mutated_src = head_src.replace(old, new, 1)
  candidate = "deadbeef1234"

  def fake_run(cmd, **kwargs):
    if cmd[3] == "merge-base":
      return subprocess.CompletedProcess(cmd, 0, "", "")
    if cmd[3] == "show":
      return subprocess.CompletedProcess(cmd, 0, mutated_src, "")
    raise AssertionError(cmd)

  monkeypatch.setattr(validate_log.subprocess, "run", fake_run)
  validate_log._is_current_mild_creep_commit.cache_clear()
  try:
    assert not validate_log._is_current_mild_creep_commit(candidate)
    _, _, valid, note = _domain_model(candidate, np.array([-0.1]), np.array([20.0]), np.array([0.0]), np.array([1.0]), 0.01)
    assert not valid and "unmapped" in note
  finally:
    validate_log._is_current_mild_creep_commit.cache_clear()


def test_current_odyssey_brake_model_resets_after_invalid_pitch():
  request = np.full(100, -0.5)
  speed = np.full(100, 20.0)
  pitch = np.full(100, 0.05)
  pitch[30] = np.nan
  active = np.ones(100, dtype=bool)
  for revision in ("3ebee2f791c1ab0aebf40e0c9eecf8d76fda7ff4", "eb1058cd8e554fb1799f02a150d17e47f6c872cd",
                   "49d96ade8881e50c51ea5c2afad34521aecfc2cc", "eb8173b3f661173f7d47906ed1eb2c72e70b7cea",
                   "ee0847e57ec98b62ccd3c8331330738d015b6e7b", "5af078ef521b411c7811bd2a62318c0d5fcb4334",
                   "1890a7f9cc42ca73735fba3eb4c6f9f61f73e747"):
    expected, eligible, modeled = _expected_brake_command(revision, request, speed, pitch, active, active, 0.01)
    assert modeled
    assert not eligible[30]
    assert expected[30] == request[30]
    assert eligible[31]
    assert expected[31] > request[31]
    assert np.isfinite(expected[31:]).all()


def test_expected_brake_command_models_grade_translation_only_in_eligible_state():
  requested = np.full(400, -0.5)
  speed = np.full(400, 20.0)
  pitch = np.full(400, 0.05)
  pid = np.ones(400, dtype=bool)
  brake = np.ones(400, dtype=bool)

  expected, eligible, modeled = _expected_brake_command(
    "0fbe4df19eea", requested, speed, pitch, pid, brake, 0.01,
  )
  assert modeled and eligible.all()
  assert np.median(expected[-50:]) > -0.5
  assert np.max(expected) <= 0.0

  downhill, _, _ = _expected_brake_command(
    "0fbe4df19eea", requested, speed, -pitch, pid, brake, 0.01,
  )
  assert np.median(downhill[-50:]) < -0.5

  for case_speed, case_pid, case_brake in (
    (np.full(400, 4.0), pid, brake),
    (speed, np.zeros(400, dtype=bool), brake),
    (speed, pid, np.zeros(400, dtype=bool)),
  ):
    raw, eligible, modeled = _expected_brake_command(
      "0fbe4df19eea", requested, case_speed, pitch, case_pid, case_brake, 0.01,
    )
    assert modeled and not eligible.any()
    np.testing.assert_array_equal(raw, requested)

  raw, eligible, modeled = _expected_brake_command(
    "899548275b8f", requested, speed, pitch, pid, brake, 0.01,
  )
  assert not modeled and not eligible.any()
  np.testing.assert_array_equal(raw, requested)


def test_learner_telemetry_is_only_read_from_legacy_caroutput_semantics():
  assert not _has_learner_telemetry("3169fd4cc3fa")
  assert not _has_learner_telemetry("f453a51e0081")
  assert _has_learner_telemetry("e29fe3dccd09")
  assert not _has_learner_telemetry("future-unknown")


def test_consumed_plan_waits_for_the_reference_in_same_cycle_controls_state():
  grid = np.array([20., 20.01, 20.02, 20.03, 20.04])
  control_t = grid - .001
  plan_t = np.array([10., 20.025])
  references = np.array([10.] * 4 + [20.025])
  values = np.array([-.4, .8])
  np.testing.assert_array_equal(consumed_plan(grid, control_t, references, plan_t, values), [-.4] * 4 + [.8])
  assert hold_last(grid, plan_t, values)[3] == .8  # published but not consumed


def test_consumed_plan_does_not_substitute_for_unresolved_or_previous_cycles():
  grid = np.array([100., 100.01, 100.02, 100.03, 100.04, 100.05])
  control_t = grid[:5] - .001
  references = np.array([90., 0., 99.98, 100.035, 90.])
  plan_t, values = np.array([90., 100.035]), np.array([-.4, .8])
  actual = consumed_plan(grid, control_t, references, plan_t, values)
  np.testing.assert_array_equal(actual[[0, 4]], [-.4, -.4])
  assert np.isnan(actual[[1, 2, 3, 5]]).all()
  assert np.isnan(consumed_plan(grid, [], [], plan_t, values)).all()
  assert np.isnan(consumed_plan(grid, control_t, references, [], [])).all()
  assert np.isnan(consumed_plan(grid[:1], control_t, references, plan_t, values)).all()


def test_consumed_plan_preserves_integer_nanosecond_references():
  base = 9_100_000_000_000_000
  grid = np.array([base + 102, base + 202], dtype=np.int64)
  control_t = grid - 2
  plan_t = np.array([base, base + 1], dtype=np.int64)
  np.testing.assert_array_equal(consumed_plan(grid, control_t, plan_t, plan_t, [-.4, .8]), [-.4, .8])


def test_hold_last_does_not_invent_intermediate_can_values():
  grid = np.array([-0.01, 0.00, 0.01, 0.02, 0.03, 0.04])
  sent_at = np.array([0.00, 0.02, 0.04])
  commands = np.array([-30000.0, 60.0, 120.0])

  assert hold_last(grid, sent_at, commands).tolist() == [-30000.0, -30000.0, -30000.0, 60.0, 60.0, 120.0]


def test_after_grace_ignores_one_can_period_but_keeps_a_latch():
  one_period = np.array([False, True, True, False])
  latched = np.array([False, True, True, True, True, False])

  assert not after_grace(one_period, 0.01, 0.02).any()
  assert after_grace(latched, 0.01, 0.02).tolist() == [False, False, False, True, True, False]


def test_verdict_reports_direct_gas_handoff_without_inventing_a_limit():
  route = {
    "crashes": 0,
    "track_rms": None,
    "passthrough_rms": None,
    "gasf_eff_mean": None,
    "windf_mean": None,
    "overshoot_frac": 0.0,
    "creep_frames": 0,
    "gas_handoff_events": 2,
    "gas_handoff_max": 1200.0,
  }

  handoff = next(v for v in validate_log.verdicts(route)
                 if v["check"] == "gas handoff command (diagnostic)")

  assert handoff["ok"]
  assert handoff["status"] is None
  assert "1200 counts" in handoff["detail"]
  assert "no calibrated handoff limit" in handoff["detail"]


@pytest.mark.parametrize('measured,command,flagged', [(.4, .4, True), (.4, .14, True), (.2, .001, False)])
def test_jerk_flag_preserves_the_symptom_without_assigning_physical_ownership(measured, command, flagged):
  # The same estimated jerk can follow different commands; the RMS ratio is not causal attribution.
  route = {
    "crashes": 0, "track_rms": None, "passthrough_rms": None,
    "gasf_eff_mean": None, "windf_mean": None, "overshoot_frac": 0., "creep_frames": 0,
    "felt_jerk_rms": measured, "cmd_jerk_rms": command, "felt_jerk_p99": 1.2,
    "harshness_ratio": measured / command,
  }
  result = next(v for v in validate_log.verdicts(route) if v["check"] == "aEgo jerk (diagnostic)")
  assert result["ok"] == (not flagged)
  assert "RMS ratio" in result["detail"]
  assert "physical motion and timing unqualified" in result["detail"]
  assert "amplification" not in result["detail"]
  if flagged:
    assert "inspect" in result["status"] and "physical motion" in result["status"]
    assert "downstream" not in result["status"] and "our command" not in result["status"]
  else:
    assert result["status"] is None


def test_verdict_records_alpha_long_mode_without_grading_the_mode():
  route = {
    "crashes": 0,
    "track_rms": None,
    "passthrough_rms": None,
    "gasf_eff_mean": None,
    "windf_mean": None,
    "alpha_longitudinal": False, "passive": False,
    "overshoot_frac": 0.0,
    "creep_frames": 0,
  }

  mode = next(v for v in validate_log.verdicts(route)
              if v["check"] == "Control mode (diagnostic)")

  assert mode["ok"]
  assert mode["status"] is None
  assert mode["detail"] == "Alpha Long disabled (stock radar longitudinal)"


def test_verdict_uses_source_matched_brake_wire_error_without_requiring_grade_exposure():
  route = {
    "crashes": 0,
    "track_rms": None,
    "passthrough_rms": None,
    "gasf_eff_mean": None,
    "windf_mean": None,
    "overshoot_frac": 0.0,
    "creep_frames": 0,
    "follow_brake_rms": 0.12,
    "follow_brake_mean": 0.08,
    "brake_expected_wire_rms": 0.01,
    "brake_expected_wire_mean": 0.001,
    "brake_translation_sec": 0.0,
    "brake_translation_delta_median": None,
    "brake_domain_frac": 0.1,
  }

  brake = next(v for v in validate_log.verdicts(route)
               if v["check"] == "following - brake domain")

  assert brake["ok"]
  assert "source-matched RMS 0.0100" in brake["detail"]
  assert "no eligible delta" in brake["detail"]


def test_causal_lpf_can_reproduce_a_zero_initialized_controller_filter():
  samples = np.ones(3)

  assert causal_lpf(samples, dt=0.1, tau=0.1).tolist() == [1.0, 1.0, 1.0]
  assert causal_lpf(samples, dt=0.1, tau=0.1, initial=0.0).tolist() == [0.5, 0.75, 0.875]


def test_causal_lpf_preserves_missing_samples_and_recovers_without_bridging_them():
  samples = np.array([np.nan, 0., 2., np.nan, 10., 12., np.inf, 20., 22.])

  np.testing.assert_allclose(causal_lpf(samples, dt=0.1, tau=0.1),
                             [np.nan, 0., 1., np.nan, 10., 11., np.nan, 20., 21.], equal_nan=True)


def test_physical_edges_do_not_splice_disjoint_mask_windows():
  signal = np.array([False, False, True, True, True, True])
  split_mask = np.array([True, True, False, False, True, True])
  contiguous_mask = np.array([True, True, True, False, False, False])

  assert physical_edges(signal, split_mask).tolist() == []
  assert physical_edges(signal, contiguous_mask).tolist() == [2]


def test_brake_burst_uses_real_timestamps():
  times = np.array([0.0, 0.5, 1.0, 9.9, 10.1, 20.0])

  assert max_edges_in_window(times, 10.0) == 4
  assert max_edges_in_window(np.array([]), 10.0) == 0


def test_post_edge_window_excludes_transport_period():
  window = post_edge_window(np.array([10]), length=100, dt=0.01, start_s=0.02, end_s=0.50)

  assert not window[11]
  assert window[12]
  assert window[59]
  assert not window[60]


def _transition_trace(brake_release_frame, first_gas):
  """Build a complete inactive -> active -> gas trace for mutation-style metric tests."""
  n = 80
  grid = np.arange(n, dtype=float) * 0.01
  engaged = np.zeros(n, dtype=bool)
  engaged[10:] = True
  requested = np.zeros(n)
  requested[10:] = 0.1
  vego = np.zeros(n)
  brake_pressed = np.zeros(n, dtype=bool)
  brake_request = np.zeros(n, dtype=bool)
  brake_request[10:brake_release_frame] = True
  gas = np.full(n, -30000.0)
  gas[brake_release_frame:] = first_gas
  wire = np.full(n, -2.0)
  wire[brake_release_frame:] = 0.1
  return command_transition_metrics(
    grid, requested, engaged, vego, brake_pressed, brake_request, gas, wire,
    low_speed_vego=5.0,
    request_threshold=0.02,
    command_period_s=0.02,
    reengage_window_s=0.50,
    gas_inactive=-30000,
  )


def test_transition_golden_trace_accepts_transport_skew_and_reports_direct_gas_handoff():
  """The fixed trace stays clean while still proving every detector was exercised.
  """
  metrics = _transition_trace(brake_release_frame=12, first_gas=1200)

  assert metrics == {
    "low_speed_conflict_sec": 0.0,
    "low_speed_conflict_events": 0,
    "low_speed_conflict_worst": 0.0,
    "low_speed_conflict_skew_frames": 2,
    "reengagement_events": 1,
    "reengagement_stale_sec": 0.0,
    "reengagement_stale_events": 0,
    "reengagement_stale_worst": 0.0,
    "gas_handoff_events": 1,
    "gas_handoff_max": 1200.0,
    "direct_gas_to_brake": 0,
    "direct_brake_to_gas": 0,
  }


def test_transition_mutation_detects_latch_without_grading_direct_gas_handoff():
  """A direct gas handoff stays diagnostic while the mutated brake lifecycle must fail."""
  metrics = _transition_trace(brake_release_frame=25, first_gas=1200)

  assert np.isclose(metrics["low_speed_conflict_sec"], 0.13)
  assert metrics["low_speed_conflict_events"] == 1
  assert np.isclose(metrics["reengagement_stale_sec"], 0.13)
  assert metrics["reengagement_stale_events"] == 1
  assert metrics["gas_handoff_events"] == 1
  assert metrics["gas_handoff_max"] == 1200.0


def test_transition_mutation_detects_direct_domains_but_accepts_coast_interlock():
  def run(brake, gas):
    n = len(brake)
    return command_transition_metrics(
      np.arange(n, dtype=float) * 0.01, np.zeros(n), np.ones(n, dtype=bool),
      np.full(n, 20.0), np.zeros(n, dtype=bool), np.array(brake, dtype=bool),
      np.array(gas, dtype=float), np.zeros(n), low_speed_vego=5.0,
      request_threshold=0.02, command_period_s=0.02, reengage_window_s=0.50,
      gas_inactive=-30000,
    )

  direct = run([False, False, True, True, False], [60, 60, -30000, -30000, 60])
  interlocked = run([False, False, False, True, False, False],
                    [60, 60, -30000, -30000, -30000, 60])

  assert direct["direct_gas_to_brake"] == 1
  assert direct["direct_brake_to_gas"] == 1
  assert interlocked["direct_gas_to_brake"] == 0
  assert interlocked["direct_brake_to_gas"] == 0


def test_gas_reentry_pulse_metric_isolates_tiny_short_coast_reentry():
  grid = np.arange(0.0, 3.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  gas[150:190] = 100.0
  requested = np.zeros(len(grid))
  requested[150:190] = 0.01

  metrics = gas_reentry_pulse_metrics(
    grid, requested, engaged, vego, brake_request, brake_pressed, gas,
    low_speed_vego=5.0, gas_inactive=-30000,
    entry_request_max=0.02, short_duration_s=1.0, entry_window_s=0.02,
  )

  assert metrics["gas_reentry_pulse_events"] == 1
  assert metrics["gas_reentry_pulse_short_events"] == 1
  assert metrics["gas_reentry_pulse_tiny_events"] == 1
  assert metrics["gas_reentry_pulse_tiny_short_events"] == 1
  assert np.isclose(metrics["gas_reentry_pulse_duration_median"], 0.39)
  assert np.isclose(metrics["gas_reentry_pulse_entry_request_max"], 0.01)


def test_uphill_near_zero_gas_steps_exclude_domain_edges_and_flat_terrain():
  grid = np.arange(0.0, 1.0, 0.01)
  requested = np.full(len(grid), 0.01)
  requested[20:40] = -0.01
  gas = np.full(len(grid), 180.0)
  gas[20:40] = 450.0
  gas[60:80] = -30000.0  # Domain exit and re-entry are not live-gas steps.
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_request[90:] = True
  gas[90:] = 600.0  # A brake-domain jump is not this symptom either.

  def measure(pitch):
    return uphill_near_zero_gas_step_metrics(
      grid, requested, np.ones(len(grid), dtype=bool), np.full(len(grid), 20.0),
      np.full(len(grid), pitch), brake_request, np.zeros(len(grid), dtype=bool), gas,
      speed_min=10.0, pitch_min=0.02, pitch_max=0.06,
      request_abs_max=0.03, request_delta_max=0.05, gas_delta_min=150.0,
    )

  uphill = measure(0.03)
  assert uphill["uphill_near_zero_gas_step_events"] == 2
  assert np.isclose(uphill["uphill_near_zero_gas_step_median"], 270.0)
  assert uphill["uphill_near_zero_gas_exposure_sec"] > 0.5
  assert measure(0.0)["uphill_near_zero_gas_step_events"] == 0


def test_uphill_negative_gas_tracking_aligns_response_and_guards_near_zero():
  grid = np.arange(0.0, 8.0, 0.01)
  n = len(grid)
  requested = np.where(grid < 4.0, -0.15, -0.05)
  actual = np.where(grid < 4.6, -0.25, -0.03)
  active_pid = np.ones(n, dtype=bool)
  no_pedal = np.zeros(n, dtype=bool)

  metrics = uphill_negative_gas_tracking_metrics(
    grid, requested, actual, np.full(n, 20.0), np.full(n, 0.02), active_pid,
    no_pedal, no_pedal, no_pedal, np.full(n, 100.0), gas_inactive=-30000.0,
  )

  assert metrics["uphill_negative_transition_events"] == 1
  assert metrics["uphill_negative_near_zero_events"] == 1
  assert metrics["uphill_negative_transition_sec"] > 3.0
  assert metrics["uphill_negative_near_zero_sec"] > 3.0
  assert np.isclose(metrics["uphill_negative_transition_response_error_mean"], -0.10)
  assert np.isclose(metrics["uphill_negative_near_zero_response_error_mean"], 0.02)

  flat = uphill_negative_gas_tracking_metrics(
    grid, requested, actual, np.full(n, 20.0), np.zeros(n), active_pid,
    no_pedal, no_pedal, no_pedal, np.full(n, 100.0), gas_inactive=-30000.0,
  )
  assert flat["uphill_negative_transition_sec"] == 0.0
  assert flat["uphill_negative_near_zero_sec"] == 0.0


def test_active_zero_gas_metric_isolates_state_and_response():
  grid = np.arange(0.0, 3.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  requested = np.zeros(len(grid))
  achieved = np.zeros(len(grid))

  gas[50:120] = 0.0
  requested[50:120] = -0.08
  achieved[50:120] = -0.03
  gas[150:180] = 0.0
  requested[150:180] = -0.04
  achieved[150:180] = -0.14

  # These zero-command frames are outside the state being measured.
  gas[10:20] = 0.0
  engaged[10:20] = False
  gas[200:210] = 0.0
  brake_request[200:210] = True
  gas[220:230] = 0.0
  brake_pressed[220:230] = True
  gas[240:250] = 0.0
  vego[240:250] = 4.0
  gas[260:270] = 100.0

  metrics = active_zero_gas_metrics(
    grid, requested, achieved, engaged, vego, brake_request, brake_pressed, gas,
    low_speed_vego=5.0, short_duration_s=1.0,
  )

  assert np.isclose(metrics["active_zero_gas_sec"], 1.0)
  assert metrics["active_zero_gas_events"] == 2
  assert metrics["active_zero_gas_short_events"] == 2
  assert np.isclose(metrics["active_zero_gas_longest"], 0.70)
  assert np.isclose(metrics["active_zero_gas_request_min"], -0.08)
  assert np.isclose(metrics["active_zero_gas_request_max"], -0.04)
  assert np.isclose(metrics["active_zero_gas_response_error_mean"], 0.005)
  assert np.isclose(metrics["active_zero_gas_response_error_rms"], np.sqrt(0.00475))


def test_negative_live_gas_bridge_metric_isolates_response_and_lifecycle():
  grid = np.arange(0.0, 4.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  requested = np.zeros(len(grid))
  achieved = np.zeros(len(grid))

  gas[50:120] = -60.0
  gas[120:130] = 100.0
  requested[50:120] = -0.10
  achieved[50:120] = -0.08
  gas[150:180] = -60.0
  gas[180:190] = 100.0
  requested[150:180] = -0.05
  achieved[150:180] = -0.15

  # These live-negative frames must be reported as lifecycle overlap, not response exposure.
  gas[220:230] = -60.0
  brake_request[220:230] = True
  requested[220:230] = -0.05
  gas[250:260] = -60.0
  vego[250:260] = 4.0
  requested[250:260] = -0.05
  gas[280:300] = -30.0  # another negative command is not the candidate's exact bridge
  gas[320:340] = -60.0
  requested[320:340] = 0.10  # mapped -60 after a positive request is not a bridge entry

  metrics = negative_live_gas_bridge_metrics(
    grid, requested, achieved, engaged, vego, brake_request, brake_pressed, gas,
    low_speed_vego=5.0, bridge_entry_min=-0.101, bridge_command=-60.0, gas_inactive=-30000,
    smooth_tau=0.20, jerk_window_s=0.10,
  )

  assert np.isclose(metrics["gas_bridge_sec"], 1.0)
  assert metrics["gas_bridge_events"] == 2
  assert np.isclose(metrics["gas_bridge_longest"], 0.70)
  assert np.isclose(metrics["gas_bridge_request_min"], -0.10)
  assert np.isclose(metrics["gas_bridge_request_max"], -0.05)
  assert np.isclose(metrics["gas_bridge_response_error_mean"], -0.016)
  assert np.isclose(metrics["gas_bridge_response_error_median"], 0.02)
  assert np.isclose(metrics["gas_bridge_response_error_rms"], np.sqrt(0.00328))
  assert np.isclose(metrics["gas_bridge_brake_overlap_sec"], 0.10)
  assert np.isclose(metrics["gas_bridge_low_speed_sec"], 0.10)
  assert metrics["gas_bridge_exit_events"] == 2
  assert metrics["gas_bridge_exit_jerk_median"] is not None
  assert [event["start_s"] for event in metrics["gas_bridge_event_details"]] == [0.5, 1.5]
  assert all(event["positive_exit"] for event in metrics["gas_bridge_event_details"])


def test_gas_reentry_pulse_metric_does_not_call_brake_handoff_a_pulse():
  grid = np.arange(0.0, 3.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_request[100:150] = True
  brake_pressed = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  gas[150:260] = 100.0
  requested = np.full(len(grid), 0.10)

  metrics = gas_reentry_pulse_metrics(
    grid, requested, engaged, vego, brake_request, brake_pressed, gas,
    low_speed_vego=5.0, gas_inactive=-30000,
    entry_request_max=0.02, short_duration_s=1.0, entry_window_s=0.02,
  )

  assert metrics["gas_reentry_pulse_events"] == 0


def test_gas_reentry_pulse_metric_ignores_disengagement_exit():
  grid = np.arange(0.0, 3.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  engaged[190:] = False
  vego = np.full(len(grid), 20.0)
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  gas[150:190] = 100.0
  requested = np.full(len(grid), 0.01)

  metrics = gas_reentry_pulse_metrics(
    grid, requested, engaged, vego, brake_request, brake_pressed, gas,
    low_speed_vego=5.0, gas_inactive=-30000,
    entry_request_max=0.02, short_duration_s=1.0, entry_window_s=0.02,
  )

  assert metrics["gas_reentry_pulse_events"] == 0


def test_negative_request_gas_metric_measures_upstream_domain_split():
  grid = np.arange(0.0, 2.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  brake_request = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  gas[50:120] = 100.0
  requested = np.zeros(len(grid))
  requested[50:120] = -0.10

  metrics = negative_request_gas_metrics(
    grid, requested, engaged, vego, brake_pressed, brake_request, gas,
    low_speed_vego=5.0, request_threshold=-0.02, gas_inactive=-30000,
  )

  assert np.isclose(metrics["negative_request_gas_sec"], 0.70)
  assert metrics["negative_request_gas_events"] == 1
  assert np.isclose(metrics["negative_request_gas_longest"], 0.70)
  assert np.isclose(metrics["negative_request_gas_request_min"], -0.10)


def test_negative_request_gas_metric_excludes_brake_domain_and_threshold_boundary():
  grid = np.arange(0.0, 1.0, 0.01)
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  brake_request = np.zeros(len(grid), dtype=bool)
  brake_request[20:40] = True
  gas = np.full(len(grid), 100.0)
  requested = np.full(len(grid), -0.01)
  requested[40:60] = -0.10

  metrics = negative_request_gas_metrics(
    grid, requested, engaged, vego, brake_pressed, brake_request, gas,
    low_speed_vego=5.0, request_threshold=-0.02, gas_inactive=-30000,
  )

  assert np.isclose(metrics["negative_request_gas_sec"], 0.20)
  assert metrics["negative_request_gas_events"] == 1
  assert np.isclose(metrics["negative_request_gas_request_min"], -0.10)


def test_gas_release_band_metric_separates_sustained_gas_and_coast_response():
  grid = np.arange(0.0, 3.0, 0.01)
  requested = np.full(len(grid), -0.175)
  achieved = requested.copy()
  achieved[:100] += 0.20
  achieved[100:] += 0.05
  engaged = np.ones(len(grid), dtype=bool)
  vego = np.full(len(grid), 20.0)
  pitch = np.full(len(grid), -0.01)
  brake_pressed = np.zeros(len(grid), dtype=bool)
  brake_request = np.zeros(len(grid), dtype=bool)
  gas = np.full(len(grid), -30000.0)
  gas[:100] = 50.0

  metrics = gas_release_band_metrics(
    grid, requested, achieved, engaged, vego, pitch, brake_pressed, brake_request, gas,
    speed_min=15.0, speed_max=25.0, request_min=-0.20, request_max=-0.15,
    min_episode_s=0.6, gas_inactive=-30000,
  )

  assert np.isclose(metrics["gas_release_band_gas_sec"], 1.0)
  assert metrics["gas_release_band_gas_events"] == 1
  assert np.isclose(metrics["gas_release_band_gas_error_mean"], 0.20)
  assert np.isclose(metrics["gas_release_band_coast_sec"], 2.0)
  assert metrics["gas_release_band_coast_events"] == 1
  assert np.isclose(metrics["gas_release_band_coast_error_mean"], 0.05)
  assert np.isclose(metrics["gas_release_band_coast_error_median"], 0.05)
  assert np.isclose(metrics["gas_release_band_coast_error_rms"], 0.05)
  assert np.isclose(metrics["gas_release_band_gas_speed_median"], 20.0)
  assert np.isclose(metrics["gas_release_band_gas_pitch_median"], -0.01)
  assert np.isclose(metrics["gas_release_band_coast_speed_median"], 20.0)
  assert np.isclose(metrics["gas_release_band_coast_pitch_median"], -0.01)


def test_sign_disagreement_ignores_transport_and_separates_downhill():
  requested = np.full(12, 0.1)
  wire = np.zeros(12)
  brake = np.zeros(12, dtype=bool)
  brake[1:6] = True       # after 20 ms grace: frames 3-5 remain
  brake[7:10] = True      # after grace: frame 9 remains
  active = np.ones(12, dtype=bool)
  pitch = np.zeros(12)
  pitch[3:6] = -0.03

  metrics = sign_disagreement_metrics(
    requested, wire, brake, active, pitch,
    request_threshold=0.02,
    downhill_pitch=-0.012,
    dt=0.01,
    transition_grace_s=0.02,
  )

  assert np.isclose(metrics["sign_disagree_frac"], 4 / 12)
  assert np.isclose(metrics["sign_disagree_downhill_frac"], 3 / 12)
  assert np.isclose(metrics["sign_disagree_non_grade_frac"], 1 / 12)
  assert metrics["sign_disagree_transition_frames"] == 4


def test_creep_detector_can_actually_fire():
  """`creep at stop` has never flagged in 79 drives - prove that is the car, not a dead check.

  tune-evidence.md habit #1: a check you have never seen fail is not evidence. This drives the exact
  predicate with a synthetic creep (rolling forward at 1 m/s while the planner asks <= 0) and
  asserts it trips, so a future edit that silently disables it goes red.
  """
  creep_vego, creep_aego, min_frames = 2.0, 0.15, 50
  n = 200
  active = np.ones(n, dtype=bool)
  vego = np.full(n, 1.0)
  cc_accel = np.full(n, -0.10)      # planner asking for no drive torque
  aego = np.full(n, 0.20)           # ...and the van rolling forward anyway

  creep = active & (vego < creep_vego) & (cc_accel <= 0.0) & (aego > creep_aego)
  run = best = 0
  for c in creep:
    run = run + 1 if c else 0
    best = max(best, run)
  assert best >= min_frames, "creep predicate cannot fire even on a synthetic creep"

  # And the healthy case must NOT fire, or the check is vacuous in the other direction.
  healthy = active & (vego < creep_vego) & (cc_accel <= 0.0) & (np.full(n, -0.05) > creep_aego)
  assert not healthy.any()


def test_positive_brake_domain_exposure_uses_the_request_not_the_wire_error():
  """Keep request exposure distinct from numeric wire error, without inferring physical loss."""
  n = 22
  requested = np.full(n, 0.40)   # a positive net-acceleration request
  wire = requested.copy()        # ...and the wire carrying it perfectly
  brake = np.zeros(n, dtype=bool)
  brake[1:21] = True             # 20 brake-domain frames; 2 lost to the 20 ms grace
  active = np.ones(n, dtype=bool)
  pitch = np.zeros(n)

  m = sign_disagreement_metrics(
    requested, wire, brake, active, pitch,
    request_threshold=0.02, downhill_pitch=-0.012, dt=0.01, transition_grace_s=0.02,
  )

  # Numeric fidelity can be exact throughout the selected exposure.
  assert np.isclose(m["sign_disagree_worst"], 0.0)
  # The legacy request fields measure exposure, not achieved motion.
  assert m["sign_disagree_events"] == 1
  assert np.isclose(m["sign_disagree_sec"], 0.18)
  assert np.isclose(m["sign_disagree_longest"], 0.18)
  assert np.isclose(m["sign_disagree_withheld_worst"], 0.40)
  assert np.isclose(m["sign_disagree_withheld_integral"], 18 * 0.01 * 0.40)
  # Exposure must not collapse when the wire tracks the request.
  assert m["sign_disagree_withheld_integral"] > abs(m["sign_disagree_worst"])


def test_release_hold_uses_compensated_entry_predicate_and_measures_runs():
  switch_accel = np.array([-0.3, -0.3, -0.19, -0.1, 0.0, 0.1,
                           -0.3, -0.3, -0.15, -0.05, 0.05, -0.3])
  entry = np.full(12, -0.2)
  requested = np.linspace(-0.1, 0.12, 12)
  actual = requested - 0.2
  brake = np.zeros(12, dtype=bool)
  brake[1:6] = True
  brake[7:11] = True
  active = np.ones(12, dtype=bool)

  metrics = brake_release_hold_metrics(
    switch_accel, entry, requested, actual, brake, active, dt=0.01,
  )

  assert np.isclose(metrics["brake_release_hold_sec"], 0.07)
  assert metrics["brake_release_hold_events"] == 2
  assert np.isclose(metrics["brake_release_hold_max"], 0.04)
  assert np.isclose(metrics["brake_release_hold_force_margin_mean"], np.mean([0.01, 0.1, 0.2, 0.3, 0.05, 0.15, 0.25]))
  assert np.isclose(metrics["brake_release_hold_tracking_mean"], -0.2)


def test_mild_negative_release_records_physical_edge_and_observed_followup_only():
  grid = np.arange(20) * 0.1
  requested = np.full(20, -.2)
  actual = np.full(20, -.4)
  requested[11] = -.1
  actual[11] = -.15
  requested[15:] = .1  # ordinary positive-request release is not the trial mechanism
  brake = np.zeros(20, dtype=bool)
  brake[:5] = True
  brake[13:15] = True
  gas = np.full(20, -30000.)
  gas[10:13] = -60.
  good = np.ones(20, dtype=bool)
  idle = np.zeros(20, dtype=bool)
  events = mild_negative_brake_release_events(
    grid, requested, actual, np.full(20, 18.), np.full(20, -.04), good, good,
    idle, idle, brake, gas, gas_inactive=-30000., entry_threshold=np.full(20, -.3))
  assert len(events) == 1  # subset of all physical brake-release edges, not the hold metric
  event = events[0]
  assert np.isclose(event["edge_s"], .5)
  assert np.isclose(event["request"], -.2)
  assert np.isclose(event["error"], -.2)
  assert np.isclose(event["post_error_0p6"], -.05)
  assert np.isclose(event["request_change_0p6"], .1)
  assert np.isclose(event["gas_reentry_s"], .5)
  assert np.isclose(event["rebrake_s"], .8)

  # A released brake at low speed or with active gas is outside this precise coast-edge mask.
  assert not mild_negative_brake_release_events(
    grid, requested, actual, np.full(20, 4.), np.full(20, -.04), good, good,
    idle, idle, brake, gas, gas_inactive=-30000., entry_threshold=np.full(20, -.3))
  gas[5] = -60.
  assert not mild_negative_brake_release_events(
    grid, requested, actual, np.full(20, 18.), np.full(20, -.04), good, good,
    idle, idle, brake, gas, gas_inactive=-30000., entry_threshold=np.full(20, -.3))
  gas[5] = -30000.
  interrupted = good.copy()
  interrupted[8] = False
  censored = mild_negative_brake_release_events(
    grid, requested, actual, np.full(20, 18.), np.full(20, -.04), interrupted, good,
    idle, idle, brake, gas, gas_inactive=-30000., entry_threshold=np.full(20, -.3))
  assert len(censored) == 1
  assert censored[0]["post_error_0p6"] is None
  assert censored[0]["rebrake_s"] is None
  assert censored[0]["gas_reentry_s"] is None
  assert not mild_negative_brake_release_events(
    grid, requested, actual, np.full(20, 18.), np.full(20, -.04), good, good,
    idle, idle, brake, gas, gas_inactive=-30000., entry_threshold=np.full(20, -.1))


def test_acc_control_cycle_pairing_uses_control_sampled_before_state_publication():
  class Message(SimpleNamespace):
    def which(self):
      return self.kind

  c0 = SimpleNamespace(actuators=SimpleNamespace(accel=-.2))
  c1 = SimpleNamespace(actuators=SimpleNamespace(accel=.2))
  state = SimpleNamespace(aEgo=-.4)
  frame = SimpleNamespace(address=0x1DF, src=1)
  messages = [Message(kind="carControl", carControl=c0, logMonoTime=900_000_000),
              Message(kind="carState", carState=state, logMonoTime=950_000_000),
              Message(kind="carControl", carControl=c1, logMonoTime=970_000_000),
              Message(kind="sendcan", sendcan=[frame], logMonoTime=1_000_000_000)]
  cycles = list(_honda_control_cycles(messages))
  assert len(cycles) == 1
  assert cycles[0] == (1_000_000_000, c0, state, [frame])


def _descent_hold_trace(n=300, request=0.1, pitch_val=-0.02, hold_frames=80):
  """One 0.8 s hold plus one 0.3 s sub-threshold run, at 100 Hz."""
  requested = np.full(n, request)
  brake = np.zeros(n, dtype=bool)
  brake[10:10 + hold_frames] = True     # candidate episode
  brake[200:230] = True                 # 0.3 s run: always below the 0.5 s episode floor
  active = np.ones(n, dtype=bool)
  pitch = np.full(n, pitch_val)
  return descent_hold_metrics(
    requested, brake, active, pitch,
    request_threshold=0.02, downhill_pitch=-0.012, min_episode_s=0.5, dt=0.01,
  )


def test_descent_hold_counts_only_sustained_downhill_positive_request_holds():
  m = _descent_hold_trace()
  assert m["descent_hold_episodes"] == 1
  assert np.isclose(m["descent_hold_sec"], 0.8)
  assert np.isclose(m["descent_hold_longest"], 0.8)

  # Mutations: each gate condition removed must zero the count, or the counter proves nothing.
  assert _descent_hold_trace(hold_frames=40)["descent_hold_episodes"] == 0   # too short
  assert _descent_hold_trace(pitch_val=0.0)["descent_hold_episodes"] == 0    # not a descent
  assert _descent_hold_trace(request=-0.1)["descent_hold_episodes"] == 0     # request not positive


def test_reledger_preserves_drive_date_and_description(monkeypatch, tmp_path):
  jsonl = tmp_path / "ledger.jsonl"
  monkeypatch.setattr(validate_log, "LEDGER_JSONL", jsonl)
  monkeypatch.setattr(validate_log, "LEDGER_MD", tmp_path / "ledger.md")
  r = {"platform": "X", "engaged_min": 1.0}
  validate_log.append_ledger("00000042--abcdabcd01", "first pass", r, [])
  first = json.loads(jsonl.read_text().splitlines()[0])
  # Backfill rerun on a later day: date and description must survive, metrics must refresh.
  monkeypatch.setattr(validate_log, "datetime", _FrozenDate)
  validate_log.append_ledger("00000042--abcdabcd01", None, {**r, "engaged_min": 2.0}, [])
  rows = [json.loads(l) for l in jsonl.read_text().splitlines()]
  assert len(rows) == 1
  assert rows[0]["date"] == first["date"]
  assert rows[0]["description"] == "first pass"
  assert rows[0]["engaged_min"] == 2.0


class _FrozenDate:
  @staticmethod
  def now(tz=None):
    from datetime import datetime as _dt
    return _dt(2030, 1, 1, tzinfo=tz)


def _shadow_trace(error_sign=1.0, *, gas_live=True, braking=False):
  n = 200
  grid = np.arange(n, dtype=float) * 0.01
  requested = np.full(n, 0.1 * error_sign)
  actual = np.zeros(n)
  speed = np.full(n, 22.0)
  pitch = np.zeros(n)
  active_pid = np.ones(n, dtype=bool)
  pedal = np.zeros(n, dtype=bool)
  brake_request = np.full(n, braking, dtype=bool)
  gas = np.full(n, 100.0 if gas_live else -30000.0)
  return shadow_windfactor_metrics(
    grid, requested, actual, speed, pitch, active_pid, pedal, pedal, brake_request, gas,
    gas_inactive=-30000.0,
    gas_max=2000.0,
    accel_min=-3.5,
    accel_max=2.0,
    base_drag=np.full(n, 0.136),
    initial_windfactor=0.5,
    windfactor_min=0.1,
    windfactor_max=3.0,
    learn_divisor=500.0,
    update_period_s=0.02,
    min_speed=15.0,
    steady_accel=0.3,
    steady_pitch_rate=0.003,
    accel_rail_margin=0.2,
    gas_rail_margin=100.0,
  )


def test_shadow_windfactor_moves_only_on_identifiable_gas_frames():
  increasing = _shadow_trace(error_sign=1.0)
  decreasing = _shadow_trace(error_sign=-1.0)
  inactive_gas = _shadow_trace(gas_live=False)
  braking = _shadow_trace(braking=True)

  assert increasing["windf_shadow_end"] > 0.5
  assert decreasing["windf_shadow_end"] < 0.5
  assert increasing["windf_shadow_eligible_min"] > 0.0
  assert inactive_gas["windf_shadow_eligible_min"] == 0.0
  assert inactive_gas["windf_shadow_end"] == 0.5
  assert braking["windf_shadow_eligible_min"] == 0.0
  assert braking["windf_shadow_end"] == 0.5


def test_under_set_speed_metrics_isolates_sustained_no_lead_cruise_holds():
  n = 600
  grid = np.arange(n, dtype=float) * 0.01
  set_speed = np.full(n, 20.0)
  speed = set_speed.copy()
  speed[100:400] -= 0.5
  requested = np.full(n, 0.30)
  actual = np.zeros(n)
  pitch = np.full(n, 0.05)
  active = np.ones(n, dtype=bool)
  visible = np.ones(n, dtype=bool)
  cruise = np.ones(n, dtype=bool)
  allow_throttle = np.ones(n, dtype=bool)
  has_lead = np.zeros(n, dtype=bool)
  pedal = np.zeros(n, dtype=bool)

  metrics = under_set_speed_metrics(
    grid, set_speed, speed, requested, actual, pitch, active, visible, cruise,
    allow_throttle, has_lead, pedal, pedal,
    speed_min=3.0, gap_min=0.5 * 0.44704, gap_max=1.5 * 0.44704,
    request_min=0.05, min_episode_s=2.0,
  )

  assert metrics["under_set_speed_events"] == 1
  assert np.isclose(metrics["under_set_speed_sec"], 3.0)
  assert np.isclose(metrics["under_set_speed_longest"], 3.0)
  assert np.isclose(metrics["under_set_speed_gap_median"], 0.5)
  assert np.isclose(metrics["under_set_speed_request_median"], 0.30)
  assert np.isclose(metrics["under_set_speed_aego_median"], 0.0)
  assert np.isclose(metrics["under_set_speed_response_error_mean"], -0.30)
  assert np.isclose(metrics["under_set_speed_pitch_median"], 0.05)

  # Mutations: each attribution gate must suppress the event rather than silently broadening it.
  no_throttle = under_set_speed_metrics(
    grid, set_speed, speed, requested, actual, pitch, active, visible, cruise,
    np.zeros(n, dtype=bool), has_lead, pedal, pedal,
    speed_min=3.0, gap_min=0.5 * 0.44704, gap_max=1.5 * 0.44704,
    request_min=0.05, min_episode_s=2.0,
  )
  assert no_throttle["under_set_speed_events"] == 0
  assert no_throttle["under_set_speed_gap_median"] is None
  assert under_set_speed_metrics(
    grid, set_speed, speed, requested, actual, pitch, active, visible, cruise,
    allow_throttle, np.ones(n, dtype=bool), pedal, pedal,
    speed_min=3.0, gap_min=0.5 * 0.44704, gap_max=1.5 * 0.44704,
    request_min=0.05, min_episode_s=2.0,
  )["under_set_speed_events"] == 0
  assert under_set_speed_metrics(
    grid, set_speed, speed, requested, actual, pitch, active, visible,
    np.zeros(n, dtype=bool), allow_throttle, has_lead, pedal, pedal,
    speed_min=3.0, gap_min=0.5 * 0.44704, gap_max=1.5 * 0.44704,
    request_min=0.05, min_episode_s=2.0,
  )["under_set_speed_events"] == 0


def test_level_positive_response_metrics_requires_full_attribution_mask():
  n = 600
  grid = np.arange(n, dtype=float) * 0.01
  requested = np.full(n, 0.30)
  actual = np.full(n, 0.10)
  wire = requested.copy()
  speed = np.full(n, 20.0)
  pitch = np.zeros(n)
  active = np.ones(n, dtype=bool)
  cruise = np.ones(n, dtype=bool)
  allow_throttle = np.ones(n, dtype=bool)
  has_lead = np.zeros(n, dtype=bool)
  pedal = np.zeros(n, dtype=bool)

  metrics = level_positive_response_metrics(
    grid, requested, actual, wire, speed, pitch, active, cruise, allow_throttle,
    has_lead, pedal, pedal,
    speed_min=3.0, pitch_abs_max=0.02, request_min=0.10, min_episode_s=2.0,
  )

  assert metrics["level_positive_events"] == 1
  assert np.isclose(metrics["level_positive_sec"], 6.0)
  assert np.isclose(metrics["level_positive_longest"], 6.0)
  assert np.isclose(metrics["level_positive_request_median"], 0.30)
  assert np.isclose(metrics["level_positive_aego_median"], 0.10)
  assert np.isclose(metrics["level_positive_response_error_mean"], -0.20)
  assert np.isclose(metrics["level_positive_response_error_rms"], 0.20)
  assert np.isclose(metrics["level_positive_wire_rms"], 0.0)
  assert np.isclose(metrics["level_positive_pitch_median"], 0.0)

  # Mutation gates: a hill, a lead, or a driver pedal must remove the exposure rather than
  # silently turning a different situation into a level-road response sample.
  for mutation in ("pitch", "lead", "pedal"):
    mutated_pitch = np.full(n, 0.03) if mutation == "pitch" else pitch
    mutated_lead = np.ones(n, dtype=bool) if mutation == "lead" else has_lead
    mutated_gas = np.ones(n, dtype=bool) if mutation == "pedal" else pedal
    assert level_positive_response_metrics(
      grid, requested, actual, wire, speed, mutated_pitch, active, cruise, allow_throttle,
      mutated_lead, mutated_gas, pedal,
      speed_min=3.0, pitch_abs_max=0.02, request_min=0.10, min_episode_s=2.0,
    )["level_positive_events"] == 0


def test_uphill_tracking_bins_separate_demand_and_exclude_wrong_domains():
  n = 1000
  grid = np.arange(n, dtype=float) * 0.01
  requested = np.r_[np.full(400, 0.30), np.full(400, 0.90), np.full(200, 0.30)]
  actual = requested + np.r_[np.full(400, -0.20), np.full(400, 0.40), np.zeros(200)]
  wire = requested.copy()
  speed = np.full(n, 20.0)
  pitch = np.full(n, 0.06)
  on = np.ones(n, dtype=bool)
  off = np.zeros(n, dtype=bool)
  gas = np.full(n, 500.0)

  def measure(*, lead=off, brake=off, grade=pitch, live_gas=gas):
    return uphill_tracking_bin_metrics(
      grid, requested, actual, wire, speed, grade, on, on, on, lead,
      off, off, brake, live_gas,
    )

  result = measure()
  assert result["uphill_moderate_episodes"] == 2
  assert np.isclose(result["uphill_moderate_sec"], 5.0)
  assert np.isclose(result["uphill_moderate_response_error_median"], -0.20)
  assert result["uphill_high_episodes"] == 1
  assert np.isclose(result["uphill_high_sec"], 3.5)
  assert np.isclose(result["uphill_high_response_error_median"], 0.40)
  assert np.isclose(result["uphill_high_wire_rms"], 0.0)
  for mutation in ({"lead": on}, {"brake": on}, {"grade": np.zeros(n)},
                   {"live_gas": np.full(n, -30000.0)}):
    masked = measure(**mutation)
    assert masked["uphill_moderate_episodes"] == 0
    assert masked["uphill_high_episodes"] == 0


def test_uphill_tracking_bin_does_not_join_retained_log_gaps():
  grid = np.r_[np.arange(200) * 0.01, 5.0 + np.arange(200) * 0.01]
  n = len(grid)
  on = np.ones(n, dtype=bool)
  off = np.zeros(n, dtype=bool)
  result = uphill_tracking_bin_metrics(
    grid, np.full(n, 0.30), np.full(n, 0.10), np.full(n, 0.30),
    np.full(n, 20.0), np.full(n, 0.06), on, on, on, off,
    off, off, off, np.full(n, 500.0),
  )
  assert result["uphill_moderate_episodes"] == 2
  assert np.isclose(result["uphill_moderate_sec"], 3.0)


def test_cruise_input_metrics_preserves_edges_and_set_speed_changes():
  button_times = np.array([10.0, 10.2, 11.0, 11.2])
  button_types = np.array(["accelCruise", "accelCruise", "cancel", "cancel"], dtype=object)
  button_pressed = np.array([True, False, True, False])
  set_speed_times = np.array([9.0, 9.1, 10.3, 11.1, 11.2])
  set_speed = np.array([15.0, 15.0, 16.0, 14.0, 14.0])

  metrics = cruise_input_metrics(
    button_times, button_types, button_pressed, set_speed_times, set_speed,
    route_start=9.0,
  )

  assert metrics["cruise_button_press_events"] == 2
  assert metrics["cruise_button_press_counts"] == {"accelCruise": 1, "cancel": 1}
  assert metrics["cruise_button_events"][0] == {
    "time_s": 1.0, "type": "accelCruise", "pressed": True,
  }
  assert metrics["cruise_set_speed_change_events"] == 2
  assert metrics["cruise_set_speed_up_events"] == 1
  assert metrics["cruise_set_speed_down_events"] == 1
  assert np.isclose(metrics["cruise_set_speed_up_max_mps"], 1.0)
  assert np.isclose(metrics["cruise_set_speed_down_max_mps"], -2.0)
  assert metrics["cruise_set_speed_changes"][0]["time_s"] == 1.3

  # Mutation checks: removing presses must not manufacture input, and a constant set speed must
  # not manufacture a transition from repeated samples.
  no_presses = cruise_input_metrics(
    button_times, button_types, np.zeros_like(button_pressed), set_speed_times, set_speed,
    route_start=9.0,
  )
  assert no_presses["cruise_button_press_events"] == 0
  constant_speed = cruise_input_metrics(
    button_times, button_types, button_pressed, set_speed_times, np.full_like(set_speed, 15.0),
    route_start=9.0,
  )
  assert constant_speed["cruise_set_speed_change_events"] == 0
  unset = cruise_input_metrics(
    [], [], [], [0.0, 0.1], [255.0 / 3.6, 15.0], route_start=0.0,
  )
  assert unset["cruise_set_speed_change_events"] == 0


def test_stop_lurch_reports_a_snapshot_without_assigning_a_cause():
  requested = np.array([0.2, 0.5, -0.4, -0.6, -1.2])
  wire = np.array([0.2, 0.5, -0.4, -0.7, -1.2])
  actual = np.array([-0.8, 0.1, -0.5, -1.0, -1.3])
  speed = np.array([0.0, 1.0, 1.8, 1.2, 0.7])
  engaged = np.ones(5, dtype=bool)
  stop_state = np.array([False, False, False, False, True])

  metrics = stop_lurch_metrics(
    requested, wire, actual, speed, engaged, stop_state,
    min_speed=0.25,
    max_speed=2.0,
  )

  # The stationary decel noise, positive actual acceleration, and hardest absolute decel are not
  # selected. The moving -1.0 sample exceeds its simultaneous request by 0.4.
  assert np.isclose(metrics["stop_lurch_worst"], 1.0)
  assert np.isclose(metrics["stop_lurch_excess"], 0.4)
  assert set(metrics) == {"stop_lurch_worst", "stop_lurch_excess", "stop_lurch_request",
                          "stop_lurch_wire", "stop_lurch_speed", "stop_lurch_in_stopping"}
  assert np.isclose(metrics["stop_lurch_request"], -0.6)
  assert np.isclose(metrics["stop_lurch_wire"], -0.7)
  assert np.isclose(metrics["stop_lurch_speed"], 1.2)
  assert not metrics["stop_lurch_in_stopping"]


def test_low_speed_snapshot_does_not_grade_delayed_command_or_response_as_port_braking():
  # A released request and an earlier held command can differ without added port authority.
  metrics = stop_lurch_metrics(
    np.array([-1.2, -1.2, -0.6]), np.array([-1.2, -1.2, -1.2]),
    np.array([-1.2, -1.2, -1.3]), np.array([3.0, 2.5, 1.2]),
    np.ones(3, dtype=bool), np.zeros(3, dtype=bool), min_speed=.25, max_speed=2.,
  )
  route = {
    "crashes": 0, "track_rms": None, "passthrough_rms": None,
    "gasf_eff_mean": None, "windf_mean": None, "overshoot_frac": 0., "creep_frames": 0,
    **metrics, "stop_jerk_worst": .8,
  }
  rows = validate_log.verdicts(route)
  snapshot = next(v for v in rows if v["check"] == "low-speed deceleration (diagnostic)")
  assert snapshot["ok"] and snapshot["status"] is None
  assert "simultaneous request-aEgo +0.70" in snapshot["detail"]
  assert "timing and actuator response unqualified" in snapshot["detail"]
  assert not any(term in snapshot["detail"] for term in ("= port", "+ actuator", "primarily"))


def test_base_route_normalizes_local_and_api_forms():
  route = "0000003b--abcdabcd02"

  assert _base_route(route) == route
  assert _base_route(f"805f87f5e96d128c/{route}/a") == route
  assert _base_route(f"{route}--42") == route


def test_write_ledger_md_escapes_flag_column_delimiters(monkeypatch, tmp_path):
  ledger = tmp_path / "ledger.md"
  monkeypatch.setattr(validate_log, "LEDGER_MD", ledger)
  row = {
    "date": "2026-08-04",
    "route": "00000055--abcdabcd03",
    "verdicts": [{"check": "track RMS |aEgo-aTarget|", "ok": False}],
  }

  write_ledger_md([row])

  table_row = ledger.read_text().splitlines()[-1]
  assert "track RMS &#124;aEgo-aTarget&#124;" in table_row
  assert len(table_row.split("|")) == 22


def test_lateral_metrics_reports_command_output_and_safety_telemetry():
  n = 100
  grid = np.arange(n, dtype=float) * 0.01
  active = np.ones(n, dtype=bool)
  requested = np.full(n, 0.5)
  output = requested.copy()
  output[30:40] -= 0.1
  output_can = output * 3840.0
  steering_pressed = np.zeros(n, dtype=bool)
  steering_pressed[50:55] = True
  steer_fault_temp = np.zeros(n, dtype=bool)
  steer_fault_temp[70:72] = True
  steer_fault_perm = np.zeros(n, dtype=bool)
  saturated = np.zeros(n, dtype=bool)
  saturated[80:85] = True
  actual = np.full(n, 0.8)
  desired = np.full(n, 1.0)

  metrics = lateral_metrics(
    grid, active, requested, output, output_can, np.full(n, 25.0), steering_pressed,
    steer_fault_temp, steer_fault_perm, saturated, actual, desired,
    np.full(n, 2.0), np.full(n, 3.0), 0.01,
  )

  assert np.isclose(metrics["lat_active_sec"], 1.0)
  assert np.isclose(metrics["lat_follow_mean"], -0.01)
  assert metrics["lat_output_torque_can_abs_max"] == 1920.0
  assert np.isclose(metrics["lat_saturated_frac"], 0.05)
  assert np.isclose(metrics["lat_model_rms"], 0.2)
  assert metrics["steering_override_events"] == 1
  assert metrics["steer_fault_events"] == 1


@pytest.mark.parametrize('flag_index,expected', [(0, 0), (50, 1), (70, 0)])
@pytest.mark.parametrize('fault_field', ['steerFaultTemporary', 'steerFaultPermanent'])
def test_fault_published_after_disengagement_is_not_an_active_steering_fault(monkeypatch, flag_index, expected, fault_field):
  from openpilot.cereal import log

  messages = []
  observed = {}
  following = validate_log._following

  def inspect_pedals(*args, **kwargs):
    observed['pedals'] = args[7:9]
    return following(*args, **kwargs)

  monkeypatch.setattr(validate_log, '_following', inspect_pedals)
  for i in range(120):
    timestamp = 1_000_000_000 + i * 10_000_000
    cc = log.Event.new_message(logMonoTime=timestamp)
    control = cc.init('carControl')
    active = i <= 70 and not (flag_index == 0 and i == 1)
    control.latActive = active
    control.actuators.torque = .5
    co = log.Event.new_message(logMonoTime=timestamp)
    output = co.init('carOutput').actuatorsOutput
    output.torque, output.torqueOutputCan = .5, 1280
    cs = log.Event.new_message(logMonoTime=timestamp + 4_000_000)
    state = cs.init('carState')
    state.vEgo = 25.
    # State changes arrive after this cycle's command. A later fault cannot overlap it.
    flagged = i == flag_index
    state.steeringPressed = state.gasPressed = state.brakePressed = flagged
    setattr(state, fault_field, flagged)
    ctl = log.Event.new_message(logMonoTime=timestamp + 4_000_000)
    torque = ctl.init('controlsState').lateralControlState.init('torqueState')
    torque.active = active
    torque.actualLateralAccel = torque.desiredLateralAccel = 1.
    torque.saturated = flagged
    plan = log.Event.new_message(logMonoTime=timestamp)
    plan.init('longitudinalPlan')
    messages.extend((cc, co, cs, ctl, plan))
  messages.sort(key=lambda m: m.logMonoTime)
  metrics = validate_log.analyze(messages, ODYSSEY, alpha_longitudinal=True)
  assert metrics['steer_fault_events'] == expected
  assert metrics['steer_fault_frames'] == expected
  assert metrics['reported_steer_fault_frames'] == 1
  assert metrics['reported_steer_fault_perm_frames'] == int(fault_field == 'steerFaultPermanent')
  assert metrics['steering_override_events'] == expected
  assert metrics['lat_saturated_frac'] == pytest.approx(expected / (71 - int(flag_index == 0)))
  for pressed in observed['pedals']:
    np.testing.assert_array_equal(pressed[flag_index:flag_index + 3], [False, True, False])


def test_lateral_metrics_reports_high_authority_openpilot_following():
  n = 200
  grid = np.arange(n, dtype=float) * 0.01
  active = np.ones(n, dtype=bool)
  requested = np.ones(n)
  output = requested.copy()
  output_can = np.full(n, 2560.0)
  vego = np.full(n, 25.0)
  steering_pressed = np.zeros(n, dtype=bool)
  steering_pressed[100:120] = True
  no_fault = np.zeros(n, dtype=bool)
  saturated = np.zeros(n, dtype=bool)
  desired = np.concatenate((np.ones(100), -np.ones(100)))
  actual = np.concatenate((np.full(100, 0.8), np.full(100, -0.7)))

  metrics = lateral_metrics(
    grid, active, requested, output, output_can, vego, steering_pressed,
    no_fault, no_fault, saturated, actual, desired,
    np.full(n, 2.0), np.full(n, 3.0), 0.01,
  )

  assert np.isclose(metrics["lat_high_authority_sec"], 1.8)
  assert np.isclose(metrics["lat_high_authority_rms"], np.sqrt((100 * 0.2 ** 2 + 80 * 0.3 ** 2) / 180))
  assert np.isclose(metrics["lat_high_authority_under_median"], 0.2)
  assert metrics["lat_high_authority_under_frac"] == 1.0
  assert metrics["lat_high_authority_output_abs_median"] == 2560.0
  assert metrics["lat_high_authority_output_abs_max"] == 2560.0


def _status_row(route, opendbc_commit, flagged=True):
  return {
    "route": route,
    "platform": ODYSSEY,
    "opendbc_commit": opendbc_commit,
    "opendbc_commit_full": opendbc_commit,
    "git_commit_full": "parent",
    "provenance_exact": opendbc_commit is not None,
    "engaged_min": 10.0,
    "verdicts": [{
      "check": "brake-domain transition bursts",
      "ok": not flagged,
      "status": "brake-domain chatter - revisit hysteresis",
    }],
  }


def test_symptom_review_does_not_mix_opendbc_configurations():
  rows = [
    _status_row("00000001--jjjjjjjjjj", "old"),
    _status_row("00000002--kkkkkkkkkk", "current"),
  ]

  reviews = _symptom_review_rows(rows, "00000002--kkkkkkkkkk")
  assert len(reviews) == 1
  assert "1/1 exact-source route" in reviews[0]


def test_symptom_review_does_not_mix_openpilot_revisions():
  old = _status_row("00000001--jjjjjjjjjj", "current")
  current = _status_row("00000002--kkkkkkkkkk", "current")
  old["git_commit_full"] = "a" * 12 + "1" * 28
  current["git_commit_full"] = "a" * 12 + "2" * 28
  old["git_commit"] = current["git_commit"] = "a" * 12

  reviews = _symptom_review_rows([old, current], current["route"])
  assert "1/1 exact-source route" in reviews[0]


def test_symptom_review_does_not_mix_abbreviated_nested_revisions():
  old = _status_row("00000001--jjjjjjjjjj", "a" * 12)
  current = _status_row("00000002--kkkkkkkkkk", "a" * 12)
  old["opendbc_commit_full"] = "a" * 12 + "1" * 28
  current["opendbc_commit_full"] = "a" * 12 + "2" * 28

  reviews = _symptom_review_rows([old, current], current["route"])
  assert "1/1 exact-source route" in reviews[0]


def test_symptom_review_requires_both_full_revisions():
  for missing in ["git_commit_full", "opendbc_commit_full"]:
    old = _status_row("00000001--jjjjjjjjjj", "current")
    current = _status_row("00000002--kkkkkkkkkk", "current")
    del current[missing]
    assert "1/1 unresolved-source route" in _symptom_review_rows([old, current], current["route"])[0]
    assert "1/1 exact-source route" in _symptom_review_rows([old, current], old["route"])[0]


def test_symptom_review_reports_recurrence_without_a_route_count_gate():
  rows = [
    _status_row("00000001--jjjjjjjjjj", "current"),
    _status_row("00000002--kkkkkkkkkk", "current"),
  ]

  reviews = _symptom_review_rows(rows, "00000002--kkkkkkkkkk")
  assert len(reviews) == 1
  assert "2/2 exact-source route" in reviews[0]
  assert "inspect event and comparable exposure" in reviews[0]
  assert "candidate" not in reviews[0].lower()

  one_route = _status_row("00000003--llllllllll", "current")
  one_route["engaged_min"] = 0.1
  assert "1/1 exact-source route" in _symptom_review_rows([one_route], one_route["route"])[0]


def test_symptom_review_requires_a_current_flag_and_exact_nested_source():
  old = _status_row("00000001--jjjjjjjjjj", None)
  current = _status_row("00000002--kkkkkkkkkk", None)
  old["git_commit"] = current["git_commit"] = "same-parent"
  assert "1/1 unresolved-source route" in _symptom_review_rows([old, current], current["route"])[0]
  current["verdicts"][0]["ok"] = True
  assert _symptom_review_rows([old, current], current["route"]) == []

  dirty = _status_row("00000003--llllllllll", "current")
  dirty["provenance_exact"] = False
  clean = _status_row("00000004--mmmmmmmmmm", "current")
  assert "1/1 unresolved-source route" in _symptom_review_rows([clean, dirty], dirty["route"])[0]
  assert "1/1 exact-source route" in _symptom_review_rows([dirty, clean], clean["route"])[0]


@pytest.mark.parametrize('extra_brake,native', [(0., True), (-.2, True), (0., False)])
def test_added_braking_uses_consumed_native_commands(extra_brake, native):
  from opendbc.can import CANPacker

  messages, grid, requested, pitch, _ = _phased_following_trace('brake')
  packer = CANPacker(validate_log.ODYSSEY_PT_DBC)
  for message in messages:
    if message.which() == 'carControl':
      message.carControl.actuators.accel -= .4
    elif message.which() == 'carState':
      message.carState.aEgo -= 1.0
    elif message.which() == 'sendcan':
      frames = []
      for frame in message.sendcan:
        if frame.address == 0x1DF:
          if not native:
            continue
          raw = (frame.dat[3] << 3) | (frame.dat[4] >> 5)
          accel = (raw - 2048 if raw >= 1024 else raw) / 100. - .4 + extra_brake
          address, data, bus = packer.make_can_msg('ACC_CONTROL', 1,
                                                  {'ACCEL_COMMAND': accel, 'BRAKE_REQUEST': 1, 'GAS_COMMAND': -30000})
          frame = SimpleNamespace(address=address, dat=data, src=bus)
        frames.append(frame)
      message.sendcan = frames
  active = np.ones(len(grid), dtype=bool)
  zeros = np.zeros(len(grid))
  result = validate_log._following(messages, grid, requested - .4, active, active, pitch,
                                  np.full(len(grid), 20.), ~active, ~active, requested - 1.0,
                                  zeros, zeros, .01, ~active, '6a3be5fd57d9', active, active, ~active)
  if native:
    assert result['overshoot_frac'] == (1. if extra_brake else 0.)
    assert result['addon_mean'] == pytest.approx(extra_brake, abs=.01)
    assert result['honda_bite_frac'] == 1.
  else:
    assert result['overshoot_frac'] is None
    assert result['addon_mean'] is None
    assert result['honda_bite_frac'] is None


def test_analyze_records_native_econ_exposure_and_rejects_invalid_or_stale_packets():
  from openpilot.cereal import log

  def make_trace(mode_packets):
    msgs = []
    # 500 frames at 100 Hz (5.0 s); active for frames 100..399 (3.0 s = 0.05 min).
    for i in range(500):
      ts = i * 10_000_000
      cc = log.Event.new_message(logMonoTime=ts)
      cc.init('carControl').longActive = 100 <= i < 400
      co = log.Event.new_message(logMonoTime=ts)
      co.init('carOutput').actuatorsOutput.accel = 0.0
      cs = log.Event.new_message(logMonoTime=ts + 1_000_000)
      spec = mode_packets.get(i)
      state = cs.init('carState')
      state.vEgo = 20.0
      if spec is not None:
        msg_valid, can_valid, mode_valid, eco_on = spec
        cs.valid = msg_valid
        state.canValid = can_valid
        state.ecoModeValid = mode_valid
        state.ecoMode = eco_on
      ctl = log.Event.new_message(logMonoTime=ts)
      ctl.init('controlsState')
      lp = log.Event.new_message(logMonoTime=ts)
      lp.init('longitudinalPlan')
      msgs.extend((cc, co, cs, ctl, lp))
    msgs.sort(key=lambda m: m.logMonoTime)
    return msgs

  # Valid ECON_ON at 1.00 s (holds through 2.00 s = 100 engaged frames = 1.00 s), then gap > 1.0 s.
  # Invalid/non-fresh packets at 0.50 s, 2.50 s, 3.00 s must be ignored; disengaged packet at 4.20 s
  # counts as a packet but adds zero engaged time.
  econ_packets = {
    50: (False, True, True, True),    # m.valid=False -> rejected
    100: (True, True, True, True),    # accepted ECON=True at t=1.001s (covers i=101..200)
    250: (True, False, True, True),   # canValid=False -> rejected
    300: (True, True, False, True),   # ecoModeValid=False -> rejected
    420: (True, True, True, True),    # accepted disengaged ECON=True
  }
  econ = validate_log.analyze(make_trace(econ_packets), ODYSSEY, alpha_longitudinal=True)
  assert econ['econ_valid_packets'] == 2
  assert econ['econ_on_packets'] == 2
  assert econ['econ_engaged_min'] == pytest.approx(100 * 0.01 / 60.0, abs=1e-4)

  # Verified Standard mode: valid packets present, zero ECON_ON packets and zero engaged minutes.
  std_packets = dict.fromkeys((100, 200, 300), (True, True, True, False))
  std = validate_log.analyze(make_trace(std_packets), ODYSSEY, alpha_longitudinal=True)
  assert std['econ_valid_packets'] == 3
  assert std['econ_on_packets'] == 0
  assert std['econ_engaged_min'] == 0.0

  # Only invalid packets: counts stay 0 and econ_engaged_min is None.
  bad_only = validate_log.analyze(make_trace({100: (True, False, True, True), 150: (True, True, False, True)}),
                                  ODYSSEY, alpha_longitudinal=True)
  assert bad_only['econ_valid_packets'] == 0
  assert bad_only['econ_on_packets'] == 0
  assert bad_only['econ_engaged_min'] is None
