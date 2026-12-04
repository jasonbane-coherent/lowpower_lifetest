# C-Series Laser Controller

## Pseudo Code Outline

**Document status:** Reviewed firmware-behavior handoff baseline  
**Purpose:** Organize the Arduino UNO R3 sketch into understandable sections before Arduino code is written.  
**Current phase:** Initial main sketch and EEPROM initializer implemented and compile-checked; controller-only verification remains pending. Powered-laser use remains blocked by the documented hardware-validation gates.

This document uses plain-language pseudocode rather than Arduino syntax. The [Project Charter & Requirements](Project%20Charter%20%26%20Requirements.md) remains the primary source for required behavior. [Wiring Setup](Wiring%20Setup.md) and [Hardware & Setup](Hardware%20%26%20Setup.md) define the provisional hardware interface and its required validation.

This outline is not an authorization to connect or operate a laser.

## How We Will Use This Document

All numbered sections have been reviewed. The next task may translate this outline into Arduino code while preserving the confirmed behavior and clearly labeling user-configurable values and hardware-validation dependencies.

## Overall Sketch Map

~~~text
USER-EDITABLE SETTINGS
        |
        v
SETUP AND SAFE STARTUP
        |
        v
REPEATING MAIN LOOP
    -> Read inputs
    -> Validate inputs and detect faults
    -> Determine permission to operate
    -> Select active mode
    -> Calculate laser and fan requests
    -> Apply safety override
    -> Update outputs, indicators, and records
        |
        +---- repeat continuously
~~~

The safety override has final authority over every normal operating command.

## Section Review Tracker

| Section | Subject | Status |
|---:|---|---|
| 1 | User-editable settings | Reviewed 2026-08-18 |
| 2 | Pin and hardware definitions | Reviewed 2026-08-18 |
| 3 | Stored data and working variables | Reviewed 2026-08-18 |
| 4 | Setup and safe startup | Reviewed 2026-08-18 |
| 5 | Main loop and decision priority | Reviewed 2026-08-18 |
| 6 | Input reading and temperature measurement | Reviewed 2026-08-18 |
| 7 | Input validation and fault handling | Reviewed 2026-08-18 |
| 8 | Enable Switch and permission to operate | Reviewed 2026-08-18 |
| 9 | Mode selection and transitions | Reviewed 2026-08-18 |
| 10 | Steady-State Mode | Reviewed 2026-08-18 |
| 11 | Power Cycling Mode | Reviewed 2026-08-18 |
| 12 | Measurement Mode | Reviewed 2026-08-18 |
| 13 | Modulation generation | Reviewed 2026-08-19 |
| 14 | Fan control and PID | Reviewed 2026-08-19 |
| 15 | Outputs and indicators | Reviewed 2026-08-19 |
| 16 | Serial monitoring and CSV logging | Reviewed 2026-08-19 |
| 17 | EEPROM, counters, and reset records | Reviewed 2026-08-19 |
| 18 | Timing, helper functions, and watchdog | Reviewed 2026-08-19 |
| 19 | Verification strategy | Reviewed 2026-08-19 |

## 1. User-Editable Settings

Purpose: Keep normal life-test configuration near the top of the sketch.

~~~text
SELECT LT Mode:
    Steady-State Mode OR Power Cycling Mode

SELECT temperature source:
    laser PWM OR external thermistor

DEFINE two global LT Mode modulation profiles:
    selected by Mod Switch in either LT Mode
    each profile type = CW, PRF-and-duty-cycle, OR PRF-and-pulse-width
    CW = hold Modulation HIGH continuously

DEFINE independent Measurement Mode modulation profile:
    not selected by Mod Switch

DEFINE separate temperature-control settings:
    Steady-State Mode setpoint
    Measurement Mode setpoint
    Power Cycling Mode upper and lower thresholds

DEFINE common settings:
    sensor-valid temperature range
    warning and high-high shutdown thresholds
    PID and reporting timing

VALIDATE all settings:
    at power-up
    and before each new Enable Switch run
    require every setpoint/threshold inside the selected sensor-valid range
    require active PID setpoints below warning
    require lower < upper < warning < high-high < sensor-valid maximum
    require a positive warning-release margin with a valid release temperature
    require finite PID values and valid output/timing limits
    require every pulsed profile to have positive PRF and 0 < ON time < period
    require requested modulation timing to be achievable by Timer1
~~~

Confirmed decisions:

- The LT Mode and temperature source are editable only in the sketch, never through Serial.
- The two Mod Switch profiles are shared by Steady-State Mode and Power Cycling Mode. A selection change takes effect immediately while either Steady-State Mode or a Power Cycling Mode Heating phase is active.
- Measurement Mode has its own independent modulation profile.
- Power Cycling Heating is the only state that deliberately holds the fans continuously OFF outside a PID loop. PID control may still command OFF portions while maintaining a setpoint.
- Temperature limits are common to both temperature sources; individual mode setpoints and Power Cycling thresholds remain separately editable.
- An invalid setting creates a blocking Configuration Fault. The controller prints the error immediately, remains in the safe state, and requires a corrected sketch upload.
- At each valid Enable Switch run start, print a labeled configuration summary.

