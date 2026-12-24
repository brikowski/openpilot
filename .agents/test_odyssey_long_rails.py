"""Odyssey active-longitudinal panda-rail and command regressions.

The archived upstream Odyssey route does not exercise openpilot longitudinal. These tests drive
the active path across accel, speed, and grade; require each ACC_CONTROL frame to pass the Honda TX
hook; and separately guard the Odyssey command domains and gas/brake mutual exclusion. They do not
grade road behavior.
"""
import unittest

import numpy as np

from opendbc.car import DT_CTRL, structs
from opendbc.car.car_helpers import interfaces
from opendbc.car.honda.carcontroller import ODYSSEY_RESPONSE_DELAY_FRAMES, ODYSSEY_RESPONSE_SLEW_COUNTS
from opendbc.car.honda.values import CAR, CarControllerParams
from opendbc.safety.tests.libsafety import libsafety_py

PLATFORM = CAR.HONDA_ODYSSEY_5G_MMR
LongCtrlState = structs.CarControl.Actuators.LongControlState

# honda_tx_hook / HONDA_BOSCH_LONG_LIMITS, in raw signal counts
ACCEL_MIN_COUNTS, ACCEL_MAX_COUNTS = -350, 200
GAS_INACTIVE, GAS_MAX = -30000, 2000


def _car_params(alpha_long=True):
  return interfaces[PLATFORM].get_params(PLATFORM, {0: {}, 1: {}, 2: {}}, [], alpha_long, False, docs=False)


def _decode_acc_control(dat):
  accel = (dat[3] << 3) | ((dat[4] >> 5) & 0x7)
  if accel >= 1024:
    accel -= 2048
  gas = int.from_bytes(dat[0:2], "big", signed=True)
  # ACC_CONTROL.BRAKE_REQUEST is Motorola start bit 34: byte 4, bit 2. Bit 3 is a
  # different signal and previously made both BRAKE_REQUEST=0 assertions vacuous.
  brake_request = (dat[4] >> 2) & 0x1
  return accel, gas, brake_request


def _run(long_active, accels, pitch, vego, aegos=None, long_control_state=LongCtrlState.pid, gas_pressed=False, target_gear=None,
         brake_pressed=False, computer_braking=False, user_brake=0.):
  """Drive the active longitudinal path and check every frame against the real safety hook."""
  CP = _car_params()
  CI = interfaces[PLATFORM](CP.copy())

  safety = libsafety_py.libsafety
  cfg = CP.safetyConfigs[-1]
  assert safety.set_safety_hooks(cfg.safetyModel.raw, cfg.safetyParam) == 0
  safety.init_tests()
  safety.set_controls_allowed(True)

  CI.update([])   # populates CarState-derived attrs the controller reads (acc_hud, etc.)

  active_values = np.broadcast_to(np.asarray(long_active, dtype=bool), len(accels))
  pitch_values = None if pitch is None else np.broadcast_to(np.asarray(pitch, dtype=float), len(accels))
  speed_values = np.broadcast_to(np.asarray(vego, dtype=float), len(accels))
  aego_values = np.zeros(len(accels)) if aegos is None else np.broadcast_to(np.asarray(aegos, dtype=float), len(accels))
  gas_pressed_values = np.broadcast_to(np.asarray(gas_pressed, dtype=bool), len(accels))
  computer_braking_values = np.broadcast_to(np.asarray(computer_braking, dtype=bool), len(accels))
  user_brake_values = np.broadcast_to(np.asarray(user_brake, dtype=float), len(accels))
  long_states = np.broadcast_to(np.asarray(long_control_state), len(accels))
  rejects, seen = [], []
  for i, accel in enumerate(accels):
    speed = float(speed_values[i])
    CI.CS.out = structs.CarState(
      vEgo=speed, vEgoRaw=speed, aEgo=float(aego_values[i]), standstill=speed < 0.1,
      gasPressed=bool(gas_pressed_values[i]), brakePressed=brake_pressed, canValid=True,
      cruiseState=structs.CarState.CruiseState(enabled=True, available=True, speed=25.0),
    )
    cc = structs.CarControl(
      enabled=True, latActive=False, longActive=bool(active_values[i]),
      actuators=structs.CarControl.Actuators(accel=float(accel), longControlState=int(long_states[i])),
      orientationNED=[] if pitch_values is None else [0.0, float(pitch_values[i]), 0.0],
    )
    now = int(i * DT_CTRL * 1e9)
    if target_gear is not None:
      now += 1_000_000_000
      CI.CS.odyssey_car_gas = 0.0
      CI.CS.odyssey_engine_torque_ts_nanos = now - 5_000_000
      CI.CS.odyssey_target_gear = target_gear
      CI.CS.odyssey_target_gear_ts_nanos = now - 5_000_000
      CI.CS.odyssey_user_brake = float(user_brake_values[i])
      CI.CS.odyssey_computer_braking = bool(computer_braking_values[i])
      CI.CS.odyssey_computer_braking_ts_nanos = now - 5_000_000
    _, sendcan = CI.apply(cc.as_reader(), now)
    for addr, dat, bus in sendcan:
      if not safety.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus % 4, dat)):
        rejects.append((i, hex(addr), accel, pitch))
      if addr == 0x1DF:
        seen.append(_decode_acc_control(dat))
  return rejects, seen


