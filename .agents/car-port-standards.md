# Honda car-port and safety guidance

This is the repository-owned guidance for edits under `opendbc_repo/opendbc/car/` and the Honda
panda-safety layer. Keep route IDs, measurements, and experiment history in Proton Drive's
`evidence/tune-evidence.md`; this file describes the current invariants only.

## Keep the upstream boundaries

- `values.py` owns platform declarations, buses, flags, static limits, and controller parameters.
- `carstate.py` parses incoming CAN into normalized vehicle state.
- `carcontroller.py` owns control state and outgoing actuation decisions.
- `hondacan.py` remains a thin DBC-backed message builder.
- `interface.py` owns high-level capabilities, tuning, limits, and delays.

Do not move behavior between these layers just to shorten a diff. Review the active DBC and panda
safety hook before quoting a signal scale or limit; an outgoing message must remain inside the
active safety rails.

## Honda Bosch longitudinal facts

- `ACC_CONTROL.ACCEL_COMMAND` is the acceleration request in m/s².
- `GAS_COMMAND` is opaque/unitless. Do not infer acceleration or torque linearity from its raw value.
- Received `KINEMATICS.LONG_ACCEL` has unqualified scale and reference frame on this Odyssey.
  Keep it diagnostic until qualified; it is not interchangeable with net `aEgo`.
- Keep gas and brake response calibration separate; gas feedback belongs in `GAS_COMMAND`.
  Do not stack a generic OpenPilot PID across both domains or use CAN shaping to hide an
  upstream planner/controller mismatch. Native gas acceleration-loop behavior is unverified.
- Native gas acceleration-loop behavior is unverified, and road benefit for the Odyssey calibration
  trials below remains unmeasured. Offline replay proves command shape on frozen inputs, not
  closed-loop ECU acceptance or road benefit.
- Read `values.py`, `hondacan.py`, the DBC, and `safety/modes/honda.h` together before changing a
  rail or signal. Numeric command fidelity is incomplete if the active domain bits disagree.
- Standard upstream Honda Bosch safety limits apply (`[0, 2000]` gas, `[-3.5, 2.0]` m/s² accel,
  `ODYSSEY_LONG` retired).

### Longitudinal domain selection

- The controller chooses mutually exclusive gas and brake domains from the raw request:
  - **Low speed (< 5 m/s):** non-positive requests select brake; dedicated stopping authority
    remains below 5 m/s.
  - **Road speed (5–35 m/s):** fallback brake entry is `-0.30` m/s². Above Honda's raw `-0.20` m/s²
    split, ordinary active-gas continuity continues using the stock `BOSCH_GAS_LOOKUP_V = [0, 1600]`
    feedforward map (instance-scoped on Odyssey), while `OdysseyGasResponse` closed-loop feedback
    headroom and output clip use Honda Bosch safety's `BOSCH_GAS_MAX = 2000` ceiling, without adding
    a gasfactor, windfactor, low-speed PID, negative gas bridge, low-speed gas trim, uphill gas cap,
    or onset shaper.
- **Response-qualified gas entry and continuity:**
  - From settled coast or a held, physically inactive brake domain (new brake selection settles over
    the existing response-delay interval before inactive feedback qualifies), both the same-gear
    coast forecast and measured `aEgo` must fall below a negative request by the response margin
    before entering gas, qualified by fresh valid CAN, received gear, and braking state.
  - Below the raw gas split, an already-active gas domain retains calibrated feedforward or a
    positive response correction while fresh, pedal-free state stays within the response margin.
    Positive mapped gas may also continue while mature same-drivetrain feedback supports a bounded
    gas reduction (explicit exhausted-gas coast release retains priority), requiring fresh received
    drivetrain state, active PID control, idle brake feedback, and 5–35 m/s.
  - Gas remains available at the map floor while passive deceleration requires assistance. Once
    issued and reported gas stay at zero through the response window, a prior coast forecast closer
    to the request than both current and filtered gas response restores ordinary coast/brake
    selection (shared delayed history and calibration in Standard and ECON).
  - During active gas control, a qualified coast forecast below the negative request retains gas
    through transient measured excess acceleration; sustained excess in the delayed-response
    observer or a request beyond coast restores fallback selection.