Sketch Writing inputs: choose clear constant names and units; validate all finite values, temperature ordering, modulation feasibility, PID limits, and timing intervals; print the complete resolved configuration at each run start.

## 2. Pin and Hardware Definitions

Purpose: Give every physical connection one clear name and define its safe state.

~~~text
DEFINE input pins:
    D2 = PWM temperature
    D3 = Enable Switch
    D4 = Measurement Mode switch
    D5 = Mod Switch
    A0 = external thermistor
    A1 = Laser OK
    A2 = Temperature OK
    A4 = Voltage OK

DEFINE output pins:
    D6 = fan SSR command
    D7 = Control Enable
    D9 = Modulation
    D8 = ENABLE ACTIVE indicator
    D10 = LASER OK indicator
    D11 = FAULT indicator

CONFIGURE D3, D4, and D5 as INPUT_PULLUP:
    HIGH = switch open or OFF
    LOW = switch closed to Arduino GND or ON

DEFINE output polarity:
    D6 HIGH = fans wide open
    D6 LOW = fans OFF
    D7 LOW = Control Enable OFF
    D9 LOW = Modulation OFF
    D8, D10, D11 HIGH = respective indicator illuminated

RESERVE:
    D0 and D1 for USB Serial communication
    D2 interrupt timing for PWM temperature
    Timer1 and D9 for Modulation
    D13 for development only, never as a safety indicator
~~~

Confirmed decisions:

- The assignments are specific to the Arduino UNO R3 and match Wiring Setup.
- The USB port uses the UNO's onboard USB interface, which communicates with the microcontroller through D0/D1. No separate project wiring is needed for normal Serial monitoring.
- D6 HIGH drives the SSR input and commands 48 V power to the fans.
- The indicators retain their documented meanings: ENABLE ACTIVE, LASER OK, and FAULT.
- Pin names and intended logic are fixed for pseudocode purposes, but the direct RJ45 interface, Arduino power path, SSR input current, and grounding arrangement still require bench validation.

Implementation/verification notes: earliest reset behavior, output initialization order, and results of the required bench measurements.

## 3. Stored Data and Working Variables

Purpose: Identify which information exists only while powered and which is retained across power loss.

~~~text
KEEP in working memory:
    current inputs, temperature, and validity
    active mode, controller state, and Power Cycling phase
    requested and commanded outputs
    timing markers, PID values, and fault information

PERSIST in a versioned, rotating EEPROM record:
    Power Cycling cycle count
    Steady-State Operating Hours
    Power Cycling Heat-Up time
    Power Cycling Cooldown time
    Measurement Mode Operating Hours

DO NOT persist:
    prior fault or reset information
    active mode or Power Cycling phase
~~~

Confirmed decisions:

- Power Cycling cycle count increments only when the upper threshold is reached during Power Cycling Mode.
- Steady-State Operating Hours and Measurement Mode Operating Hours count wall-clock time only while the controller is actively commanding laser operation: Control Enable ON and modulation enabled. Pulsed profiles count wall time, not duty-cycle-weighted optical ON time.
- Power Cycling Heat-Up time begins only when laser operation actually begins in Heating phase. Power Cycling Cooldown time begins when Cooling phase begins.
- Measurement Mode time is a separate total. While Measurement Mode overrides Power Cycling Mode, both Power Cycling phase timers pause and the prior phase is preserved.
- After an Arduino or laser power loss, the controller starts a fresh run safely and re-evaluates the present temperature; it does not resume the prior Power Cycling phase.
- Save the cycle count immediately at each qualifying upper-threshold arrival.
- Checkpoint the complete rotating EEPROM record every 5 minutes in every operating mode.
- Also commit the complete record on Enable Switch OFF, runtime-fault latching, Measurement Mode entry or exit, and each Power Cycling phase transition. A periodic checkpoint coinciding with an event uses one commit.
- Use the record sequence number as the lifetime EEPROM commit count for maintenance tracking. It never resets for a new life test; calendar operating hours alone do not include Power Cycling transition saves.
- A separate EEPROM-clear/initialize sketch will start a new life test with zeroed totals while retaining and incrementing the lifetime EEPROM commit count; it will not physically erase the EEPROM.

Implementation/verification notes: EEPROM record format, integrity check, rotating-slot count, commit-count reporting, and the clear-sketch procedure.

## 4. Setup and Safe Startup

Purpose: Initialize without allowing an unintended laser command.

~~~text
EARLIEST SOFTWARE actions after reset:
    disconnect Timer1 from D9
    preload D9 LOW and D7 LOW before configuring them as outputs
    preload D6 HIGH before configuring it as an output
    command Modulation OFF, Control Enable OFF, and fans wide open

THEN:
    configure remaining pins, Serial, timers, and indicators
    load and validate persistent data
    initialize temperature measurement, faults, and timing

REQUIRE Enable Switch OFF before accepting a later ON transition
ENTER POWER-UP SAFE
THEN ENTER WAITING FOR OFF-TO-ON