# accel authority, plus deliberate overshoot past both rails so a missing clip cannot pass
ACCEL_SWEEP = np.concatenate([
  np.linspace(0.0, -5.0, 250),    # past BOSCH_ACCEL_MIN
  np.linspace(-5.0, 3.0, 250),    # past BOSCH_ACCEL_MAX
  np.linspace(3.0, 0.0, 100),
])


class TestOdysseyLongRails(unittest.TestCase):
  def test_brake_release_follows_coast_response_during_slow_request_easing(self):
    requests = np.r_[np.full(100, -.2), np.linspace(-.4, -.2, 202), np.full(20, -.2)]
    braking = np.r_[np.zeros(100, dtype=bool), np.ones(222, dtype=bool)]
    response = np.r_[np.full(100, -.3), np.full(222, -.55)]
    rejects, seen = _run(True, requests, pitch=0., vego=20., aegos=response, target_gear=7,
                         computer_braking=braking)
    assert not rejects
    mild = [(i, command) for i, command in enumerate(seen) if i * 2 >= 100 and requests[i * 2] > -.3]
    assert mild
    assert all(gas == GAS_INACTIVE and brake == 0 for _, (_, gas, brake) in mild)
    assert all(abs(accel / 100 - requests[i * 2]) <= .01 for i, (accel, _, _) in mild)
    assert any(brake == 1 for _, _, brake in seen[50:95])

  def test_brake_to_gas_handoff_waits_for_idle_feedback_inside_safety_rails(self):
    requests = [-.4] * 20 + [.05] * 40
    braking = [True] * 28 + [False] * 32
    pressure = [.125] * 36 + [.015625] * 24
    rejects, seen = _run(True, requests, pitch=0., vego=20., aegos=-.3, target_gear=7,
                         computer_braking=braking, user_brake=pressure)
    assert not rejects
    assert all(brake == 1 and gas == GAS_INACTIVE for _, gas, brake in seen[:10])
    assert all((accel, gas, brake) == (5, GAS_INACTIVE, 0) for accel, gas, brake in seen[10:18])
    assert all(accel == 5 and gas > 0 and brake == 0 for accel, gas, brake in seen[18:])

  def test_brake_release_waits_in_coast_without_brake_reentry_inside_safety_rails(self):
    requests = np.r_[np.zeros(100), np.full(60, -.95), np.full(100, -.4), np.full(10, -.4), np.full(10, -.95)]
    response = np.r_[np.full(160, -.8), np.full(100, -.9), np.full(20, -.8)]
    braking = np.r_[np.zeros(100, dtype=bool), np.ones(60, dtype=bool), np.zeros(120, dtype=bool)]
    pressure = np.r_[np.zeros(100), np.full(160, .125), np.full(20, .015625)]
    rejects, seen = _run(True, requests, pitch=.04, vego=22., aegos=response, target_gear=7,
                         computer_braking=braking, user_brake=pressure)
    self.assertEqual(rejects, [])
    self.assertTrue(all(gas == GAS_INACTIVE and brake == 1 for _, gas, brake in seen[50:80]))
    # Filtered brake error settles within 60 ms after prior under-deceleration before releasing into coast.
    self.assertTrue(all(accel == -40 and gas == GAS_INACTIVE for accel, gas, _ in seen[80:83]))
    self.assertTrue(all(command == (-40, GAS_INACTIVE, 0) for command in seen[83:130]))
    self.assertTrue(all(accel == -40 and gas >= 0 and brake == 0 for accel, gas, brake in seen[130:135]))
    self.assertTrue(all(accel == -95 and gas == GAS_INACTIVE and brake == 1 for accel, gas, brake in seen[135:]))

  def test_inactive_brake_overdeceleration_recovers_gas_inside_safety_rails(self):
    accels = np.full(220, -0.4)
    accels[-20:] = -1.0
    rejects, seen = _run(True, accels, .04, 21., aegos=-.8, target_gear=7)
    self.assertEqual(rejects, [])
    self.assertTrue(all(gas == GAS_INACTIVE and brake == 1 for _, gas, brake in seen[:50]))
    self.assertTrue(all(gas >= 0 and brake == 0 and accel == -40 for accel, gas, brake in seen[75:100]))
    self.assertTrue(all(gas > 0 for _, gas, _ in seen[90:100]))
    self.assertTrue(all(gas == GAS_INACTIVE and brake == 1 for _, gas, brake in seen[100:]))

  def test_zero_gas_release_precedes_settled_coast_braking_inside_safety_rails(self):
    requests = [np.full(240, .05)] + [np.r_[np.full(200, .1), .1 - slope * .01 * np.arange(100)]
                                    for slope in (.19, .21)]
    for requested in requests:
      rejects, seen = _run(True, requested, vego=21., pitch=-.03, aegos=.5, target_gear=7)
      assert not rejects
      coast = next((i for i, (_, gas, brake) in enumerate(seen) if gas == GAS_INACTIVE and brake == 0), None)
      braking = next((i for i, (_, _, brake) in enumerate(seen) if brake), None)
      assert coast is not None and braking is not None
      assert coast > 0 and seen[coast - 1][1] == 0
      assert braking - coast >= ODYSSEY_RESPONSE_DELAY_FRAMES
      assert all(gas == GAS_INACTIVE for _, gas, _ in seen[coast:])
      assert all(abs(accel / 100 - requested[i * 2]) <= .01 for i, (accel, _, _) in enumerate(seen))

  def test_braking_does_not_weaken_when_a_stronger_request_enters_stopping(self):
    requests = np.repeat([-.15, -.17, -.19, -.21, -.15, 0., .1], 2)
    states = np.repeat([LongCtrlState.pid, LongCtrlState.stopping, LongCtrlState.stopping,
                        LongCtrlState.stopping, LongCtrlState.pid, LongCtrlState.stopping, LongCtrlState.stopping], 2)
    rejects, seen = _run(True, requests, pitch=None, vego=.3, long_control_state=states)
    assert not rejects
    assert [accel for accel, _, _ in seen] == [-40, -42, -44, -46, -40, 0, 10]
    assert all(gas == GAS_INACTIVE and brake == 1 for _, gas, brake in seen[:6])
    assert seen[6][1] > 0 and seen[6][2] == 0

  def test_creep_braking_passes_safety_and_follows_request_release(self):
    requests = [-1.0, -0.8, -0.3, -0.1, 0.0, 0.1, -0.1, -0.3]
    rejects, seen = _run(True, np.repeat(requests, 2), pitch=None, vego=0.6)
    assert not rejects
    assert [accel for accel, _, _ in seen] == [-100, -80, -55, -35, 0, 10, -35, -55]
    assert all(gas == GAS_INACTIVE and brake == 1 for _, gas, brake in seen[:5] + seen[6:])
    assert seen[5][1] > 0 and seen[5][2] == 0

  def test_creep_braking_leaves_driver_override_and_road_speed_raw(self):
    for kwargs in ({'gas_pressed': True}, {'brake_pressed': True}):
      with self.subTest(kwargs=kwargs):
        rejects, seen = _run(True, [-0.3] * 20, pitch=0.0, vego=0.6, **kwargs)
        assert not rejects
        assert all(accel == -30 for accel, _, _ in seen)
    for speed in (2.0, 4.0, 8.0):
      rejects, seen = _run(True, [-0.3] * 20, pitch=0.0, vego=speed)
      assert not rejects
      assert all(accel == -30 for accel, _, _ in seen)
    rejects, seen = _run([True] * 20 + [False] * 20, [-0.3] * 40, pitch=0.0, vego=0.6)
    assert not rejects
    assert all(accel == -55 for accel, _, _ in seen[:10])
    assert all((accel, gas, brake) == (0, GAS_INACTIVE, 0) for accel, gas, brake in seen[10:])

  def test_settled_coast_shortfall_brakes_release_without_gas_above_passive_response(self):
    rejects, seen = _run(True, [-0.15] * 120 + [0.0] * 20 + [0.05] * 20 + [0.1] * 20 + [0.4] * 20, pitch=-0.03, vego=20.0,
                         aegos=0.3, target_gear=7)
    assert not rejects
    assert all(brake == 0 for _, _, brake in seen[:25])
    assert all(accel == -15 and gas == GAS_INACTIVE and brake == 1 for accel, gas, brake in seen[50:60])
    assert all(gas == GAS_INACTIVE and brake == 1 for _, gas, brake in seen[60:90])
    assert [accel for accel, _, _ in seen[60:90]] == [0] * 10 + [5] * 10 + [10] * 10
    assert all(accel == 40 and brake == 0 for accel, _, brake in seen[90:])

  def test_changed_passive_response_enters_brakes_after_coast_estimate_updates(self):
    requests = [-0.15] * 240 + [0.4] * 20
    aegos = [-0.15] * 120 + [0.3] * 140
    rejects, seen = _run(True, requests, pitch=0.0, vego=20.0, aegos=aegos, target_gear=7)
    assert not rejects
    assert all(brake == 0 for _, _, brake in seen[:60])
    assert all(accel == -15 and gas == GAS_INACTIVE and brake == 1 for accel, gas, brake in seen[91:120])
    assert all(accel == 40 and gas > 0 and brake == 0 for accel, gas, brake in seen[120:])

  def test_unknown_coast_keeps_easing_braking_without_changing_accel(self):
    requests = np.repeat([-.4] + [-.28 + i * .008 for i in range(12)], 2)
    rejects, seen = _run(True, requests, pitch=None, vego=20., aegos=requests - .3,
                         target_gear=6, computer_braking=True)
    assert not rejects
    assert all(brake == 1 for _, _, brake in seen)
    assert all(gas == GAS_INACTIVE for _, gas, _ in seen)
    np.testing.assert_allclose([accel / 100. for accel, _, _ in seen], requests[::2], atol=.01)

  def test_learned_coast_shortfall_keeps_requested_braking_until_release(self):
    braking_requests = np.repeat([-.4] * 10 + [-.28 + i * .008 for i in range(12)], 2)
    requests = np.r_[np.zeros(120), braking_requests, [0., 0., .1, .1]]
    aegos = np.r_[np.full(120, -.03), braking_requests - .3, np.zeros(4)]
    braking = np.r_[np.zeros(120, dtype=bool), np.ones(len(braking_requests) + 4, dtype=bool)]
    rejects, seen = _run(True, requests, pitch=0.0, vego=20., aegos=aegos,
                         target_gear=7, computer_braking=braking)
    assert not rejects
    assert all(brake == 0 for _, _, brake in seen[:60])
    assert all(brake == 1 and gas == GAS_INACTIVE for _, gas, brake in seen[60:-2])
    assert all(brake == 0 for _, _, brake in seen[-2:])
    assert seen[-2][0] == 0 and seen[-1][0] == 10

  def test_odyssey_uses_upstream_gas_ceiling(self):
    """Keep upstream's Odyssey request-to-gas endpoint."""
    params = CarControllerParams(_car_params())
    assert params.BOSCH_GAS_LOOKUP_V == [0, 1600]

  def test_gas_response_corrects_measured_shortfall_without_changing_request_or_rails(self):
    requests = [0.2] * 20 + [0.0] * 160
    _, matched = _run(True, requests, pitch=0.0, vego=18.0, aegos=0.0, target_gear=7)
    rejects, shortfall = _run(True, requests, pitch=0.0, vego=18.0, aegos=-0.3, target_gear=7)
    assert not rejects
    assert all(accel == 0 and brake == 0 for accel, _, brake in shortfall[10:])
    matched_gas = np.array([gas for _, gas, _ in matched])
    shortfall_gas = np.array([gas for _, gas, _ in shortfall])
    np.testing.assert_array_equal(shortfall_gas[:26], matched_gas[:26])
    assert shortfall_gas[26] > matched_gas[26]
    assert shortfall_gas[-1] - matched_gas[-1] > 100
    assert shortfall_gas.max() <= GAS_MAX

  def test_road_speed_coast_does_not_emit_negative_gas_bridge(self):
    """Entering [-0.19, 0) from coast remains neutral until positive demand, keeping active feedback inside rails."""
    requests = [-0.15] * 120 + [0.05] * 160
    _, matched = _run(True, requests, pitch=0.0, vego=18.0, aegos=0.05, target_gear=7)
    rejects, shortfall = _run(True, requests, pitch=0.0, vego=18.0, aegos=-0.3, target_gear=7)
    assert not rejects
    matched_gas = np.array([gas for _, gas, _ in matched])
    shortfall_gas = np.array([gas for _, gas, _ in shortfall])
    assert (shortfall_gas[:60] == GAS_INACTIVE).all()
    assert (shortfall_gas[60:] > 0).all()
    np.testing.assert_array_equal(shortfall_gas[:86], matched_gas[:86])
    assert shortfall_gas[-1] - matched_gas[-1] > 100
    assert shortfall_gas.max() <= 1600 <= GAS_MAX
    feedback = shortfall_gas - matched_gas
    assert np.max(np.diff(feedback[60:])) <= ODYSSEY_RESPONSE_SLEW_COUNTS + 1  # wire quantization

  def test_uphill_zero_request_keeps_only_an_active_gas_domain(self):
    requests = [0.2] * 100 + [0.0] * 100
    _, level = _run(True, requests, pitch=0.0, vego=18.0)
    rejects, uphill = _run(True, requests, pitch=0.07, vego=18.0)
    assert not rejects
    assert all(accel == 0 and brake == 0 for accel, _, brake in uphill[-25:])
    assert np.median([gas for _, gas, _ in uphill[-25:]]) > np.median([gas for _, gas, _ in level[-25:]]) + 100

    rejects, fresh = _run(True, [0.0] * 100, pitch=0.07, vego=18.0)
    assert not rejects
    assert all(accel == 0 and gas == GAS_INACTIVE and brake == 0 for accel, gas, brake in fresh)

  def test_brake_command_preserves_road_speed_request_across_grade_and_state(self):
    for vego, state in ((20., LongCtrlState.pid), (4., LongCtrlState.pid), (20., LongCtrlState.stopping)):
      for pitch in (None, np.nan, -.05, 0., .05):
        with self.subTest(vego=vego, state=state, pitch=pitch):
          requests = np.repeat([.5, -.31, -.6, -2.], 20)
          rejects, seen = _run(True, requests, pitch=pitch, vego=vego, aegos=2., long_control_state=state)
          assert not rejects
          np.testing.assert_array_equal([accel for accel, _, _ in seen], np.repeat([50, -31, -60, -200], 10))
          assert all(gas == GAS_INACTIVE and brake for _, gas, brake in seen[10:])

  def test_light_downhill_braking_preserves_request_magnitude_and_release(self):
    requests = np.r_[np.full(100, -.5), np.repeat([-.10, -.05, -.001, 0., .1, .25], 2)]
    rejects, seen = _run(True, requests, pitch=-.05, vego=20., target_gear=7)
    assert not rejects
    assert [accel for accel, _, _ in seen[-6:]] == [-10, -5, 0, 0, 10, 25]
    assert [brake for _, _, brake in seen[-6:]] == [1, 1, 1, 0, 0, 0]
    assert all(gas == GAS_INACTIVE for _, gas, _ in seen[-6:-2])
    assert seen[-2][1] == 0
    assert seen[-1][1] > 0
    assert seen[49][0] == -50

  def test_road_speed_coasts_through_raw_split_chatter(self):
    """Small negative requests must not alternate Honda's gas and friction-brake domains."""
    for vego in (5.0, 20.0, 31.0):
      for pitch in (-0.05, 0.0, 0.05):
        with self.subTest(vego=vego, pitch=pitch):
          # These requests bracket the upstream -0.20 split in the failed route. They must remain
          # neutral; a stronger request still gets immediate brake authority and positive gets gas.
          accels = np.array(([-0.18] * 4 + [-0.23] * 4) * 20 + [-0.29] * 20 + [-0.31] * 20 + [0.10] * 20)
          rejects, seen = _run(True, accels, pitch=pitch, vego=vego)
          assert not rejects
          coast = seen[:90]
          brake = seen[90:100]
          gas = seen[100:]
          assert all(command == GAS_INACTIVE and not brake_request for _, command, brake_request in coast)
          assert all(command == GAS_INACTIVE and brake_request for _, command, brake_request in brake)
          assert all(command != GAS_INACTIVE and not brake_request for _, command, brake_request in gas)

  def test_road_speed_brake_domain_releases_for_positive_request(self):
    """A settling brake request may cross the coast band, but positive gas releases immediately."""
    accels = np.array([-0.6] * 20 + [-0.55] * 20 + [0.10] * 20)
    rejects, seen = _run(True, accels, pitch=0.0, vego=20.0)
    assert not rejects
    brake = np.array([br for _, _, br in seen], dtype=bool)
    gas = np.array([gas for _, gas, _ in seen])
    # The state is intentionally narrow: negative coast requests do not re-arm/release the
    # friction-brake domain, while a positive request still gets gas on the next command.
    assert brake[:10].all()
    assert brake[10:20].all()
    assert not brake[-10:].any()
    assert (gas[-10:] != GAS_INACTIVE).all()

  def test_road_speed_coast_remains_neutral_until_positive_request(self):
    """A mild negative request from coast stays inactive coast before directly entering positive gas."""
    accels = np.array([0.10] * 20 + [-0.19] * 20 + [-0.21] * 20 + [-0.10] * 20 +
                      [0.01] * 20 + [0.03] * 20)
    rejects, seen = _run(True, accels, pitch=0.0, vego=20.0)
    assert not rejects
    gases = np.array([gas for _, gas, _ in seen])
    brake = np.array([br for _, _, br in seen], dtype=bool)
    assert (gases[:20] != GAS_INACTIVE).all(), "stock gas range pulsed inactive"
    assert (gases[20:40] == GAS_INACTIVE).all(), "coast recovery unexpectedly activated gas on negative request"
    assert (gases[40:50] > 0).all(), "positive road request did not re-enter gas"
    assert (gases[50:60] > 0).all(), "larger road request did not keep gas active"
    assert not brake.any(), "gas release hysteresis unexpectedly selected the brake domain"

  def test_grade_gas_load_tapers_at_zero_and_keeps_raw_accel(self):
    """Grade translation must keep the raw command and remain smooth through zero."""
    accels = np.full(400, 0.10)
    _, level = _run(True, accels, pitch=0.0, vego=31.0, aegos=0.10)
    _, downhill = _run(True, accels, pitch=-0.05, vego=31.0, aegos=0.10)
    _, uphill = _run(True, accels, pitch=0.05, vego=31.0, aegos=0.10)
    _, stopping = _run(True, accels, pitch=0.05, vego=31.0, aegos=0.10, long_control_state=LongCtrlState.stopping)
    _, missing_pose = _run(True, accels, pitch=None, vego=31.0, aegos=0.10)
    _, driver_gas = _run(True, accels, pitch=0.05, vego=31.0, aegos=0.10, gas_pressed=True)

    level_accel = np.array([accel for accel, _, _ in level])
    downhill_accel = np.array([accel for accel, _, _ in downhill])
    uphill_accel = np.array([accel for accel, _, _ in uphill])
    level_gas = np.array([gas for _, gas, _ in level])
    downhill_gas = np.array([gas for _, gas, _ in downhill])
    uphill_gas = np.array([gas for _, gas, _ in uphill])
    stopping_gas = np.array([gas for _, gas, _ in stopping])
    missing_pose_gas = np.array([gas for _, gas, _ in missing_pose])
    driver_gas_commands = np.array([gas for _, gas, _ in driver_gas])

    np.testing.assert_array_equal(level_accel, np.full(len(level_accel), 10))
    np.testing.assert_array_equal(downhill_accel, level_accel)
    np.testing.assert_array_equal(uphill_accel, level_accel)
    np.testing.assert_array_equal(stopping_gas, level_gas)
    np.testing.assert_array_equal(missing_pose_gas, level_gas)
    np.testing.assert_array_equal(driver_gas_commands, level_gas)
    assert np.median(downhill_gas[-50:]) < np.median(level_gas[-50:])
    assert np.median(uphill_gas[-50:]) > np.median(level_gas[-50:])
    assert uphill_gas.max() <= 1600 <= GAS_MAX

    near_zero = np.tile([0.01, -0.01], 100)
    _, uphill_crossings = _run(True, near_zero, pitch=0.03, vego=31.0)
    crossing_gas = np.array([gas for _, gas, _ in uphill_crossings])
    assert np.all(crossing_gas != GAS_INACTIVE)
    assert np.max(np.abs(np.diff(crossing_gas))) < 50, "near-zero request switched uphill gas load on and off"

    _, climb_level = _run(True, np.full(400, 0.30), pitch=0.0, vego=31.0, aegos=0.30)
    _, climb = _run(True, np.full(400, 0.30), pitch=0.072, vego=31.0, aegos=0.30)
    _, steep = _run(True, np.full(400, 0.83), pitch=0.072, vego=31.0, aegos=0.83)
    assert np.median([gas for _, gas, _ in climb[-50:]]) > np.median([gas for _, gas, _ in climb_level[-50:]])
    params = CarControllerParams(_car_params())
    assert max(gas for _, gas, _ in steep) <= params.BOSCH_GAS_LOOKUP_V[-1] <= GAS_MAX

  def test_grade_gas_zero_pitch_crossing_stays_smooth_inside_safety_rails(self):
    """Crests and valleys must not jump GAS_COMMAND when raw and filtered pitch briefly disagree."""
    pitches = np.r_[np.linspace(0.03, -0.02, 120), np.linspace(-0.02, 0.03, 120)]
    accels = np.full(len(pitches), 0.15)
    rejects, seen = _run(True, accels, pitch=pitches, vego=22.0, aegos=accels, target_gear=7)
    assert not rejects
    gases = np.array([gas for _, gas, _ in seen])
    assert all(accel == 15 and brake == 0 for accel, _, brake in seen)
    assert (gases >= 0).all()
    assert np.max(np.abs(np.diff(gases))) <= 15

  def test_uphill_negative_request_keeps_existing_gas_until_the_bounded_release(self):
    """A climb may need engine output for a negative net request, without arming gas from coast."""
    accels = np.array([0.10] * 200 + [-0.23] * 100 + [-0.27] * 100 + [-0.50] * 100)
    _, level = _run(True, accels, pitch=0.0, vego=31.0, aegos=accels, target_gear=7)
    rejects, uphill = _run(True, accels, pitch=0.03, vego=31.0, aegos=accels, target_gear=7)
    _, unqualified = _run(True, accels, pitch=0.03, vego=31.0, aegos=accels)
    _, excess = _run(True, accels, pitch=0.03, vego=31.0, aegos=.1, target_gear=7)
    assert not rejects

    level_accel = np.array([accel for accel, _, _ in level])
    uphill_accel = np.array([accel for accel, _, _ in uphill])
    level_gas = np.array([gas for _, gas, _ in level])
    uphill_gas = np.array([gas for _, gas, _ in uphill])
    np.testing.assert_array_equal(uphill_accel, level_accel)
    assert (level_gas[100:150] == GAS_INACTIVE).all()
    # Negative net requests can retain gas while the uphill load persists.
    assert (uphill_gas[100:200] != GAS_INACTIVE).all()
    # A request beyond calibrated gas headroom still releases it.
    assert (uphill_gas[200:] == GAS_INACTIVE).all()
    assert all(gas == GAS_INACTIVE for _, gas, _ in unqualified[100:])
    assert all(gas == GAS_INACTIVE for _, gas, _ in excess[100:])

  def test_gas_command_matches_stock_bosch_lookup_across_speeds(self):
    """On level road, gas feedforward matches the stock Honda Bosch [0, 1600] lookup across speeds."""
    params = CarControllerParams(_car_params())
    for vego in (1.0, 8.0, 15.0, 22.0, 31.0):
      for accel in (0.10, 0.50, 1.00):
        with self.subTest(vego=vego, accel=accel):
          _, seen = _run(True, np.full(20, accel), pitch=0.0, vego=vego)
          gas = {command for _, command, _ in seen}
          expected = round(float(np.interp(accel, params.BOSCH_GAS_LOOKUP_BP, params.BOSCH_GAS_LOOKUP_V)))
          assert gas == {expected}

  def test_gas_response_is_bounded_and_bidirectional(self):
    """Response correction may reduce gas early without reshaping ACCEL_COMMAND."""
    accels = np.full(400, 0.50)
    under_rejects, under_response = _run(True, accels, pitch=0.0, vego=20.0, aegos=-0.20, target_gear=7)
    over_rejects, over_response = _run(True, accels, pitch=0.0, vego=20.0, aegos=1.20, target_gear=7)
    assert not under_rejects and not over_rejects
    under_gas = np.array([gas for _, gas, _ in under_response])
    over_gas = np.array([gas for _, gas, _ in over_response])
    assert (under_gas[:25] == under_gas[0]).all()
    assert over_gas[0] == under_gas[0]
    assert over_gas[1] < over_gas[0]
    active_over_gas = over_gas[over_gas != GAS_INACTIVE]
    assert ((0 <= active_over_gas) & (active_over_gas <= under_gas[0])).all()
    assert over_gas[-1] == GAS_INACTIVE
    assert (under_gas[0] - over_gas[:25]).max() > 100
    assert (abs(np.diff(over_gas[:25])) <= 10).all()
    assert under_gas[-1] - under_gas[0] > 100
    assert under_gas.max() <= GAS_MAX
    assert (abs(np.diff(under_gas)) <= 10).all()
    assert all(accel == 50 and not (gas > GAS_INACTIVE and brake) for accel, gas, brake in under_response + over_response)

  def test_unidentified_windfactor_is_not_production_state(self):
    """Keep unidentified drag learning offline until it has an attributable command benefit."""
    CP = _car_params()
    controller = interfaces[PLATFORM](CP.copy()).CC
    for attribute in ("windfactor", "windfactor_before_brake", "windfactor_before_gasmax"):
      assert not hasattr(controller, attribute), f"dead production learner state remains: {attribute}"

  def test_low_speed_nonpositive_request_never_selects_gas(self):
    """A lead-stop request may relax above -0.20 but must keep brake authority below 5 m/s."""
    for vego in (0.0, 1.0, 4.99):
      with self.subTest(vego=vego):
        accels = np.array([-0.21] * 20 + [-0.18] * 20 + [0.0] * 20 + [0.10] * 20)
        rejects, seen = _run(True, accels, pitch=0.0, vego=vego)
        assert not rejects
        for accel, gas, brake_request in seen[:30]:
          assert accel <= 0
          assert gas == GAS_INACTIVE, "non-positive low-speed request selected gas"
          assert brake_request == 1, "non-positive low-speed request released brake"
        for accel, gas, brake_request in seen[-10:]:
          assert accel == 10
          assert gas != GAS_INACTIVE, "positive low-speed start request did not select gas"
          assert brake_request == 0, "positive low-speed start request left brake active"

  def test_creep_brake_calibration_does_not_accumulate_response_error(self):
    """A held request remains fixed even when the measured acceleration changes."""
    accels = np.array([-0.21] * 30 + [-0.17] * 50)
    aegos = np.array([-0.21] * 10 + [0.5] * 70)
    rejects, seen = _run(True, accels, pitch=0.0, vego=1.0, aegos=aegos)
    assert not rejects
    commands = np.array([accel for accel, _, _ in seen])
    np.testing.assert_array_equal(commands[:15], np.full(15, -46))
    np.testing.assert_array_equal(commands[15:], np.full(25, -42))

  def test_low_speed_positive_reengagement_has_no_stale_brake(self):
    """An inactive interval must not leave stale braking on positive re-engagement."""
    active = np.array([True] * 60 + [False] * 20 + [True] * 20)
    accels = np.array([-0.21] * 60 + [0.0] * 20 + [0.1] * 20)
    aegos = np.array([0.5] * 60 + [2.0] * 20 + [0.0] * 20)
    rejects, seen = _run(active, accels, pitch=0.0, vego=1.0, aegos=aegos)
    assert not rejects
    reengaged = seen[-10:]
    assert {accel for accel, _, _ in reengaged} == {10}
    assert all(gas != GAS_INACTIVE and brake == 0 for _, gas, brake in reengaged)

  def test_reengagement_does_not_inherit_an_unissued_brake_request(self):
    for inactive_frames in (1, 2):
      for speed in (4.999, 5.0):
        for request in (-.5, -.2, -.1, 0., .1):
          with self.subTest(inactive_frames=inactive_frames, speed=speed, request=request):
            active = [False] * inactive_frames + [True] * 4
            speeds = [4.999] * inactive_frames + [speed] * 4
            requests = [0.] * inactive_frames + [request] * 4
            rejects, seen = _run(active, requests, pitch=0., vego=speeds)
            assert not rejects
            self.assertEqual(seen[0], (0, GAS_INACTIVE, 0))
            expected_brake = request <= 0. if speed < 5. else request < -.3
            expected_gas = request > 0.
            for accel, gas, brake in seen[1:]:
              self.assertEqual(accel, round(request * 100))
              self.assertEqual(brake, expected_brake)
              self.assertEqual(gas != GAS_INACTIVE, expected_gas)

  def test_alpha_long_available(self):
    """The tune is unreachable if the platform cannot get openpilot longitudinal."""
    assert _car_params().openpilotLongitudinalControl

  def test_acc_control_within_safety_rails(self):
    """Every ACC_CONTROL frame from the active path passes the panda TX hook.

    Speed affects the Odyssey gas calibration; grade is intentionally diagnostic-only. Sweep both
    dimensions even though domain selection uses only the raw request and speed.
    """
    for pitch in [0.0, -0.05, -0.02, 0.02, 0.05]:
      for vego in [0.0, 3.0, 8.0, 20.0, 31.0]:
        with self.subTest(pitch=pitch, vego=vego):
          rejects, seen = _run(True, ACCEL_SWEEP, pitch, vego)
          assert len(seen) > 100, f"active path emitted almost no ACC_CONTROL ({len(seen)} frames)"
          assert not rejects, f"panda would DROP {len(rejects)} frame(s), e.g. {rejects[:3]}"

          accels = [a for a, _, _ in seen]
          gases = [g for _, g, _ in seen]
          brake_requests = [br for _, _, br in seen]
          assert min(accels) >= ACCEL_MIN_COUNTS, f"ACCEL_COMMAND {min(accels)} under {ACCEL_MIN_COUNTS}"
          assert max(accels) <= ACCEL_MAX_COUNTS, f"ACCEL_COMMAND {max(accels)} over {ACCEL_MAX_COUNTS}"
          assert min(gases) >= GAS_INACTIVE, f"GAS_COMMAND {min(gases)} under {GAS_INACTIVE}"
          assert max(gases) <= GAS_MAX, f"GAS_COMMAND {max(gases)} over {GAS_MAX}"
          assert any(brake_requests), "sweep never exercised BRAKE_REQUEST; its decoder may be wrong"
          assert not any(br and gas != GAS_INACTIVE for (_, gas, br) in seen), \
            "GAS_COMMAND and BRAKE_REQUEST were active together"

  def test_sweep_actually_reaches_both_rails(self):
    """Guards the test itself: if the sweep stopped exercising the clip, the check above is vacuous."""
    _, seen = _run(True, ACCEL_SWEEP, 0.0, 20.0)
    accels = [a for a, _, _ in seen]
    assert min(accels) == ACCEL_MIN_COUNTS, f"sweep never hit the lower rail (min {min(accels)})"
    assert max(accels) == ACCEL_MAX_COUNTS, f"sweep never hit the upper rail (max {max(accels)})"
    self.assertAlmostEqual(CarControllerParams.BOSCH_ACCEL_MIN * 100, ACCEL_MIN_COUNTS, delta=1,
                           msg="BOSCH_ACCEL_MIN no longer matches the safety limit this test asserts")

  def test_inactive_path_commands_nothing(self):
    """longActive=False must park the wire: accel 0, gas at the inactive constant.

    This is the coverage upstream's tx test already has - kept so a regression that leaks command
    into the disengaged path is caught here rather than on the road.
    """
    rejects, seen = _run(False, ACCEL_SWEEP, -0.05, 20.0)
    assert not rejects
    assert len(seen) > 100
    assert {a for a, _, _ in seen} == {0}, "ACCEL_COMMAND nonzero while longActive=False"
    assert {g for _, g, _ in seen} == {GAS_INACTIVE}, "GAS_COMMAND live while longActive=False"
    assert {br for _, _, br in seen} == {0}, "BRAKE_REQUEST live while longActive=False"

  def test_positive_reengagement_has_no_stale_brake_command(self):
    """Manual acceleration while disengaged must not affect the re-engagement command.

    This preserves the observable route-34 regression guard after removing the stateful domain
    latch and supplemental integrator that caused it.
    """
    active = np.array([True] * 20 + [False] * 200 + [True] * 10)
    accels = np.array([-0.5] * 20 + [0.0] * 200 + [0.1] * 10)
    aegos = np.array([0.0] * 20 + [2.0] * 200 + [0.0] * 10)

    rejects, seen = _run(active, accels, pitch=0.0, vego=20.0, aegos=aegos)
    assert not rejects
    accel, gas, brake_request = seen[-1]
    assert accel == 10, f"stale braking leaked into re-engagement: ACCEL_COMMAND={accel}"
    assert gas != GAS_INACTIVE, "positive re-engagement request remained in the brake domain"
    assert brake_request == 0, "BRAKE_REQUEST remained latched across disengagement"

  def test_first_live_gas_is_not_artificially_delayed_after_brake_and_inactive(self):
    """A positive request must receive its calculated gas command on the first eligible frame."""
    scenarios = {
      "brake_to_gas": (
        np.ones(60, dtype=bool),
        np.array([-0.5] * 30 + [2.0] * 30),
      ),
      "inactive_to_active": (
        np.array([False] * 30 + [True] * 30),
        np.full(60, 2.0),
      ),
    }
    for name, (active, accels) in scenarios.items():
      with self.subTest(name=name):
        rejects, seen = _run(active, accels, pitch=0.0, vego=20.0)
        assert not rejects
        gases = np.array([gas for _, gas, _ in seen])
        handoffs = np.flatnonzero((gases[1:] > GAS_INACTIVE) & (gases[:-1] == GAS_INACTIVE)) + 1
        assert len(handoffs) == 1, f"expected one gas handoff, saw {len(handoffs)}: {gases.tolist()}"
        live = gases[handoffs[0]:]
        assert live[0] > 0, "positive request produced a non-positive first live GAS_COMMAND"
        assert abs(live[0] - np.median(live[-5:])) <= 10, \
          f"first live GAS_COMMAND {live[0]} was delayed below the settled command {np.median(live[-5:])}"

  def test_engaged_stop_releases_brake_for_positive_start(self):
    """A positive start request must immediately select gas after an engaged stop."""
    accels = np.array([-0.5] * 20 + [0.1] * 20)

    rejects, seen = _run(True, accels, pitch=0.0, vego=0.0)
    assert not rejects
    for accel, gas, brake_request in seen[-10:]:
      assert accel == 10, f"start ACCEL_COMMAND changed unexpectedly: {accel}"
      assert gas != GAS_INACTIVE, "positive low-speed start request left GAS_COMMAND inactive"
      assert brake_request == 0, "BRAKE_REQUEST remained latched against a positive start request"

  def test_odyssey_expands_range_without_changing_count_gain_or_slew(self):
    """The Odyssey restores 3840 range with physical-equivalent seed parameters and count slew."""
    CP = _car_params()
    params = CarControllerParams(CP)
    self.assertEqual(params.STEER_MAX, 3840)
    self.assertEqual(params.STEER_DELTA_UP * params.STEER_MAX, 7680)
    self.assertEqual(params.STEER_DELTA_DOWN * params.STEER_MAX, 7680)
    self.assertAlmostEqual(CP.lateralTuning.torque.latAccelFactor, 1.05, places=6)
    self.assertAlmostEqual(CP.lateralTuning.torque.friction, .12, places=6)
    self.assertAlmostEqual(CP.maxLateralAccel, .9, places=6)
    self.assertAlmostEqual(CP.steerActuatorDelay, 0.15)

  def test_launch_shortfall_feedback_uses_bosch_gas_max_within_safety_rails(self):
    """Launch shortfall drives GAS_COMMAND above 1600 up to BOSCH_GAS_MAX (2000) without safety rejects."""
    accels = np.full(150, 2.0)
    rejects, seen = _run(True, accels, pitch=0.0, vego=2.5, aegos=1.1, target_gear=1)
    assert not rejects
    gases = [gas for _, gas, brake_request in seen if brake_request == 0]
    assert max(gases) > 1600
    assert max(gases) <= GAS_MAX