- **Response-qualified brake entry, hold, and release:**
  - Observed coast with a prior coast forecast and measured acceleration above the request
    (including nonnegative requests) selects mutually exclusive braking when fresh valid CAN
    confirms inactive gas and braking, without waiting for the coast learner to settle.
  - Excess road-speed braking may release early when fresh active brake feedback (`COMPUTER_BRAKING`
    or finite `USER_BRAKE` above one DBC step) and a same-gear coast forecast show coast supplies
    the negative request (`passive_accel <= request`) with both current and filtered excess
    deceleration; settled same-gear handoffs retain the full response margin as post-release
    hysteresis against forecast drift and measured shortfall, and retain the filtered brake-response
    error (`odyssey_brake_response_error`) during post-brake coast so a transient single-frame
    release rebound does not immediately re-enter braking while filtered deceleration still exceeds
    the request and the coast forecast remains within margin (stronger requests, sustained shortfall
    once filtered error drops `<= 0`, gear changes, pedal presses, invalid/stale CAN, and accepted
    mode changes still restore braking or clear the filter immediately).
  - At 5–35 m/s in PID control with qualified CAN and pose, an active brake remains available
    through zero and positive net-acceleration requests below the learned coast acceleration and
    releases when the request reaches that forecast (preserving raw `ACCEL_COMMAND`). A settled hold
    also yields to a positive-request acceleration shortfall when both current and filtered errors
    exceed the response margin; brake-response filtering shares the gas-response error time constant
    and clears on ineligibility, gear changes, and accepted factory mode changes without updating the
    held forecast from controlled response.
  - New gas entry at 5–35 m/s in PID control waits in coast while fresh computer-braking or positive
    `USER_BRAKE` feedback remains active, releasing `BRAKE_REQUEST` immediately with raw
    `ACCEL_COMMAND` and no fixed delay, while preserving settled brake history so early release does
    not discard an established handoff.
- **Creep-speed brake calibration:** below 2 m/s in active control with neither pedal pressed,
  adds at most `0.25` m/s² of request-sensitive deceleration, tapering to zero at `0` and `-0.80` m/s²,
  continuous across control-state transitions without accumulating error or retaining released requests.

### Gas feedforward and response feedback

- Odyssey grade compensation adjusts `gas_accel` linearly (`accel + 0.8 * g * sin(pitch)`, floored
  at `BOSCH_GAS_LOOKUP_BP[0]`) using filtered pitch continuously across zero-pitch crossings (without
  a raw/filtered sign gate; invalid pose clears the filter) before applying the stock `[0, 1600]` gas
  lookup, while leaving `ACCEL_COMMAND` raw. (At road speed, brake-domain `ACCEL_COMMAND` also
  preserves the bounded raw request.)
- After 0.5 s of continuous active gas, the response observer compares the earlier `carControl`
  request with measured `aEgo` within the same received target gear and transmission-activity byte
  and applies a bounded, slewed correction to `GAS_COMMAND` only:
  - Drivetrain changes (received target gear or activity byte) clear delayed history; missing, stale,
    or invalid gear/brake state disables feedback while preserving the feedforward map.
  - During warmup, issued correction stays within mapped headroom; reverse error withdraws an
    issued correction proportionally, and current excess can reduce gas before the delayed observer
    is ready (new positive feedback waits for the observer).
  - Gas feedback requires released received brakes (launch gas remains available during Honda brake
    holds). Falling grade restarts feedback with a positive learned offset while retaining feedback
    already reducing gas; with zero offset, grade changes alone do not restart the observer.
  - Filtered delayed error is limited to the sign and magnitude of the latest acceleration error.
    Qualified feedback retains a bounded integral offset at zero error and withdraws added gas
    during agreed excess beyond the response margin without discarding the learned offset or
    changing output slew.
  - Valid active coast with idle received brakes and an unchanged drivetrain pauses sampling and
    retains only a learned gas reduction for positive-request reentry (using existing warmup,
    reverse-error, headroom, and slew rules); positive offsets are not retained through coast.
  - On accepted factory ECON mode switches, `reset_for_mode_change` clears gas-response history
    while slewing smoothly from the previously issued non-paused wire correction via
    `slewing_from_previous_mode`, preventing cross-mode bias without step discontinuities.
  - Output uses calibrated headroom up to `BOSCH_GAS_MAX = 2000` (including during high-demand launches);
    warmup reconstructs the integral offset after accounting for current proportional reduction.
  - Positive-request active gas remains feedback-eligible when downhill grade compensation clamps
    feedforward to `BOSCH_GAS_LOOKUP_BP[0]`, keeping gas feedback active and slewing within
    `[0, BOSCH_GAS_MAX]` instead of resetting on the map-floor boundary.