WHEN a valid Enable Switch OFF-to-ON transition occurs:
    ENTER CHECKING / NOT READY
    keep laser outputs OFF and fans wide open
    observe selected temperature validity, Laser OK, Temperature OK, and Voltage OK

    IF all required feedback is valid:
        assert Control Enable
        then assert Modulation immediately afterward
        begin the selected active mode

    IF any laser-status signal remains LOW before first successful start:
        remain CHECKING / NOT READY
        report the current status
        do not use a separate pre-ionization timer
~~~

Confirmed decisions:

- A controller reset never automatically starts the laser; it must observe the Enable Switch OFF and then a new OFF-to-ON transition.
- Pre-ionization is identified directly from Laser OK. LOW Laser OK while the laser has not yet successfully started is a non-latched not-ready condition.
- Before first successful laser operation, LOW Laser OK, Temperature OK, or Voltage OK holds the controller safely in CHECKING / NOT READY without a timeout.
- After successful laser operation begins, a qualifying loss of required laser status is a runtime fault and latches.
- During reset and the bootloader interval, the UNO output pins are initially high-impedance. Firmware must establish the software safe state at its earliest opportunity, but actual laser-command and fan behavior during that interval remains a hardware-validation gate.

Implementation/verification notes: initialize safe output latches before enabling output direction; bench-confirm reset, bootloader, and power-off behavior.

## 5. Main Loop and Decision Priority

Purpose: Define the order of repeated observation, event recording, decisions, and actions.

~~~text
REPEAT continuously:
    read inputs and update temperature

    IF the prior state was Power Cycling Heating
       AND selected temperature is valid
       AND temperature has reached the upper threshold:
        increment and immediately save cycle count
        change preserved Power Cycling phase to Cooling

    validate configuration when required
    detect runtime faults
    update Enable Switch permission

    APPLY priority:
        Configuration Fault or runtime fault
        Enable Switch OFF
        CHECKING / NOT READY
        Measurement Mode when its switch is ON
        configured LT Mode

    calculate requested modulation and fan behavior
    apply resulting output commands
    update indicators
    print scheduled status and save scheduled persistent data
~~~

Confirmed decisions:

- Safety and Enable Switch OFF have priority over normal mode commands and physical outputs.
- A valid Power Cycling upper-threshold arrival is recorded before a same-loop safety response or Measurement Mode override changes output behavior.
- A cycle count event requires a valid selected-temperature measurement and that the prior Power Cycling phase was Heating. Invalid temperature never creates a count event.
- If Measurement Mode is requested in the same loop as a qualifying upper-threshold arrival, the count increments and the preserved Power Cycling phase becomes Cooling; Measurement Mode then begins immediately. When Measurement Mode ends, Power Cycling resumes in Cooling phase.
- If Enable Switch OFF or a runtime fault is observed in the same loop as a qualifying upper-threshold arrival, the count increments if the temperature event is valid, then the safe outputs take priority.

Implementation/verification notes: implementation of threshold-crossing detection and the final reporting order.

## 6. Input Reading and Temperature Measurement

Purpose: Read physical inputs consistently without mistaking noise or a missing sensor for valid behavior.

~~~text
READ all front-panel switches:
    apply 50 ms debounce
    use only the selected temperature source for control and validity

READ Laser OK, Temperature OK, and Voltage OK

IF PWM temperature is selected:
    capture D2 pulse edges without blocking
    accept complete PWM cycles near the expected 100 Hz frequency
    require at least 3 valid cycles for a temperature update
    convert duty cycle directly to degrees C
    declare PWM invalid after 1 second without a valid cycle

IF thermistor is selected:
    average 16 ADC samples
    reject near-rail ADC values as possible open or short faults
    calculate resistance and B3950 temperature
    reject invalid resistance or conversion results

KEEP direct validated temperature:
    use for high-high shutdown
    use for Power Cycling thresholds with two consecutive qualifying updates

KEEP filtered temperature:
    use for PID fan control
    begin with exponential filter alpha = 0.20

KEEP raw values and measurement-health details for diagnostics
~~~

Confirmed decisions:

- Temperature source is selected only in the sketch. The unused source is ignored and cannot create a fault.
- Start with the proven 16-sample thermistor approach, then characterize and calibrate the thermistor installation against known temperatures.
- PWM validation starts with 100 Hz nominal frequency, an accepted 75–125 Hz range, at least 3 valid cycles, and a 1-second missing-signal timeout. These values remain subject to laser-interface bench verification.
- A 50 ms software debounce is used for all front-panel switches.
- Filtering is used for smooth PID fan response; it does not delay high-high shutdown.
- Power Cycling thresholds use direct validated temperature and require two consecutive qualifying updates before a transition or cycle count.

Implementation/verification notes: sensor characterization, calibration offsets, final sampling interval, and bench confirmation of PWM frequency and levels.

## 7. Input Validation and Fault Handling

Purpose: Distinguish a recoverable pre-start not-ready condition from a latched unsafe condition.

~~~text
IF selected source is external thermistor AND measurement is invalid:
    latch Temperature Sensor Fault immediately

IF selected source is laser PWM AND no valid PWM is available:
    IF laser operation has not yet begun:
        remain CHECKING / NOT READY
    ELSE:
        latch Temperature Sensor Fault

