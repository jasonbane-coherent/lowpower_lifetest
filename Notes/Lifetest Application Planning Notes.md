# Lifetest Application Planning Notes

## System overview

- The planned rack holds 24 lasers across three shelves, with eight positions per shelf.
- Lasers will generally use similar life-test profiles, with three main profile versions planned. The exact differences and profile assignment rules remain to be defined.
- Lasers may be started independently. Lasers can be added to or removed from the running group later; the application should support changing membership during a test.
- Each laser has an Arduino connected to the PC over USB.
- Each Arduino reads laser thermistors, controls fan relays for temperature management, and supports modulation from either an internal Arduino-generated signal or an external signal generator.
- Modulation is a 5 V TTL signal, supplied either by the external signal generator or by an internal Arduino PWM output.
- Modulation source selection currently uses a physical switch. A future design may allow the Arduino to select the source programmatically as well; switching circuitry and safe behavior need definition.
- The laser connection is expected to use an RJ45-style connection; pinout and electrical interface require confirmation.
- A Vigo detector produces an analog signal read through an oscilloscope; the Vigo itself has no direct PC interface identified. The oscilloscope will be interfaced to the PC.
- The LabMax power meter can be controlled over RS-232.
- There will be three measurement sets, each with a Vigo detector and LabMax, one set per rail/shelf. The Vigo and power sensor move together on the corresponding Zaber rail to measure lasers periodically rather than continuously.
- Zaber target locations should correspond to fixed physical distances/positions, but the position map still needs to be developed.
- Initial alignment verification may use readings from both the power sensor and Vigo; acceptance criteria and signal processing need definition.
- One PC manages one rack. Powered USB hubs are planned.

## Laser and controller identity

- The laser serial number is its primary identity.
- Shelf and position are installation/location attributes. They identify where a laser is mounted and map it to the required Zaber rail position.
- Arduino-to-laser assignments may change, though changes are expected to be infrequent.
- Rack and laser configuration should be loaded from a JSON file when the GUI starts. A sample configuration file was mentioned at `C:\Users\Jason.Bane\Documents\Trident\Lifetest\laser_config.json`; availability and schema still need review.
- Arduino boards are intended to be as similar as possible. Some may have different accessory or “hat” boards, so hardware/accessory configuration should be represented per controller if needed.
- The current direction is to use a guided setup/enrollment flow: detect a connected Arduino, assign it to a controller slot or COM port, then proceed through the remaining boards. The exact pairing and recovery method is undecided.
- COM port is useful connection information but should not yet be assumed to be a permanent controller identity. Confirm how Windows enumerates the selected boards and whether a stable USB device identifier is available.
- Whether the GUI writes a laser assignment/configuration to Arduino memory or only verifies it is undecided and deferred.

## GUI concept

### Central overview

- Connection hub and summary for all 24 laser controllers.
- Organize the rack as three shelves with eight laser positions each.
- Show controller connectivity, laser state, temperature, fan status, modulation source/profile, faults, and last measurement.
- Summarize measurement equipment and Zaber rail health.

### Shelf detail views

- Provide one detailed view for each shelf, showing the eight lasers installed there.
- Include per-laser temperature and trend, fan/PID state, modulation selection, controller status, faults, operating counters, and measurement history.
- Define permitted controls and confirmation behavior during application requirements work.

### Periodic measurement workflow

- Select a laser from its configured shelf/position.
- Move the Zaber rail to that location and confirm the move completed.
- Acquire Vigo pulse-structure and LabMax power data.
- Associate both readings with the laser serial number, shelf/position, timestamp, temperature, and operating/modulation state.
- Record motion and instrument failures distinctly from successful measurements.
- Each measurement recipe should specify acquisition time and data quantity. Current examples are 30-minute power trends and a configured number of pulses for fall-time measurement at a specified temperature.
- Measurements may run on a fixed interval and/or at scheduled test milestones.
- The current automation concept is to run a measurement cycle every five hours, measuring lasers sequentially (for example, positions 1 through 8 on a shelf). Whether that cycle covers all 24 lasers in one sequence or is scheduled separately per shelf needs clarification.
- A fault in one Arduino/controller should affect only its associated laser.
- A Vigo/pulse-signal or power-sensor fault should affect the associated shelf.
- A Zaber rail fault is currently considered rack-wide.
- A pause should stop rail motion on the affected shelf, after which operators can kill/disable lasers as needed. The exact pause/resume state handling still needs definition.
- During an active measurement of a particular laser, a kill/enable control should be able to turn that laser off. Measurement equipment failures are a high-priority system issue, but do not by themselves define a laser kill-switch requirement.
- If communication is lost for a laser while its measurement is active, turn that laser off. Outside an active measurement, the user currently expects no special laser shutdown solely because of communication loss; exact local behavior remains to be specified.
- If a measurement fails, pause and notify. Retry, skip, stop-sequence behavior, and safe stage behavior remain open.
- Lasers may continue operating while the rail moves between positions.