### Passive coast learning and downhill release

- Learns passive acceleration only from previously issued, settled, pedal-free coast or a settled
  negative-request brake selection with inactive actuators in the same target gear and
  transmission-activity byte (`TRANS_SHIFT_ACTIVITY`) with valid CAN and fresh received gear, gas,
  and braking state, using five settled 100 ms samples for initial acquisition and a nine-sample
  100 ms median for established estimates (new coast or a gear/shift-activity change starts a fresh
  sample buffer while keeping a learned same-gear forecast available).
- Learning and prediction share live calibrated pitch as their gravity reference (gas feedforward
  and response feedback keep their separate filtered pitch). All coast observations require
  `USER_BRAKE` within one DBC quantization step of zero (qualified by the shared VSA reception
  timestamp), including after brake release.
- At 8–35 m/s, qualified pedal-free manual coast with idle gas/braking and zero-step brake
  pressure can initialize the same learner before engagement.
- Observation pauses (including an unavailable forward gear during native idle stop) clear partial
  samples and retain completed per-gear estimates. Nonfinite inputs, unreliable reception, and
  accepted factory mode changes clear the model.
- Selects or retains coast when measured and learned passive acceleration exceed the request
  (including positive requests) with agreeing downhill pitch signs and fresh valid state; gas
  resumes when measured or predicted coast no longer supplies the request.
- At any grade, an already-active gas domain can release to coast after the delayed observer and
  current response both show excess beyond the response margin with zero encoded gas command and
  fresh idle gas/brake feedback, remaining in coast while excess persists (tolerating small dips
  while the prior forecast supplies the request) until a larger shortfall or stronger request
  restores gas.

### Fixed steering trial

- Uses `3840` steering counts, seed `latAccelFactor 1.05`, `friction 0.12`, `maxLateralAccel 0.9`,
  `steerActuatorDelay 0.15`, and the ordinary `7680` CAN counts/s limiter (`STEER_DELTA = 2`) in both
  stock ACC and Alpha Long (restored after controlled same-road `2560` vs `3840` comparison while
  preserving `BOSCH_GAS_MAX = 2000`; `carOutput` reports emitted counts normalized by the active range;
  inactive output is zero).
- The torque learner retains its stock physical sample range and fit metric, publishing points and
  fitted parameters in the active normalization. Its Odyssey cache version rejects incompatible prior
  fits; cache identity includes the seed configuration and Honda's steering route so incompatible
  or unassociated caches are discarded.

## Steering-authority assessment