IF direct validated temperature >= high-high shutdown threshold:
    latch Overtemperature Fault immediately

IF direct validated temperature >= warning threshold
   AND below high-high shutdown:
    report temperature warning
    command fans wide open
    continue operation unless another fault occurs

BEFORE first successful laser operation:
    LOW Laser OK, Temperature OK, or Voltage OK
    = CHECKING / NOT READY, not latched

AFTER successful laser operation begins:
    LOW required Laser OK, Temperature OK, or Voltage OK
    = latched runtime fault

FOR every latched runtime fault:
    force Modulation OFF
    force Control Enable OFF
    force fans wide open
    stop accumulation of all operating-time totals
    report the specific fault immediately
    require Enable Switch OFF then ON for another attempt
~~~

Confirmed decisions:

- The temperature source must remain valid during active operation.
- High-high shutdown acts on one direct validated temperature reading; the two-reading confirmation remains only for ordinary Power Cycling thresholds.
- Warning temperature is not a shutdown: it reports a warning and forces full fan cooling.
- The controller provides its own latched safe response to an active-run laser-status loss even if the laser firmware also latches the underlying fault.
- Configuration Faults remain separate: they require a corrected sketch upload, not an Enable Switch cycle.

Implementation note: use one fault enum as the source for output inhibition, Serial event text/code, and the approved FAULT LED pattern. The first runtime cause latches.

## 8. Enable Switch and Permission to Operate

Purpose: Require deliberate operator action before laser commands are permitted.

~~~text
IF Enable Switch is OFF:
    revoke permission
    force Modulation OFF, Control Enable OFF, and fans wide open
    stop operating-time accumulation
    record that a stable OFF condition has been observed

IF there is a latched runtime fault AND stable Enable Switch OFF is observed:
    arm the fault-reset sequence
    remain safely inhibited

IF Enable Switch changes from OFF to ON:
    IF Configuration Fault is present:
        remain inhibited until corrected sketch is uploaded
    ELSE IF runtime-fault reset is armed:
        clear runtime-fault latch
        enter CHECKING / NOT READY
    ELSE:
        begin a new run in CHECKING / NOT READY

IF the LT Mode is Power Cycling Mode at a new run:
    re-evaluate present valid temperature
    IF temperature is at or above upper threshold:
        begin Cooling phase without adding a cycle
    ELSE:
        begin Heating phase

NEVER accept an Enable Switch already ON at controller power-up
~~~

Confirmed decisions:

- Enable Switch OFF is a normal safe shutdown, not a fault.
- After Enable Switch OFF, all Operating Hours, Heat-Up, Cooldown, and Measurement Mode timers stop accumulating.
- Runtime fault recovery requires a deliberate stable OFF observation followed by a new ON transition.
- A normal Enable Switch OFF-to-ON cycle begins a fresh Power Cycling run; it does not resume the previous phase.
- The Enable Switch is a software-controlled inhibit. Its effectiveness still depends on the validated Arduino, wiring, and command-interface behavior.

Implementation/verification notes: exact debounce implementation and bench confirmation of output response time.

## 9. Mode Selection and Transitions

Purpose: Select the correct behavior without mixing parameters from different modes.

~~~text
SET LT Mode from sketch configuration:
    Steady-State Mode OR Power Cycling Mode

IF Measurement Mode switch is ON:
    active mode = Measurement Mode
    ignore Mod Switch for output selection
ELSE:
    active mode = configured LT Mode
    apply current Mod Switch LT Mode profile

WHEN Measurement Mode begins:
    preserve current Power Cycling Heating or Cooling phase, if applicable
    begin Measurement Mode even when Power Cycling was Cooling
    use Measurement Mode modulation and fan settings

WHEN Measurement Mode ends:
    IF LT Mode is Steady-State Mode:
        resume immediately with current Mod Switch profile
    IF LT Mode is Power Cycling Mode:
        resume preserved Heating or Cooling phase
~~~

Confirmed decisions:

- Measurement Mode is an immediate physical override whenever its switch is ON and the Enable Switch permits operation.
- Measurement Mode ignores the Mod Switch completely for its output behavior.
- A Mod Switch change during Measurement Mode is retained as the next LT Mode selection but does not change Measurement Mode outputs.
- On Measurement Mode exit, Steady-State Mode uses the current Mod Switch position; Power Cycling Mode resumes the phase that was active when the override began.

Implementation note: reset PID accumulated state at Measurement Mode boundaries, and apply modulation-profile changes at a pulse boundary as defined in Sections 13 and 14.

## 10. Steady-State Mode

Purpose: Operate using the selected LT Mode modulation profile and common Steady-State temperature/fan behavior.

~~~text
IF Steady-State Mode is active and operation is permitted:
    select LT Mode profile 1 or profile 2 from Mod Switch
    request Control Enable ON
    request selected modulation profile

    use shared Steady-State settings:
        one Steady-State temperature setpoint
        one Steady-State fan behavior

    IF fan behavior is Wide Open:
        request fans wide open
    ELSE IF fan behavior is PID:
        run PID using Steady-State setpoint

IF warning-temperature full-fan override is active:
    command fans wide open
    WHEN temperature falls below the warning threshold by the configurable release margin:
        return fan control to the configured Steady-State behavior