## Modulation, controls, and safety decisions

- GUI control candidates include moving the Zaber rail, acquiring data from the power meter and oscilloscope, starting Measurement Mode, setting temperature setpoints, enabling/disabling a laser, and setting PRF and duty cycle for internal modulation.
- External signal-generator control may be added if a supported control interface is identified.
- The system should automate routine measurements; the current example is a cycle every five hours, running lasers sequentially.
- Provide notifications for events and faults. One proposed method is to post broad, human-readable notification statements to a shared drive accessible to the PC. Define message format, severity, rate limiting, and handling of shared-drive outages.
- Store data locally and/or on a shared file system; final storage arrangement remains undecided.
- Provide a small amount of live display, such as current power readings, plus historical trend plots.
- Raw data retention should be indefinite.
- No operator accounts or permission system are currently requested. Maintain change logs for configuration and operating changes.
- Required report types are still under consideration.
- The GUI should be able to adjust PID settings and temperature setpoints/limits. The user is also interested in using prior test data to help tune PID coefficients. A safe review/validation process for learned or proposed coefficients is still to be designed.
- A physical emergency-stop circuit independent of the PC and Arduino is undecided and deferred for later design.
- Define the exact rule for stopping a laser during an instrument or Zaber failure, and distinguish equipment protection from personnel safety requirements.

## Initial connection-health approach

- For the initial application concept, use periodic status/heartbeat responses to monitor Arduinos and instruments.
- Make the missed-response threshold configurable; after the threshold, show a communication warning or fault.
- Decide separately what each device should do when communication is lost. The GUI connection indicator alone does not determine the Arduino’s local behavior.

## Firmware and application responsibilities

- Arduino firmware should handle local temperature reading, fan control, modulation generation, safety limits, and safe behavior during PC communication loss.
- The PC application should coordinate 24 serial connections, display state, store data and events, schedule measurements, and control the Zaber stage and measurement instruments.
- The existing single-laser Arduino sketch and pseudocode include safe startup, temperature sources, fan/PID behavior, modulation profiles, operating modes, faults, counters, and serial status output. Review the serial output and command capability before defining the GUI protocol.
- A structured machine-readable serial protocol with controller status, events, command acknowledgements, and firmware/configuration version should be considered for multi-controller operation.

## Open design questions

1. What stable information can the chosen Arduino/USB interface expose to reconnect the correct controller after a COM-port change?
2. Should guided enrollment assign each detected board to a rack slot, record USB hardware identity, or both?
3. Should controller assignments be written into Arduino nonvolatile memory, verified only by the application, or left as a later decision?
4. What accessory/hat variants need to be described in the configuration?
5. What should a laser do on PC/USB communication loss outside an active measurement, and what exact event marks a measurement as active?
6. What switching circuit will select the 5 V TTL modulation source, and how will physical and Arduino-controlled selection interact?
7. What oscilloscope model/interface and control/readout protocol will be used for the Vigo analog signal? Confirm LabMax RS-232 command/response details and the PC interface for each Zaber rail.
8. What are the three life-test profile versions, and can each laser be assigned independently?
9. What fixed physical coordinates map the eight laser positions on each rail, and how should readings verify alignment?
10. Define measurement recipes for 30-minute power trends and pulse-count-based fall-time tests at a specified temperature, including sampling rates and completion criteria.
11. For the five-hour measurement cycle, does each run cover all 24 lasers or one shelf at a time? What are retry, skip, abort, and recovery rules?
12. On measurement pause/failure, which shelf/rail motion stops, what happens to an in-progress measurement, and how is resumption handled?
13. What notification format and severity levels should be written to the shared drive, and what should happen if it is unavailable?
14. What should happen to the laser and stage if an instrument or Zaber rail fails during a measurement?
15. What safeguards and approval steps should apply to GUI changes to temperature limits and PID coefficients, including coefficients suggested from prior data?
16. Should there be an independent physical emergency-stop circuit?
17. What is the final local/shared data storage arrangement, and what reports are needed?
18. What change-log fields and retention are required?
19. Which GUI actions are permitted for individual lasers, a shelf, or the entire rack?

## Suggested first application milestone

Define the JSON configuration schema, controller enrollment/reconnect behavior, Arduino status protocol, key laser states, communication-loss behavior, Zaber position map, measurement workflow, and minimum overview/shelf fields. Then prototype the GUI against simulated controllers and instruments before integrating the full rack.