The historical upstream note documents stock Odyssey MMR LKA commands up to 2560 and
RDM commands up to 3840. It reports a small, nonlinear motor-torque increase above 2560 and
one-sided brake drag during RDM; it does not identify the axle. Native factory traffic also
contains 3840-count requests with idle reported brake feedback. Braking is not a prerequisite
for the steering request, and the fixed steering range must remain independent of brake state.
The available global feedback cannot exclude unreported individual-wheel braking. Quantify this
vehicle's delivered steering response and tracking benefit separately; the commented-out
nonlinear lookup is not a validated calibration. See the [original note](https://github.com/commaai/opendbc/blob/5ead387a0c1ee238d33dc29ff304044ea7e0d383/opendbc/car/honda/interface.py#L185).

On this Odyssey, `STEER_MOTOR_TORQUE.MOTOR_TORQUE` changes during manual steering with
LKA inactive. Its raw report is not a qualified measurement of isolated LKA torque.

`validate_log.py` automatically saves native Odyssey Alpha Long steering reports under private
`evidence/steering-authority/`. Compare explicit recorded configurations with
`.venv/bin/python .agents/compare_lateral_response.py CANDIDATE.json --baseline STOCK.json --output COMPARISON.json`.
Use exact parent/child groups separately. Reports retain body yaw response and its uncertainty,
controller tracking, driver history, lane changes, command/output agreement, exclusions and later
faults/overrides. Matching uses unique turn donors, with window, driver and tolerance sensitivities.
The reports are observations for review; no overlap means inconclusive, not equal authority.

A torque decision needs repeatable stock-cap undertracking and a source-qualified comparison that
improves physical tracking without unacceptable ordinary-turn, fault or override regression.
Use fixed configurations for an attributable ceiling comparison; the historical feedback-gated
boost changes authority in response to error and cannot establish that effect from pre/post recovery.
Qualify normalization, live learning and actual command delivery separately before interpreting it.
No additional runtime logging or automatic torque adjustment is required.

## Attribute before changing

Trace longitudinal behavior as:

`longitudinalPlan` → `carControl.actuators.accel` → `ACCEL_COMMAND` plus `GAS_COMMAND`/`BRAKE_REQUEST`
→ Honda ECU → vehicle response.

For lateral behavior, trace the upstream lateral plan/controller → `carControl` steering → Honda
steering CAN → ECU → vehicle response. Change the layer where the first repeatable divergence
appears; do not retune a faithful wire command without a separate actuator-response symptom.

Use that trace as the ownership decision, not merely as a list of signals:

- Wrong upstream request: investigate the OpenPilot planner, model, or controller.
- Correct request but wrong `carControl`: investigate `longcontrol` or lateral control.
- Correct `carControl` but wrong CAN value or domain: investigate the Honda port, DBC, or safety
  boundary.
- Correct command and domain but wrong response: investigate Honda ECU/actuator behavior and preserve
  the OpenPilot command shape.

OpenPilot runtime fixes are in scope under `AGENTS.md` when the first divergence belongs there;
implement them there instead of adding Honda compensation. In the port, prefer reliable live or
learned vehicle state over fixed tuning when it directly represents the controlled behavior. Keep
constraints and fallbacks where needed, and do not add a learner solely to remove a constant.

Compare each native ACC transmit with the `carControl` sampled before its paired `carState`
publication. A newer request on the shared analysis grid can legitimately precede the next
50 Hz command. Historical translation models retain every controller call, including steering-only
calls, so their filter history matches the source. Keep physical-response measurements separate.

A large `aEgo` or lateral-response residual alone does not identify a port bug. Align response timing,
separate domains and authority states, and condition on the relevant speed, request, grade, gear,
lead, and driver-input exposure before changing Honda code.

Replay validates command shape on frozen inputs only. It does not establish closed-loop timing,
ride quality, lead selection, or stop behavior. Use focused mutation-tested checks, then controlled
and ordinary-road evidence with comparable command, speed, domain, authority, and terrain exposure.

## Required checks for a port change

1. Inspect the diff against the OpenPilot-pinned `opendbc` commit and keep production comments
   focused on invariants.
2. Run `lefthook run pre-commit`, the focused Odyssey rail/lifecycle tests, and `opendbc_repo/test.sh`
   as appropriate to the touched layer. Safety changes also require the complete safety suite and
   MISRA-compatible C checks.
3. For actuation changes, run replay for command shape and record the ordinary-road or controlled
   evidence separately. A clean validator result is software evidence, not a ride-quality claim.
4. Publish the nested `opendbc_repo` commit before the parent gitlink, verify exact remote SHAs and
   clean trees, and only then deploy through the guarded task.

Project guidance and agent tooling live in `AGENTS.md` and `.agents/`.