~~~

Confirmed decisions:

- The Mod Switch changes modulation only; it does not change the Steady-State setpoint or fan behavior.
- The selected profile may change while Steady-State Mode is operating.
- Warning temperature temporarily overrides PID with fans wide open, then automatically releases after temperature falls below the warning threshold by the configurable release margin.

User configuration still required: final profile values, Steady-State setpoint, warning-release margin, and any desired setpoint tolerance.

## 11. Power Cycling Mode

Purpose: Alternate between laser heating and fan cooling while maintaining a traceable cycle count.

~~~text
VALIDATE configuration before a run:
    require lower threshold < upper threshold < warning threshold < high-high shutdown threshold

ON a new run:
    IF direct validated temperature is at or above upper threshold:
        enter Cooling phase without counting a cycle
    ELSE:
        enter Heating phase

IN Heating phase:
    Control Enable ON
    apply currently selected Mod Switch LT Mode profile
    fans OFF

    WHEN two consecutive direct validated temperature updates reach upper threshold:
        increment and immediately save cycle count once
        enter Cooling phase

IN Cooling phase:
    Modulation OFF
    Control Enable OFF
    fans wide open

    WHEN two consecutive direct validated temperature updates reach lower threshold:
        enter Heating phase immediately
~~~

Confirmed decisions:

- The configuration must enforce: lower threshold < upper threshold < warning threshold < high-high shutdown threshold.
- Because the upper threshold is below the warning threshold, normal Heating operation transitions to Cooling before a temperature warning can occur.
- Heating uses the selected Mod Switch LT Mode profile with fans OFF. Cooling uses Modulation OFF, Control Enable OFF, and fans wide open.
- A qualifying upper-threshold event increments and immediately saves one cycle. It requires valid selected-temperature feedback and a prior Heating phase; an initial temperature already above the upper threshold starts Cooling without counting.
- Both Power Cycling threshold decisions use two consecutive direct validated temperature updates. There is no settling delay at the lower-threshold transition.
- An unexpected temperature overshoot remains protected by the global warning and high-high responses.
- Measurement Mode preserves the current Heating or Cooling phase and pauses both Power Cycling time totals; when it exits, the preserved phase resumes.

## 12. Measurement Mode

Purpose: Temporarily apply a separate set of life-test conditions without changing the configured LT Mode.

~~~text
IF Measurement Mode is active and operation is permitted:
    ignore the Mod Switch LT Mode selection
    request Control Enable ON
    request Measurement Mode modulation profile

    IF configured for PID:
        immediately apply the Measurement Mode setpoint and PID fan response
    ELSE:
        command fans wide open

    IF temperature is above the Measurement Mode setpoint:
        apply the appropriate cooling response immediately; do not wait for settling

    accumulate Measurement Mode Operating Hours only while
        Control Enable is ON AND modulation is enabled

IF Measurement Mode switch turns OFF:
    return to LT Mode
    resume the current Mod Switch profile in Steady-State Mode,
    or the preserved Heating/Cooling phase in Power Cycling Mode
~~~

Confirmed decisions:

- Measurement Mode Operating Hours count wall-clock time only while Measurement Mode actively commands Control Enable ON and modulation enabled.
- Measurement Mode PID control uses its separate Measurement Mode temperature setpoint.
- Entering Measurement Mode applies its cooling response immediately, including when its temperature is already above its setpoint; there is no settling delay.
- Measurement Mode remains independent of the Mod Switch and continues to override the configured LT Mode while its switch is ON.

Implementation note: reset PID accumulated state before the Measurement Mode setpoint begins and again before the LT Mode setpoint resumes.

## 13. Modulation Generation

Purpose: Produce accurate CW or pulsed modulation without pausing the controller.

~~~text
VALIDATE requested profile against the achievable Arduino UNO Timer1 timing range:
    accept CW, PRF-and-duty, or PRF-and-pulse-width format
    derive the equivalent period and ON time for pulsed formats
    reject zero, negative, or physically impossible timing combinations
    do not impose a separate arbitrary modulation range in the sketch

IF CW and operation is permitted:
    hold Modulation HIGH continuously

IF pulsed and operation is permitted:
    generate pulses with hardware Timer1 on D9
    use the requested PRF and ON time

IF a requested LT Mode profile change occurs while modulating:
    retain the current pulse until its falling edge
    apply the new profile at that pulse boundary

WHEN starting laser operation:
    assert Control Enable first
    start the modulation output immediately afterward; add no deliberate delay

WHEN operation is revoked, disabled, or faulted:
    stop pulse generation and deassert Control Enable in the same control update
    add no deliberate shutdown delay
~~~

Confirmed decisions:

- The controller should support any valid CW, PRF-and-duty, or PRF-and-pulse-width combination achievable by the UNO Timer1 implementation; the example 1.5 kHz / 350 microsecond pulse is representative, not a limit.
- A live modulation-profile change waits only for the currently HIGH pulse to end, then applies at the next pulse boundary. A change made while the output is already LOW can take effect immediately.
- Startup has no deliberate delay between asserting Control Enable and starting modulation; Control Enable is simply written first.
- Shutdown has no deliberate delay: modulation is stopped and Control Enable is deasserted in the same control update.
- Final achievable limits and waveform accuracy require bench verification with an oscilloscope at representative operating points.

Implementation/verification notes: Timer1 register strategy, exact achievable timing limits, rounding, and oscilloscope verification.

## 14. Fan Control and PID

Purpose: Convert the active mode's cooling request into an SSR command.

~~~text
IF safe state, fault, Enable Switch OFF, or temperature warning:
    fans wide open
ELSE IF Power Cycling phase is Heating:
    hold fans OFF outside PID control
ELSE IF active mode requests Wide Open:
    fans wide open
ELSE:
    compare filtered temperature with the active mode's setpoint
    update PID at scheduled interval
    limit PID output from 0% to 100%
    allow a 0% PID result to hold fans OFF
    convert output into time-proportioned SSR command
    use configurable SSR window; initialize to 20 seconds

IF warning full-fan override is active:
    keep fans wide open
    release only after temperature falls below warning threshold
        by a configurable release margin

WHEN entering or leaving Measurement Mode:
    reset PID accumulated state before using the new active setpoint
~~~

Confirmed decisions:

- PID control may command 0% fan power while maintaining a setpoint. This differs from Power Cycling Heating, which deliberately holds the fans OFF outside any PID loop.
- The warning release margin is configurable and will be tuned after observing thermal behavior.
- Entering or leaving Measurement Mode resets PID accumulated state so the prior mode's correction does not carry over.
- The initial SSR time-proportioning window is 20 seconds, based on the known-working sketch. It remains a user-editable value for future characterization.
- Preserve the known-working cooling-control direction: positive error means temperature is above setpoint and requests more fan.
- Initial controller values are Kp = 12 percent/degree C, integral time Ti = 400 seconds, bias = 35 percent, output limits = 0 to 100 percent, minimum SSR dwell = 4 seconds, and derivative gain Kd = 0. Kd = 0 preserves the proven PI behavior while keeping the implementation PID-capable.
- Use conditional integration or equivalent anti-windup so the integral term does not continue driving farther into output saturation.

Implementation/verification notes: keep all gains editable, verify derivative filtering before using nonzero Kd, and retune through characterization if needed.

## 15. Outputs and Indicators

Purpose: Apply commands in a safe order and provide truthful front-panel information.

~~~text
START with requested mode outputs
APPLY every safety override

WHEN enabling:
    assert Control Enable first
    start Modulation immediately afterward; no deliberate delay

WHEN disabling:
    stop Modulation and deassert Control Enable in the same control update
    add no deliberate delay

IF safe state, fault, Enable Switch OFF, or warning override:
    command D6 HIGH for fans wide open

UPDATE front-panel LEDs:
    ENABLE ACTIVE (D8) = stable Enable Switch ON state
    LASER OK (D10) = raw Laser OK input state

    IF CHECKING / NOT READY:
        FAULT (D11) = slow continuous blink
    ELSE IF Configuration Fault:
        FAULT (D11) = fast continuous blink
    ELSE IF latched runtime fault:
        FAULT (D11) = repeating code for the first latched cause
    ELSE:
        FAULT (D11) = OFF

RUNTIME-FAULT CODES:
    1 blink: Laser OK LOW after successful operation
    2 blinks: Voltage OK LOW
    3 blinks: Temperature OK LOW
    4 blinks: selected temperature sensor fault
    5 blinks: high-high overtemperature
~~~

Confirmed decisions:

- ENABLE ACTIVE represents the physical Enable Switch state, not confirmed laser operation or optical output. It remains ON during intentional Power Cycling Cooling if the Enable Switch is ON.
- LASER OK directly mirrors the raw Laser OK input, so it is OFF during intentional Power Cycling Cooling and may be OFF during pre-ionization/checking.
- FAULT uses slow blinking for CHECKING / NOT READY, fast blinking for a Configuration Fault, and repeating one-through-five blink codes for latched runtime-fault causes.
- A Laser OK LOW caused by intentional Control Enable OFF during Power Cycling Cooling is not a fault code.
- D6 is held HIGH continuously whenever fans are Wide Open; it is not time-proportioned in that state.

Implementation note: use the exact LED timings defined in Section 18 without blocking the main loop.

## 16. Serial Monitoring and CSV Logging

Purpose: Make controller behavior traceable during setup, testing, and faults.

~~~text
SELECT one serial format in the sketch:
    HUMAN-READABLE OR CSV
    never mix the two formats in a single run

INITIALIZE USB Serial at 115200 baud
DO NOT wait for a laptop or an open Serial Monitor; the controller must run headless

ON every controller reset, including opening Serial Monitor:
    enter the normal safe startup sequence
    require a new Enable Switch OFF-to-ON cycle before laser operation
    print the startup/status information only after Serial becomes available

AT a one-second interval, including while Enable Switch is OFF:
    collect elapsed time since the current reset
    collect active mode/state/phase, temperature source, direct and filtered temperature
    collect laser status inputs, switch states, modulation profile, fan command
    collect warning/fault state, cycle count, EEPROM commit count, and all operating-time totals

    IF HUMAN-READABLE:
        print every value with a label and unit where applicable
    ELSE IF CSV:
        print a documented header and fixed-order data row

PRINT events and faults immediately in the selected format
NEVER allow Serial commands to bypass switches or faults
~~~

Confirmed decisions:

- The sketch selects either human-readable Serial output or CSV output for a run; the formats are never mixed.
- USB Serial uses 115200 baud and reports a complete status once per second.
- Opening Serial Monitor is accepted as a deliberate UNO reset and life-test interruption. The safe startup sequence applies, and the operator must cycle the Enable Switch OFF then ON before operation resumes.
- The post-reset report begins a new elapsed-time base. EEPROM-preserved counters/totals remain available, but the controller does not reconstruct the unlogged prior second-by-second history.
- Status scope includes the active state, temperatures, feedback/switch inputs, modulation/fan commands, warnings/faults, cycle count, EEPROM commit count, and operating-time totals.

Confirmed decisions:

- CSV includes a `record_type` field. Scheduled records use `STATUS`; immediate state changes, warnings, and faults use `EVENT` rows in the same documented column layout.
- Live Serial timestamps are elapsed time since the most recent Arduino reset. No real-time clock or date/time hardware is required at this stage.
- EEPROM-persisted operating-time totals remain the absolute long-term time record despite live timestamp resets.
- The final implementation must publish the exact CSV header, state names, and event-code vocabulary with the sketch.

## 17. EEPROM, Counters, and Reset Records

Purpose: Preserve life-test totals without unnecessarily wearing the EEPROM.

~~~text
DEFINE one rotating EEPROM record containing:
    format version, lifetime EEPROM commit count, integrity check
    one cycle count and four operating-time totals as whole seconds

ON startup:
    locate the newest valid record
    IF no valid record exists:
        print a prominent EEPROM recovery warning
        initialize all persistent totals to zero
        continue to allow operation

ACCUMULATE elapsed operating time in RAM continuously

WHEN qualifying Power Cycling upper threshold is reached:
    increment cycle count
    immediately commit the complete rotating record

AT approved checkpoint interval:
    commit the complete rotating record
    every 5 minutes in every operating mode

WHEN Enable Switch turns OFF, a runtime fault latches, Measurement Mode starts
or ends, or Power Cycling changes phase:
    commit the complete rotating record
    do not duplicate a same-loop periodic checkpoint

REPORT the lifetime EEPROM commit count as a decimal number for maintenance tracking

WHEN assigning the controller to a new laser or life test:
    use the separate EEPROM-clear/initialize sketch to write a new zero-total
    record in the next rotating slot, retaining and incrementing the lifetime
    EEPROM commit count; do not physically erase the whole EEPROM
~~~

Confirmed decisions:

- Operating-time totals use whole-second resolution. This is the representation stored in EEPROM, not the EEPROM write rate.
- Time is accumulated in RAM continuously and committed every 5 minutes or at the defined save events; it is never written once per second merely because it has one-second resolution.
- The sequence number is the Arduino lifetime EEPROM commit count. It increments on every complete record commit, never resets for a new life test, and is reported as a decimal number. A percentage of the conservative wear budget is derived for display only, not stored separately.
- Before a new test, apply the documented EEPROM Lifetime Estimates pre-test gate using the reported commit count, planned cycle count, and expected Power Cycling rate; replace the Arduino when that gate is not met.
- If no valid EEPROM record exists, the controller issues a prominent recovery warning, starts all persistent totals at zero, and remains usable.
- The persistent record does not retain fault/reset metadata or the active Power Cycling phase.

Implementation/verification notes: exact record byte layout, rotating-slot count, integrity algorithm, and EEPROM-clear sketch procedure.

## 18. Timing, Helper Functions, and Watchdog

Purpose: Keep the controller responsive without long blocking delays.

~~~text
USE separate elapsed-time schedules for:
    50 ms switch debounce
    1 second thermistor/PID update
    20 second configurable PID SSR window
    1 second Serial status
    5 minute EEPROM checkpoint interval
    indicator blink timing
    PWM missing-signal timeout

DO NOT use a controller-owned pre-ionization timer:
    use live Laser OK / Temperature OK / Voltage OK readiness feedback instead

USE rollover-safe elapsed-time comparisons based on unsigned subtraction
DO NOT use blocking delay calls in normal control logic

DIVIDE repeated work into clearly named helper functions

DISABLE any inherited watchdog state at the earliest safe startup point
ENABLE the UNO watchdog again only after stable safe startup:
    use a 4 second timeout
    service it only after safety-critical loop work completes
    IF it resets the controller:
        allow the ordinary safe startup sequence
        do not write watchdog-reset information to EEPROM
~~~

Confirmed decisions:

- The starting thermistor/PID update period is one second, consistent with the known-working thermistor controller.
- FAULT LED timing: CHECKING = 0.5 s ON / 0.5 s OFF; Configuration Fault = 0.25 s ON / 0.25 s OFF; runtime code blinks = 0.2 s ON / 0.2 s OFF followed by a 1 s pause.
- The watchdog is enabled with a conservative four-second timeout. A watchdog reset is treated like any other controller reset: safe outputs, fresh startup, and a required Enable Switch OFF-to-ON cycle.
- Watchdog resets are intentionally not written to EEPROM. Freeze-resistance will be evaluated by verification testing rather than persistent watchdog history.

Implementation/verification notes: maximum loop time, timer rollover, interrupt duties, function boundaries, and watchdog test procedure.

## 19. Verification Strategy

Purpose: Connect each part of the pseudocode to a practical test before powered-laser operation.

~~~text
COMPLETE and record controller-only verification before a powered laser is connected:
    safe reset and startup outputs
    switches, LEDs, states, and transitions
    temperature conversion, simulated inputs, and sensor faults
    modulation waveform with an oscilloscope or logic analyzer
    fan control with a safe substitute load
    every fault and recovery sequence
    Serial, CSV, EEPROM, and reset behavior
    watchdog reset using a deliberate controller-only freeze test:
        confirm reset within the configured timeout
        confirm Modulation OFF, Control Enable OFF, fans wide open,
        and Enable Switch OFF-to-ON recovery requirement

ONLY THEN proceed to controlled powered-laser interface testing:
    aim the laser into an appropriate beam block
    verify RJ45 signal levels, status logic, modulation, and fan behavior

RECORD each result as a dated pass/fail observation:
    test condition, equipment used, measured values, and deviations
    maintain detailed evidence in the separate verification-testing task
~~~

Confirmed decisions:

- All controller-only verification must be completed and recorded before connecting a powered laser.
- Initial powered-laser tests will use a suitable beam block rather than require an optical-output-disabled condition.
- Detailed verification evidence will be maintained in a separate dedicated task and incorporated into project documentation as dated pass/fail observations.

## Cross-Section Rules to Preserve

- Modulation OFF, Control Enable OFF, and fans wide open form the software safe state after firmware controls the pins; reset/bootloader behavior remains a hardware validation item.
- The front-panel Enable Switch and RJ45 Pin 7 Control Enable are different signals.
- Control Enable must precede Modulation when starting operation.
- Measurement Mode overrides the configured LT Mode while its switch is ON.
- Power Cycling Mode uses Heating and Cooling phases rather than PID.
- Runtime faults remain latched until the required Enable Switch recovery sequence.
- A Configuration Fault cannot be cleared by cycling the Enable Switch; it requires a corrected sketch upload.
- Laser OK LOW is not automatically a fault while Control Enable is intentionally OFF or during accepted pre-ionization.
- Hardware assumptions that affect safety or measurement validity remain open until bench verification.

## Inputs and Validation Still Required

These items do not block writing the sketch structure, but they block treating it as a deployment-ready laser controller:

- Final LT Mode, selected temperature source, mode temperatures, warning/high-high limits, warning-release margin, fan behaviors, and all three modulation-profile values.
- Final Timer1 implementation limits and rounding behavior, verified by oscilloscope.
- Exact CSV header, state names, and event-code vocabulary, documented with the sketch.
- Thermistor calibration and PWM signal characterization.
- Results of required electrical, reset-state, grounding, power, fan, and SSR measurements.
- Verification evidence from the dedicated verification-testing task.

## Change Log

| Date | Change | Reason |
|---|---|---|
| 2026-08-18 | Created initial collaborative outline | Establish the sketch structure before writing Arduino code |
| 2026-08-18 | Reviewed Section 1 and adopted LT Mode terminology | Record configuration, shared Mod Switch profile, Measurement Mode, validation, and run-summary decisions |
| 2026-08-18 | Reviewed Section 2 pin and hardware definitions | Record UNO R3 assignments, switch polarity, fan-SSR polarity, indicators, and serial-pin reservation |
| 2026-08-18 | Reviewed Section 3 stored data and working variables | Record persistent cycle/time totals, checkpoint policy, fresh restart, and EEPROM-clear utility |
| 2026-08-18 | Reviewed Section 4 setup and safe startup | Record safe output order, Enable Switch arming, feedback-based readiness, and non-latched startup checking |
| 2026-08-18 | Reviewed Section 5 main loop and decision priority | Record event-before-override processing for valid Power Cycling upper-threshold arrivals |
| 2026-08-18 | Reviewed Section 6 input reading and temperature measurement | Record debounce, source selection, thermistor/PWM validation, filtering, and threshold confirmation |
| 2026-08-18 | Reviewed Section 7 input validation and fault handling | Record startup-versus-runtime sensor handling, warning, high-high, and latched safe response |
| 2026-08-18 | Reviewed Section 8 Enable Switch and permission to operate | Record normal shutdown, fault-reset handshake, and fresh Power Cycling restart |
| 2026-08-18 | Reviewed Section 9 mode selection and transitions | Record Measurement Mode override, Mod Switch behavior, and LT Mode resumption |
| 2026-08-18 | Reviewed Section 10 Steady-State Mode | Record shared temperature/fan settings, modulation-only profile selection, and warning override release |
| 2026-08-19 | Completed Sketch Writing readiness audit | Correct stale handoff language, align fan/reset behavior, add implementation defaults, and separate code readiness from powered-laser validation |
