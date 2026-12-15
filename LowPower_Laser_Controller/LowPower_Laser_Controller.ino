/*
  Low-Power Single-Laser Life-Test Controller
  ============================================================================
  Target: Arduino UNO R3 / Arduino IDE

  SAFETY BOUNDARY
  This firmware is ready for controller-only verification, not powered-laser
  use. Complete every documented hardware validation before connecting a laser.

  Software safe state after firmware controls the pins:
    Modulation OFF (D9 LOW), Control Enable OFF (D7 LOW), fans FULL (D6 HIGH).

  A reset never restarts the laser. A stable front-panel Enable Switch OFF
  observation followed by a new OFF-to-ON transition is always required.

  GUI USB SERIAL PROTOCOL
  - 115200 baud, newline-delimited JSON.
  - Device emits machine-readable JSON status once per second and state-change
    events as JSON objects.
  - Host commands: {"cmd":"HELLO"}, {"cmd":"GET_STATUS"},
    {"cmd":"STOP"}, {"cmd":"SET_RUN","value":true|false},
    {"cmd":"SET_MEASUREMENT","value":true|false},
    {"cmd":"SET_SETPOINT","mode":"STEADY"|"MEASUREMENT",
     "value_c":number}.
  - Every command receives a JSON ACK or ERROR. Commands do not bypass
    physical inputs or firmware interlocks.
  - GUI enable is not supported in protocol version 1. The physical Enable
    Switch remains required to start a run. STOP is always accepted.
  - Human-readable diagnostics are disabled so the stream remains parseable.
*/

#include <Arduino.h>
#include <EEPROM.h>
#if defined(ARDUINO_ARCH_AVR)
#include <avr/interrupt.h>
#include <avr/wdt.h>
#elif defined(ARDUINO_ARCH_RENESAS)
#include <FspTimer.h>
#include <pwm.h>
#include <WDT.h>
#else
#error "LowPower_Laser_Controller supports AVR UNO R3 and Renesas UNO R4 WiFi only"
#endif
#include <math.h>
#include <stddef.h>

// ============================================================================
// 1. USER-EDITABLE LIFE-TEST CONFIGURATION
// ============================================================================

enum LtMode : uint8_t { LT_MODE_STEADY_STATE = 0, LT_MODE_POWER_CYCLING = 1 };
enum TemperatureSource : uint8_t {
  TEMPERATURE_SOURCE_LASER_PWM = 0,
  TEMPERATURE_SOURCE_THERMISTOR = 1
};
enum FanBehavior : uint8_t { FAN_BEHAVIOR_WIDE_OPEN = 0, FAN_BEHAVIOR_PID = 1 };
enum SerialFormat : uint8_t { SERIAL_HUMAN_READABLE = 0, SERIAL_CSV = 1 };

/*
  HOW TO CHOOSE A MODULATION TYPE

  In a profile below, type one of the WORDS on the left. The "= 0", "= 1",
  and "= 2" values are internal numeric labels used by the program. You do not
  need to use or understand those numbers, and they should not be changed.

    MODULATION_CW
      Continuous wave: D9 stays HIGH while modulation is commanded ON.

    MODULATION_PRF_DUTY
      Pulsed operation specified by pulse repetition frequency (PRF) in hertz
      and duty cycle in percent.

    MODULATION_PRF_PULSE_WIDTH
      Pulsed operation specified by PRF in hertz and pulse width in
      microseconds.
*/
enum ModulationProfileType : uint8_t {
  MODULATION_CW = 0,
  MODULATION_PRF_DUTY = 1,
  MODULATION_PRF_PULSE_WIDTH = 2
};

/*
  Every modulation profile has four entries in this exact order:

    { TYPE, PRF_HZ, DUTY_PERCENT, PULSE_WIDTH_MICROSECONDS }

  Use only the entries required by the selected TYPE and set unused entries
  to 0.0f. The trailing "f" simply tells the Arduino that the value is a
  decimal number stored in its normal float format.

  Examples:
    CW:                 { MODULATION_CW, 0.0f, 0.0f, 0.0f }
    1500 Hz at 30%:     { MODULATION_PRF_DUTY, 1500.0f, 30.0f, 0.0f }
    1500 Hz, 350 us:    { MODULATION_PRF_PULSE_WIDTH,
                           1500.0f, 0.0f, 350.0f }

  The sketch checks that pulsed settings are physically possible for Timer1.
  The requested waveform must still be verified on an oscilloscope before a
  powered laser is connected.
*/
struct ModulationProfile {
  ModulationProfileType type;
  float prfHz;
  float dutyPercent;
  float pulseWidthUs;
};

// --------------------------------------------------------------------------
// A. OVERALL TEST SELECTION AND CONFIGURATION SAFETY LOCK
// --------------------------------------------------------------------------

// Leave false until every value in this section has been deliberately reviewed.
static const bool CONFIGURATION_VALUES_CONFIRMED = true;

// TEST MODE WARNING:
// true bypasses the physical Enable switch as a run permission. The digital
// SET_RUN command and all other safety inputs/fault handling remain active.
// Leave false for normal operation and powered-laser testing.
static const bool TEST_MODE = true;

/*
  HOW TO CHOOSE THE LIFE-TEST MODE

  Select exactly ONE of the two words below. This is the normal underlying
  life-test behavior while the Enable Switch is ON. Measurement Mode is a
  temporary front-panel override of either selection; it does not require
  changing this setting.

    LT_MODE_STEADY_STATE
      Use for one continuous operating condition. The laser runs using the
      selected D5 modulation profile while the controller maintains
      STEADY_STATE_SETPOINT_C with STEADY_STATE_FAN_BEHAVIOR (PID or Wide Open).

    LT_MODE_POWER_CYCLING
      Use to repeatedly heat and cool the laser case. In Heating, the laser
      runs using the selected D5 modulation profile and the fans are OFF until
      POWER_CYCLING_UPPER_C is reached. In Cooling, Modulation and Control
      Enable are OFF and the fans run wide open until POWER_CYCLING_LOWER_C is
      reached. This mode uses the two Power Cycling thresholds, not the
      Steady-State setpoint or fan behavior.

  After changing this value, review the settings in the matching section below
  and upload the sketch before starting a life test.
*/
static const LtMode CONFIGURED_LT_MODE = LT_MODE_STEADY_STATE;

/*
  HOW TO CHOOSE THE TEMPERATURE MEASUREMENT SOURCE

  Select exactly ONE of the two words below. This is the temperature the
  controller uses for its setpoints, warnings, shutdown limit, and fan control.
  The sketch does not compare, average, or automatically switch between them.

    TEMPERATURE_SOURCE_LASER_PWM
      Use this only when the laser's RJ45 Pin 6 PWM temperature output has been
      verified on the connected laser. The program reads PWM duty cycle as
      temperature in degrees C. Choose this when the laser's internal reported
      temperature is the quantity you want to control.

    TEMPERATURE_SOURCE_THERMISTOR
      Use this when the external 100 kOhm B3950 thermistor is installed on the
      laser case and wired to A0 using the documented divider. Choose this when
      case temperature is the quantity you want to control. Pin 6 PWM is then
      ignored; it does not need to be present.

  If you change this selection, confirm that the selected sensor is physically
  connected and producing sensible readings before starting a life test.
*/
static const TemperatureSource CONFIGURED_TEMPERATURE_SOURCE =
    TEMPERATURE_SOURCE_THERMISTOR;
// Retained for validation compatibility with the CSeries-derived settings.
// This firmware always uses the JSON GUI protocol on USB Serial.
static const SerialFormat CONFIGURED_SERIAL_FORMAT = SERIAL_HUMAN_READABLE;

// --------------------------------------------------------------------------
// B. SHARED LIFE-TEST MODULATION (STEADY-STATE AND POWER CYCLING)
// --------------------------------------------------------------------------

// These two profiles are intentionally shared by both LT Modes. D5 changes
// the modulation waveform without changing the selected temperature-control
// mode. D5 HIGH/open selects profile 1; D5 LOW/grounded selects profile 2.
static const ModulationProfile LT_MODE_PROFILE_1 = {
  MODULATION_CW,              // TYPE
  0.0f,                       // PRF in hertz (0.0f for CW)
  0.0f,                       // duty cycle in percent (0.0f when unused or CW)
  0.0f                        // pulse width in microseconds (0.0f when unused or CW)
};
static const ModulationProfile LT_MODE_PROFILE_2 = {
  MODULATION_PRF_DUTY,        // TYPE
  10000.0f,                   // PRF in hertz
  70.0f,                      // duty cycle in percent
  0.0f                        // pulse width (unused for this TYPE)
};

// --------------------------------------------------------------------------
// C. STEADY-STATE MODE SETTINGS
// --------------------------------------------------------------------------

// Provisional temperature: not an authorized operating value.
static const float STEADY_STATE_SETPOINT_C = 55.0f;
static const FanBehavior STEADY_STATE_FAN_BEHAVIOR = FAN_BEHAVIOR_PID;

// --------------------------------------------------------------------------
// D. POWER CYCLING MODE SETTINGS
// --------------------------------------------------------------------------

// Provisional temperatures: not authorized operating values.
static const float POWER_CYCLING_LOWER_C = 35.0f;
static const float POWER_CYCLING_UPPER_C = 65.0f;

// --------------------------------------------------------------------------
// E. MEASUREMENT MODE SETTINGS
// --------------------------------------------------------------------------

// Measurement Mode ignores D5 and always uses this independent profile.
// To change it: select MODULATION_CW, MODULATION_PRF_DUTY, or
// MODULATION_PRF_PULSE_WIDTH on the first line. Then fill in only the fields
// used by that type and leave the unused field at 0.0f. For example,
// MODULATION_PRF_PULSE_WIDTH uses PRF and pulse width, not the duty field.
static const ModulationProfile MEASUREMENT_MODE_PROFILE = {
  MODULATION_PRF_PULSE_WIDTH, // TYPE: PRF plus pulse width
  1500.0f,                     // PRF in hertz
  0.0f,                        // duty cycle (unused for this TYPE)
  350.0f                       // pulse width in microseconds
};

// Provisional temperature: not an authorized operating value.
static const float MEASUREMENT_MODE_SETPOINT_C = 50.0f;
static const FanBehavior MEASUREMENT_MODE_FAN_BEHAVIOR = FAN_BEHAVIOR_PID;

// --------------------------------------------------------------------------
// F. TEMPERATURE SAFETY LIMITS SHARED BY ALL MODES
// --------------------------------------------------------------------------

// Provisional temperatures: not authorized operating values.
static const float TEMPERATURE_WARNING_C = 68.0f;
static const float TEMPERATURE_HIGH_HIGH_C = 70.0f;
static const float SENSOR_VALID_MIN_C = -20.0f;
static const float SENSOR_VALID_MAX_C = 100.0f;
static const float WARNING_RELEASE_MARGIN_C = 2.0f;

// --------------------------------------------------------------------------
// G. TEMPERATURE-SENSOR SETTINGS SHARED BY ALL MODES
// --------------------------------------------------------------------------

// External thermistor: 5 V -> 100 kOhm series resistor -> A0 -> NTC -> GND.
static const float THERMISTOR_SERIES_OHMS = 100000.0f;
static const float THERMISTOR_NOMINAL_OHMS = 100000.0f;
static const float THERMISTOR_NOMINAL_TEMP_C = 25.0f;
static const float THERMISTOR_BETA = 3950.0f;
static const float THERMISTOR_CALIBRATION_OFFSET_C = 0.0f;
static const uint8_t THERMISTOR_ADC_LOW_FAULT = 5U;
static const uint16_t THERMISTOR_ADC_HIGH_FAULT = 1018U;
static const uint8_t THERMISTOR_SAMPLE_COUNT = 16U;

// Laser PWM temperature input. Positive duty percent equals degrees C.
static const float PWM_MIN_FREQUENCY_HZ = 75.0f;
static const float PWM_MAX_FREQUENCY_HZ = 125.0f;
static const uint8_t PWM_MIN_VALID_CYCLES_PER_UPDATE = 3U;
static const uint32_t PWM_MISSING_TIMEOUT_MS = 1000UL;

// --------------------------------------------------------------------------
// H. FAN PID SETTINGS USED WHERE FAN_BEHAVIOR_PID IS SELECTED
// --------------------------------------------------------------------------

// Positive PID error means measured temperature is above setpoint.
static const float TEMPERATURE_FILTER_ALPHA = 0.20f;
static const float PID_KP_PERCENT_PER_C = 12.0f;
static const float PID_INTEGRAL_TIME_S = 400.0f;
static const float PID_KD_PERCENT_S_PER_C = 0.0f;
static const float PID_BIAS_PERCENT = 35.0f;
static const float PID_OUTPUT_MIN_PERCENT = 0.0f;
static const float PID_OUTPUT_MAX_PERCENT = 100.0f;
static const uint32_t PID_SAMPLE_INTERVAL_MS = 1000UL;
static const uint32_t FAN_SSR_WINDOW_MS = 20000UL;
static const uint32_t FAN_SSR_MIN_DWELL_MS = 4000UL;

// --------------------------------------------------------------------------
// I. COMMON INPUT, REPORTING, AND EEPROM TIMING
// --------------------------------------------------------------------------

// Same LOW-confirmation time for Laser OK, Temperature OK, and Voltage OK.
// Zero means one observed LOW qualifies immediately. Laser OK is ignored while
// Control Enable is intentionally OFF.
static const uint32_t STATUS_LOW_CONFIRM_MS = 0UL;

static const uint32_t SWITCH_DEBOUNCE_MS = 50UL;
static const uint32_t SENSOR_UPDATE_INTERVAL_MS = 1000UL;
static const uint32_t SERIAL_STATUS_INTERVAL_MS = 1000UL;
static const uint8_t SERIAL_LINE_BUFFER_SIZE = 96U;
static const uint32_t EEPROM_CHECKPOINT_INTERVAL_MS = 300000UL;
static const uint32_t EEPROM_CONSERVATIVE_COMMIT_BUDGET = 2800000UL;
static const uint32_t EEPROM_PLANNING_LIMIT = 2240000UL;

#if defined(ARDUINO_ARCH_RENESAS)
static PwmOut *gR4ModulationPwm = nullptr;
#endif

// ============================================================================
// 2. FIXED UNO R3 PIN MAP AND ELECTRICAL POLARITIES
// ============================================================================

static const uint8_t PIN_PWM_TEMPERATURE = 2;
static const uint8_t PIN_ENABLE_SWITCH = 3;
static const uint8_t PIN_MEASUREMENT_SWITCH = 4;
static const uint8_t PIN_MOD_SWITCH = 5;
static const uint8_t PIN_FAN_SSR = 6;
static const uint8_t PIN_CONTROL_ENABLE = 7;
static const uint8_t PIN_ENABLE_ACTIVE_LED = 8;
static const uint8_t PIN_MODULATION = 9;
static const uint8_t PIN_LASER_OK_LED = 10;
static const uint8_t PIN_FAULT_LED = 11;
static const uint8_t PIN_THERMISTOR = A0;
static const uint8_t PIN_LASER_OK = A1;
static const uint8_t PIN_TEMPERATURE_OK = A2;
static const uint8_t PIN_VOLTAGE_OK = A4;

// ============================================================================
// 3. INTERNAL TYPES
// ============================================================================

enum ControllerState : uint8_t {
  STATE_POWER_UP_SAFE = 0,
  STATE_WAITING_FOR_OFF_TO_ON,
  STATE_CHECKING_NOT_READY,
  STATE_STEADY_STATE,
  STATE_POWER_CYCLING_HEATING,
  STATE_POWER_CYCLING_COOLING,
  STATE_MEASUREMENT_MODE,
  STATE_CONFIGURATION_FAULT,
  STATE_RUNTIME_FAULT
};
enum PowerCyclingPhase : uint8_t { POWER_PHASE_HEATING = 0, POWER_PHASE_COOLING = 1 };
enum RuntimeFault : uint8_t {
  RUNTIME_FAULT_NONE = 0,
  RUNTIME_FAULT_LASER_OK = 1,
  RUNTIME_FAULT_VOLTAGE_OK = 2,
  RUNTIME_FAULT_TEMPERATURE_OK = 3,
  RUNTIME_FAULT_TEMPERATURE_SENSOR = 4,
  RUNTIME_FAULT_OVERTEMPERATURE = 5
};
enum AccountingCategory : uint8_t {
  ACCOUNT_NONE = 0,
  ACCOUNT_STEADY_STATE,
  ACCOUNT_POWER_HEATING,
  ACCOUNT_POWER_COOLING,
  ACCOUNT_MEASUREMENT
};
enum ModulationOutputKind : uint8_t { MOD_OUTPUT_OFF = 0, MOD_OUTPUT_CW, MOD_OUTPUT_PULSED };
enum ProfileId : uint8_t {
  PROFILE_NONE = 0,
  PROFILE_LT_1 = 1,
  PROFILE_LT_2 = 2,
  PROFILE_MEASUREMENT = 3
};
enum CommitReason : uint16_t {
  COMMIT_REASON_NONE = 0,
  COMMIT_REASON_RECOVERY = 1U << 0,
  COMMIT_REASON_CYCLE = 1U << 1,
  COMMIT_REASON_PHASE = 1U << 2,
  COMMIT_REASON_ENABLE_OFF = 1U << 3,
  COMMIT_REASON_FAULT = 1U << 4,
  COMMIT_REASON_MEASUREMENT = 1U << 5,
  COMMIT_REASON_CHECKPOINT = 1U << 6
};

struct DebouncedSwitch {
  bool rawOn;
  bool stableOn;
  bool qualified;
  bool rose;
  bool fell;
  uint32_t rawChangedMs;
};
struct ResolvedProfile {
  bool valid;
  ModulationProfileType type;
  uint16_t timerTop;
  uint16_t timerCompare;
  uint16_t prescalerDivisor;
  uint8_t timerClockBits;
  float requestedPrfHz;
  float requestedPulseWidthUs;
  float requestedDutyPercent;
  float realizedPrfHz;
  float realizedPulseWidthUs;
  float realizedDutyPercent;
  float prfErrorPercent;
  float pulseErrorPercent;
};
struct PwmCaptureSnapshot {
  uint32_t highSumUs;
  uint32_t periodSumUs;
  uint32_t lastValidCycleUs;
  uint16_t validCycles;
  uint16_t rejectedCycles;
  bool haveValidCycle;
  bool lineHigh;
};
struct TemperatureState {
  bool valid;
  bool hasSample;
  bool filterInitialized;
  bool updatedThisLoop;
  float directC;
  float filteredC;
  int16_t thermistorAdc;
  float thermistorOhms;
  float pwmDutyPercent;
  float pwmFrequencyHz;
  uint32_t pwmAverageHighUs;
  uint32_t pwmAveragePeriodUs;
  uint16_t pwmValidCycles;
  uint16_t pwmRejectedCycles;
  uint32_t pwmAgeMs;
};
struct PidState {
  bool initialized;
  bool havePreviousError;
  float errorC;
  float pTermPercent;
  float iTermPercent;
  float dTermPercent;
  float rawOutputPercent;
  float outputPercent;
  float previousErrorC;
  uint32_t lastUpdateMs;
};
struct __attribute__((packed)) PersistentRecordV1 {
  uint32_t magic;
  uint16_t formatVersion;
  uint16_t recordBytes;
  uint32_t sequence;
  uint32_t powerCyclingCycleCount;
  uint32_t steadyStateSeconds;
  uint32_t powerCyclingHeatSeconds;
  uint32_t powerCyclingCoolSeconds;
  uint32_t measurementModeSeconds;
  uint32_t crc32;
};
static_assert(sizeof(PersistentRecordV1) == 36U,
              "PersistentRecordV1 must match the EEPROM initializer");

// ============================================================================
// 4. GLOBAL WORKING STATE
// ============================================================================

static const uint32_t EEPROM_RECORD_MAGIC = 0x43534C54UL;
static const uint16_t EEPROM_FORMAT_VERSION = 1U;

static DebouncedSwitch gEnableSwitch = {};
static DebouncedSwitch gMeasurementSwitch = {};
static bool gGuiMeasurementRequest = false;
static bool gDigitalRunRequest = false;
static DebouncedSwitch gModSwitch = {};
static bool gLaserOkRaw = false;
static bool gTemperatureOkRaw = false;
static bool gVoltageOkRaw = false;
static ControllerState gControllerState = STATE_POWER_UP_SAFE;
static ControllerState gPreviousControllerState = STATE_POWER_UP_SAFE;
static PowerCyclingPhase gPowerCyclingPhase = POWER_PHASE_HEATING;
static RuntimeFault gRuntimeFault = RUNTIME_FAULT_NONE;
static bool gConfigurationFault = false;
static bool gRunRequested = false;
static bool gStableEnableOffObserved = false;
static bool gFaultResetArmed = false;
static bool gStartupFeedbackQualified = false;
static bool gPowerPhaseInitialized = false;
static bool gLaserOperationHasBegun = false;
static bool gWarningActive = false;
static uint32_t gLaserOkLowSinceMs = 0UL;
static uint32_t gTemperatureOkLowSinceMs = 0UL;
static uint32_t gVoltageOkLowSinceMs = 0UL;
static bool gLaserOkLowTiming = false;
static bool gTemperatureOkLowTiming = false;
static bool gVoltageOkLowTiming = false;
static TemperatureState gTemperature = {};
static PidState gPid = {};
static ResolvedProfile gResolvedProfiles[3] = {};
static uint8_t gUpperThresholdStreak = 0U;
static uint8_t gLowerThresholdStreak = 0U;
static bool gControlEnableCommanded = false;
static bool gModulationCommanded = false;
static bool gFanOn = true;
static float gFanRequestPercent = 100.0f;
static bool gFanDwellInitialized = false;
static uint32_t gFanLastChangeMs = 0UL;
static uint32_t gFanWindowStartMs = 0UL;
static ProfileId gRequestedProfileId = PROFILE_NONE;
static volatile uint8_t gAppliedProfileIdIsr = PROFILE_NONE;
static volatile uint8_t gModulationOutputKindIsr = MOD_OUTPUT_OFF;
static volatile bool gPendingProfileChange = false;
static volatile uint8_t gPendingProfileId = PROFILE_NONE;
static volatile uint16_t gPendingTimerTop = 0U;
static volatile uint16_t gPendingTimerCompare = 0U;
static volatile uint8_t gPendingTimerClockBits = 0U;
static PersistentRecordV1 gPersistent = {};
static int gNewestEepromSlot = -1;
static bool gEepromHealthy = true;
static bool gEepromRecoveryOccurred = false;
static uint16_t gCommitReasonsThisLoop = COMMIT_REASON_NONE;
static uint32_t gTimeRemainderMs[4] = {0UL, 0UL, 0UL, 0UL};
static AccountingCategory gAccountingCategory = ACCOUNT_NONE;
static uint32_t gLastAccountingMs = 0UL;
static bool gCheckpointScheduleActive = false;
static uint32_t gNextCheckpointMs = 0UL;
static uint32_t gNextSensorUpdateMs = 0UL;
static uint32_t gNextSerialStatusMs = 0UL;
static uint32_t gBootMs = 0UL;
static char gSerialLine[SERIAL_LINE_BUFFER_SIZE] = {};
static uint8_t gSerialLineLength = 0U;

// PWM-temperature ISR data. ISR work is integer capture only.
static volatile bool gPwmIsrLineHigh = false;
static volatile bool gPwmIsrHaveRise = false;
static volatile bool gPwmIsrHaveHigh = false;
static volatile bool gPwmIsrHaveValidCycle = false;
static volatile uint32_t gPwmIsrLastRiseUs = 0UL;
static volatile uint32_t gPwmIsrPendingHighUs = 0UL;
static volatile uint32_t gPwmIsrHighSumUs = 0UL;
static volatile uint32_t gPwmIsrPeriodSumUs = 0UL;
static volatile uint32_t gPwmIsrLastValidCycleUs = 0UL;
static volatile uint16_t gPwmIsrValidCycles = 0U;
static volatile uint16_t gPwmIsrRejectedCycles = 0U;

// ============================================================================
// 5. SMALL HELPERS AND NAMES
// ============================================================================

static float clampFloat(float value, float low, float high) {
  if (value < low) return low;
  if (value > high) return high;
  return value;
}
static bool elapsedAtLeast(uint32_t nowMs, uint32_t sinceMs, uint32_t intervalMs) {
  return (uint32_t)(nowMs - sinceMs) >= intervalMs;
}
static bool deadlineReached(uint32_t nowMs, uint32_t deadlineMs) {
  return (int32_t)(nowMs - deadlineMs) >= 0;
}
static const __FlashStringHelper *ltModeName(LtMode mode) {
  return mode == LT_MODE_STEADY_STATE ? F("Steady-State Mode") : F("Power Cycling Mode");
}
static const __FlashStringHelper *temperatureSourceName(TemperatureSource source) {
  return source == TEMPERATURE_SOURCE_LASER_PWM ? F("Laser PWM") : F("External thermistor");
}
static const __FlashStringHelper *fanBehaviorName(FanBehavior behavior) {
  return behavior == FAN_BEHAVIOR_PID ? F("PID") : F("Wide Open");
}
static const __FlashStringHelper *profileTypeName(ModulationProfileType type) {
  if (type == MODULATION_CW) return F("CW");
  if (type == MODULATION_PRF_DUTY) return F("PRF+duty");
  return F("PRF+pulse-width");
}
static const __FlashStringHelper *profileIdName(ProfileId id) {
  if (id == PROFILE_LT_1) return F("LT profile 1");
  if (id == PROFILE_LT_2) return F("LT profile 2");
  if (id == PROFILE_MEASUREMENT) return F("Measurement profile");
  return F("none");
}
static const __FlashStringHelper *stateName(ControllerState state) {
  switch (state) {
    case STATE_POWER_UP_SAFE: return F("POWER_UP_SAFE");
    case STATE_WAITING_FOR_OFF_TO_ON: return F("WAITING_FOR_OFF_TO_ON");
    case STATE_CHECKING_NOT_READY: return F("CHECKING_NOT_READY");
    case STATE_STEADY_STATE: return F("STEADY_STATE");
    case STATE_POWER_CYCLING_HEATING: return F("POWER_CYCLING_HEATING");
    case STATE_POWER_CYCLING_COOLING: return F("POWER_CYCLING_COOLING");
    case STATE_MEASUREMENT_MODE: return F("MEASUREMENT_MODE");
    case STATE_CONFIGURATION_FAULT: return F("CONFIGURATION_FAULT");
    case STATE_RUNTIME_FAULT: return F("RUNTIME_FAULT");
  }
  return F("UNKNOWN");
}
static const __FlashStringHelper *phaseName(PowerCyclingPhase phase) {
  return phase == POWER_PHASE_HEATING ? F("HEATING") : F("COOLING");
}
static const __FlashStringHelper *faultName(RuntimeFault fault) {
  switch (fault) {
    case RUNTIME_FAULT_NONE: return F("NONE");
    case RUNTIME_FAULT_LASER_OK: return F("LASER_OK_LOW");
    case RUNTIME_FAULT_VOLTAGE_OK: return F("VOLTAGE_OK_LOW");
    case RUNTIME_FAULT_TEMPERATURE_OK: return F("TEMPERATURE_OK_LOW");
    case RUNTIME_FAULT_TEMPERATURE_SENSOR: return F("TEMPERATURE_SENSOR");
    case RUNTIME_FAULT_OVERTEMPERATURE: return F("HIGH_HIGH_OVERTEMPERATURE");
  }
  return F("UNKNOWN");
}
static ProfileId selectedLtProfileId() {
  return gModSwitch.stableOn ? PROFILE_LT_2 : PROFILE_LT_1;
}
static const ModulationProfile &configuredProfile(ProfileId id) {
  if (id == PROFILE_LT_2) return LT_MODE_PROFILE_2;
  if (id == PROFILE_MEASUREMENT) return MEASUREMENT_MODE_PROFILE;
  return LT_MODE_PROFILE_1;
}
static const ResolvedProfile &resolvedProfile(ProfileId id) {
  if (id == PROFILE_LT_2) return gResolvedProfiles[1];
  if (id == PROFILE_MEASUREMENT) return gResolvedProfiles[2];
  return gResolvedProfiles[0];
}

// ============================================================================
// 6. SAFE PIN INITIALIZATION, SWITCHES, AND MODULATION TIMER
// ============================================================================

static void initializeSafeOutputs() {
#if defined(ARDUINO_ARCH_AVR)
  // Disconnect and stop Timer1 before taking direct control of D9.
  TIMSK1 = 0U;
  TCCR1A = 0U;
  TCCR1B = 0U;
#elif defined(ARDUINO_ARCH_RENESAS)
  if (gR4ModulationPwm) gR4ModulationPwm->end();
#endif

  digitalWrite(PIN_MODULATION, LOW);
  digitalWrite(PIN_CONTROL_ENABLE, LOW);
  pinMode(PIN_MODULATION, OUTPUT);
  pinMode(PIN_CONTROL_ENABLE, OUTPUT);

  digitalWrite(PIN_FAN_SSR, HIGH);
  pinMode(PIN_FAN_SSR, OUTPUT);

  digitalWrite(PIN_ENABLE_ACTIVE_LED, LOW);
  digitalWrite(PIN_LASER_OK_LED, LOW);
  digitalWrite(PIN_FAULT_LED, LOW);
  pinMode(PIN_ENABLE_ACTIVE_LED, OUTPUT);
  pinMode(PIN_LASER_OK_LED, OUTPUT);
  pinMode(PIN_FAULT_LED, OUTPUT);

  gControlEnableCommanded = false;
  gModulationCommanded = false;
  gFanOn = true;
}

static void initializeDebouncedSwitch(DebouncedSwitch &input, uint8_t pin,
                                      uint32_t nowMs) {
  const bool on = digitalRead(pin) == LOW;
  input.rawOn = on;
  input.stableOn = on;
  input.qualified = false;
  input.rose = false;
  input.fell = false;
  input.rawChangedMs = nowMs;
}

static void updateDebouncedSwitch(DebouncedSwitch &input, uint8_t pin,
                                  uint32_t nowMs) {
  input.rose = false;
  input.fell = false;
  const bool rawOn = digitalRead(pin) == LOW;
  if (rawOn != input.rawOn) {
    input.rawOn = rawOn;
    input.rawChangedMs = nowMs;
  }
  if (!elapsedAtLeast(nowMs, input.rawChangedMs, SWITCH_DEBOUNCE_MS)) return;
  if (!input.qualified) {
    input.qualified = true;
    input.stableOn = input.rawOn;
    return;
  }
  if (input.stableOn != input.rawOn) {
    const bool previous = input.stableOn;
    input.stableOn = input.rawOn;
    input.rose = !previous && input.stableOn;
    input.fell = previous && !input.stableOn;
  }
}

static uint8_t timerClockBitsForDivisor(uint16_t divisor) {
#if defined(ARDUINO_ARCH_AVR)
  if (divisor == 1U) return _BV(CS10);
  if (divisor == 8U) return _BV(CS11);
  if (divisor == 64U) return _BV(CS11) | _BV(CS10);
  if (divisor == 256U) return _BV(CS12);
  return _BV(CS12) | _BV(CS10);  // 1024
#else
  (void)divisor;
  return 0U;
#endif
}

static bool resolveModulationProfile(const ModulationProfile &profile,
                                     ResolvedProfile &resolved) {
  resolved = {};
  resolved.type = profile.type;
  if (profile.type == MODULATION_CW) {
    resolved.valid = true;
    resolved.realizedDutyPercent = 100.0f;
    return true;
  }
  if (profile.type != MODULATION_PRF_DUTY &&
      profile.type != MODULATION_PRF_PULSE_WIDTH) return false;
  if (!isfinite(profile.prfHz) || profile.prfHz <= 0.0f) return false;

  float requestedOnUs = 0.0f;
  float requestedDuty = 0.0f;
  if (profile.type == MODULATION_PRF_DUTY) {
    if (!isfinite(profile.dutyPercent) || profile.dutyPercent <= 0.0f ||
        profile.dutyPercent >= 100.0f) return false;
    requestedDuty = profile.dutyPercent;
    requestedOnUs = (1000000.0f / profile.prfHz) *
                    (profile.dutyPercent / 100.0f);
  } else {
    if (!isfinite(profile.pulseWidthUs) || profile.pulseWidthUs <= 0.0f) {
      return false;
    }
    requestedOnUs = profile.pulseWidthUs;
    requestedDuty = requestedOnUs * profile.prfHz / 10000.0f;
    if (requestedDuty <= 0.0f || requestedDuty >= 100.0f) return false;
  }

  const uint16_t divisors[] = {1U, 8U, 64U, 256U, 1024U};
  bool found = false;
  float bestScore = 1.0e30f;
  for (uint8_t i = 0U; i < 5U; ++i) {
    const uint16_t divisor = divisors[i];
    const float idealPeriodTicks =
        (float)F_CPU / ((float)divisor * profile.prfHz);
    if (!isfinite(idealPeriodTicks) || idealPeriodTicks < 2.0f ||
        idealPeriodTicks > 65536.0f) continue;
    const uint32_t periodTicks = (uint32_t)(idealPeriodTicks + 0.5f);
    if (periodTicks < 2UL || periodTicks > 65536UL) continue;

    const float timerTickUs = (1000000.0f * (float)divisor) / (float)F_CPU;
    const uint32_t onTicks = (uint32_t)(requestedOnUs / timerTickUs + 0.5f);
    if (onTicks < 1UL || onTicks >= periodTicks || onTicks > 65535UL) continue;

    const float realizedPrf =
        (float)F_CPU / ((float)divisor * (float)periodTicks);
    const float realizedOnUs = (float)onTicks * timerTickUs;
    const float prfError =
        100.0f * fabs(realizedPrf - profile.prfHz) / profile.prfHz;
    const float pulseError =
        100.0f * fabs(realizedOnUs - requestedOnUs) / requestedOnUs;
    const float score = prfError + pulseError;
    if (!found || score < bestScore) {
      found = true;
      bestScore = score;
      resolved.timerTop = (uint16_t)(periodTicks - 1UL);
      resolved.timerCompare = (uint16_t)onTicks;
      resolved.prescalerDivisor = divisor;
      resolved.timerClockBits = timerClockBitsForDivisor(divisor);
      resolved.requestedPrfHz = profile.prfHz;
      resolved.requestedPulseWidthUs = requestedOnUs;
      resolved.requestedDutyPercent = requestedDuty;
      resolved.realizedPrfHz = realizedPrf;
      resolved.realizedPulseWidthUs = realizedOnUs;
      resolved.realizedDutyPercent =
          100.0f * (float)onTicks / (float)periodTicks;
      resolved.prfErrorPercent = prfError;
      resolved.pulseErrorPercent = pulseError;
    }
  }
  resolved.valid = found;
  return found;
}

static bool validateConfiguration() {
  bool valid = true;
  if (!CONFIGURATION_VALUES_CONFIRMED) valid = false;
  if (CONFIGURED_LT_MODE != LT_MODE_STEADY_STATE &&
      CONFIGURED_LT_MODE != LT_MODE_POWER_CYCLING) valid = false;
  if (CONFIGURED_TEMPERATURE_SOURCE != TEMPERATURE_SOURCE_LASER_PWM &&
      CONFIGURED_TEMPERATURE_SOURCE != TEMPERATURE_SOURCE_THERMISTOR) valid = false;
  if (CONFIGURED_SERIAL_FORMAT != SERIAL_HUMAN_READABLE &&
      CONFIGURED_SERIAL_FORMAT != SERIAL_CSV) valid = false;
  if (STEADY_STATE_FAN_BEHAVIOR != FAN_BEHAVIOR_WIDE_OPEN &&
      STEADY_STATE_FAN_BEHAVIOR != FAN_BEHAVIOR_PID) valid = false;
  if (MEASUREMENT_MODE_FAN_BEHAVIOR != FAN_BEHAVIOR_WIDE_OPEN &&
      MEASUREMENT_MODE_FAN_BEHAVIOR != FAN_BEHAVIOR_PID) valid = false;

  const float temperatures[] = {
    STEADY_STATE_SETPOINT_C, MEASUREMENT_MODE_SETPOINT_C,
    POWER_CYCLING_LOWER_C, POWER_CYCLING_UPPER_C,
    TEMPERATURE_WARNING_C, TEMPERATURE_HIGH_HIGH_C,
    SENSOR_VALID_MIN_C, SENSOR_VALID_MAX_C, WARNING_RELEASE_MARGIN_C
  };
  for (uint8_t i = 0U; i < sizeof(temperatures) / sizeof(temperatures[0]); ++i) {
    if (!isfinite(temperatures[i])) valid = false;
  }
  if (!(SENSOR_VALID_MIN_C < POWER_CYCLING_LOWER_C &&
        POWER_CYCLING_LOWER_C < POWER_CYCLING_UPPER_C &&
        POWER_CYCLING_UPPER_C < TEMPERATURE_WARNING_C &&
        TEMPERATURE_WARNING_C < TEMPERATURE_HIGH_HIGH_C &&
        TEMPERATURE_HIGH_HIGH_C < SENSOR_VALID_MAX_C)) valid = false;
  if (!(STEADY_STATE_SETPOINT_C >= SENSOR_VALID_MIN_C &&
        STEADY_STATE_SETPOINT_C < TEMPERATURE_WARNING_C)) valid = false;
  if (!(MEASUREMENT_MODE_SETPOINT_C >= SENSOR_VALID_MIN_C &&
        MEASUREMENT_MODE_SETPOINT_C < TEMPERATURE_WARNING_C)) valid = false;
  if (!(WARNING_RELEASE_MARGIN_C > 0.0f &&
        TEMPERATURE_WARNING_C - WARNING_RELEASE_MARGIN_C >= SENSOR_VALID_MIN_C)) {
    valid = false;
  }

  if (!isfinite(THERMISTOR_SERIES_OHMS) || THERMISTOR_SERIES_OHMS <= 0.0f ||
      !isfinite(THERMISTOR_NOMINAL_OHMS) || THERMISTOR_NOMINAL_OHMS <= 0.0f ||
      !isfinite(THERMISTOR_BETA) || THERMISTOR_BETA <= 0.0f ||
      THERMISTOR_SAMPLE_COUNT == 0U ||
      THERMISTOR_ADC_LOW_FAULT >= THERMISTOR_ADC_HIGH_FAULT ||
      THERMISTOR_ADC_HIGH_FAULT > 1023U) valid = false;
  if (!isfinite(PWM_MIN_FREQUENCY_HZ) || !isfinite(PWM_MAX_FREQUENCY_HZ) ||
      PWM_MIN_FREQUENCY_HZ <= 0.0f ||
      PWM_MIN_FREQUENCY_HZ >= PWM_MAX_FREQUENCY_HZ ||
      PWM_MIN_VALID_CYCLES_PER_UPDATE == 0U || PWM_MISSING_TIMEOUT_MS == 0UL) {
    valid = false;
  }
  if (!isfinite(TEMPERATURE_FILTER_ALPHA) || TEMPERATURE_FILTER_ALPHA <= 0.0f ||
      TEMPERATURE_FILTER_ALPHA > 1.0f ||
      !isfinite(PID_KP_PERCENT_PER_C) || PID_KP_PERCENT_PER_C < 0.0f ||
      !isfinite(PID_INTEGRAL_TIME_S) || PID_INTEGRAL_TIME_S <= 0.0f ||
      !isfinite(PID_KD_PERCENT_S_PER_C) || PID_KD_PERCENT_S_PER_C < 0.0f ||
      !isfinite(PID_BIAS_PERCENT) || PID_BIAS_PERCENT < 0.0f ||
      PID_BIAS_PERCENT > 100.0f ||
      !isfinite(PID_OUTPUT_MIN_PERCENT) ||
      !isfinite(PID_OUTPUT_MAX_PERCENT) ||
      PID_OUTPUT_MIN_PERCENT < 0.0f || PID_OUTPUT_MAX_PERCENT > 100.0f ||
      PID_OUTPUT_MIN_PERCENT > PID_OUTPUT_MAX_PERCENT ||
      PID_SAMPLE_INTERVAL_MS == 0UL || FAN_SSR_WINDOW_MS == 0UL ||
      FAN_SSR_MIN_DWELL_MS == 0UL ||
      2UL * FAN_SSR_MIN_DWELL_MS > FAN_SSR_WINDOW_MS ||
      SENSOR_UPDATE_INTERVAL_MS == 0UL || SERIAL_STATUS_INTERVAL_MS == 0UL ||
      EEPROM_CHECKPOINT_INTERVAL_MS == 0UL) valid = false;

  if (!resolveModulationProfile(LT_MODE_PROFILE_1, gResolvedProfiles[0])) valid = false;
  if (!resolveModulationProfile(LT_MODE_PROFILE_2, gResolvedProfiles[1])) valid = false;
  if (!resolveModulationProfile(MEASUREMENT_MODE_PROFILE, gResolvedProfiles[2])) valid = false;
  return valid;
}

#if defined(ARDUINO_ARCH_AVR)
static void configurePulsedTimerNow(const ResolvedProfile &profile, ProfileId id) {
  uint8_t savedSreg = SREG;
  cli();
  TIMSK1 &= (uint8_t)~_BV(OCIE1A);
  TCCR1B = 0U;
  TCCR1A = 0U;
  PORTB &= (uint8_t)~_BV(PORTB1);  // D9 LOW while timer is reconfigured.
  TCNT1 = 0U;
  ICR1 = profile.timerTop;
  OCR1A = profile.timerCompare;
  // Preload D9 HIGH so the first pulse starts at the new BOTTOM boundary.
  PORTB |= _BV(PORTB1);
  TCCR1A = _BV(COM1A1) | _BV(WGM11);                 // Fast PWM, non-inverting.
  TCCR1B = _BV(WGM13) | _BV(WGM12) | profile.timerClockBits;  // Mode 14.
  gAppliedProfileIdIsr = (uint8_t)id;
  gModulationOutputKindIsr = MOD_OUTPUT_PULSED;
  gPendingProfileChange = false;
  SREG = savedSreg;
}

static void configureCwNow(ProfileId id) {
  uint8_t savedSreg = SREG;
  cli();
  TIMSK1 &= (uint8_t)~_BV(OCIE1A);
  TCCR1B = 0U;
  TCCR1A = 0U;
  PORTB |= _BV(PORTB1);  // D9 HIGH.
  gAppliedProfileIdIsr = (uint8_t)id;
  gModulationOutputKindIsr = MOD_OUTPUT_CW;
  gPendingProfileChange = false;
  SREG = savedSreg;
}

static void stopModulation() {
  uint8_t savedSreg = SREG;
  cli();
  TIMSK1 &= (uint8_t)~_BV(OCIE1A);
  TCCR1B = 0U;
  TCCR1A = 0U;
  PORTB &= (uint8_t)~_BV(PORTB1);
  gAppliedProfileIdIsr = PROFILE_NONE;
  gModulationOutputKindIsr = MOD_OUTPUT_OFF;
  gPendingProfileChange = false;
  SREG = savedSreg;
  gRequestedProfileId = PROFILE_NONE;
  gModulationCommanded = false;
}

static void requestModulationProfile(ProfileId id) {
  if (id == PROFILE_NONE) {
    stopModulation();
    return;
  }
  const ResolvedProfile &profile = resolvedProfile(id);
  if (!profile.valid) {
    stopModulation();
    return;
  }
  gRequestedProfileId = id;
  const uint8_t currentId = gAppliedProfileIdIsr;
  if (currentId == (uint8_t)id && !gPendingProfileChange) {
    gModulationCommanded = true;
    return;
  }

  const uint8_t currentKind = gModulationOutputKindIsr;
  // Pulsed HIGH changes wait for the current falling edge. Pulsed LOW, CW, and
  // OFF changes can be applied immediately.
  if (currentKind == MOD_OUTPUT_PULSED && digitalRead(PIN_MODULATION) == HIGH) {
    uint8_t savedSreg = SREG;
    cli();
    gPendingProfileId = (uint8_t)id;
    gPendingTimerTop = profile.timerTop;
    gPendingTimerCompare = profile.timerCompare;
    gPendingTimerClockBits = profile.timerClockBits;
    gPendingProfileChange = true;
    TIMSK1 |= _BV(OCIE1A);
    SREG = savedSreg;
  } else if (profile.type == MODULATION_CW) {
    configureCwNow(id);
  } else {
    configurePulsedTimerNow(profile, id);
  }
  gModulationCommanded = true;
}

// The interrupt is enabled only for a pending live profile change. Normal pulse
// generation is entirely hardware-timed and does not interrupt every cycle.
ISR(TIMER1_COMPA_vect) {
  if (!gPendingProfileChange) {
    TIMSK1 &= (uint8_t)~_BV(OCIE1A);
    return;
  }
  const uint8_t id = gPendingProfileId;
  const ModulationProfileType type = configuredProfile((ProfileId)id).type;
  TIMSK1 &= (uint8_t)~_BV(OCIE1A);
  TCCR1B = 0U;
  TCCR1A = 0U;
  PORTB &= (uint8_t)~_BV(PORTB1);  // Current HIGH pulse has just ended.
  if (type == MODULATION_CW) {
    PORTB |= _BV(PORTB1);
    gModulationOutputKindIsr = MOD_OUTPUT_CW;
  } else {
    TCNT1 = 0U;
    ICR1 = gPendingTimerTop;
    OCR1A = gPendingTimerCompare;
    PORTB |= _BV(PORTB1);
    TCCR1A = _BV(COM1A1) | _BV(WGM11);
    TCCR1B = _BV(WGM13) | _BV(WGM12) | gPendingTimerClockBits;
    gModulationOutputKindIsr = MOD_OUTPUT_PULSED;
  }
  gAppliedProfileIdIsr = id;
  gPendingProfileChange = false;
}
#else
static bool configureR4Pwm(float frequencyHz, float dutyPercent) {
  if (!isfinite(frequencyHz) || frequencyHz <= 0.0f ||
      !isfinite(dutyPercent) || dutyPercent < 0.0f || dutyPercent > 100.0f) {
    return false;
  }
  if (!gR4ModulationPwm) gR4ModulationPwm = new PwmOut(PIN_MODULATION);
  if (!gR4ModulationPwm) return false;
  gR4ModulationPwm->end();
  return gR4ModulationPwm->begin(frequencyHz, dutyPercent);
}

static void configurePulsedTimerNow(const ResolvedProfile &profile, ProfileId id) {
  if (!configureR4Pwm(profile.realizedPrfHz, profile.realizedDutyPercent)) {
    digitalWrite(PIN_MODULATION, LOW);
    gAppliedProfileIdIsr = PROFILE_NONE;
    gModulationOutputKindIsr = MOD_OUTPUT_OFF;
    gPendingProfileChange = false;
    return;
  }
  gAppliedProfileIdIsr = (uint8_t)id;
  gModulationOutputKindIsr = MOD_OUTPUT_PULSED;
  gPendingProfileChange = false;
}

static void configureCwNow(ProfileId id) {
  analogWrite(PIN_MODULATION, 0);
  digitalWrite(PIN_MODULATION, HIGH);
  gAppliedProfileIdIsr = (uint8_t)id;
  gModulationOutputKindIsr = MOD_OUTPUT_CW;
  gPendingProfileChange = false;
}

static void stopModulation() {
  analogWrite(PIN_MODULATION, 0);
  digitalWrite(PIN_MODULATION, LOW);
  gAppliedProfileIdIsr = PROFILE_NONE;
  gModulationOutputKindIsr = MOD_OUTPUT_OFF;
  gPendingProfileChange = false;
  gRequestedProfileId = PROFILE_NONE;
  gModulationCommanded = false;
}

static void requestModulationProfile(ProfileId id) {
  if (id == PROFILE_NONE) { stopModulation(); return; }
  const ResolvedProfile &profile = resolvedProfile(id);
  if (!profile.valid) { stopModulation(); return; }
  gRequestedProfileId = id;
  if (gAppliedProfileIdIsr == (uint8_t)id && !gPendingProfileChange) {
    gModulationCommanded = true;
    return;
  }
  if (profile.type == MODULATION_CW) configureCwNow(id);
  else configurePulsedTimerNow(profile, id);
  gModulationCommanded = gAppliedProfileIdIsr == (uint8_t)id;
}
#endif

// ============================================================================
// 7. TEMPERATURE ACQUISITION
// ============================================================================

void pwmTemperatureEdgeIsr() {
  const uint32_t nowUs = micros();
  const bool lineHigh = digitalRead(PIN_PWM_TEMPERATURE) == HIGH;
  gPwmIsrLineHigh = lineHigh;

  if (lineHigh) {
    if (gPwmIsrHaveRise && gPwmIsrHaveHigh) {
      const uint32_t periodUs = nowUs - gPwmIsrLastRiseUs;
      const uint32_t highUs = gPwmIsrPendingHighUs;
      const uint32_t minPeriodUs = (uint32_t)(1000000.0f / PWM_MAX_FREQUENCY_HZ);
      const uint32_t maxPeriodUs = (uint32_t)(1000000.0f / PWM_MIN_FREQUENCY_HZ + 1.0f);
      if (periodUs >= minPeriodUs && periodUs <= maxPeriodUs &&
          highUs > 0UL && highUs < periodUs) {
        gPwmIsrHighSumUs += highUs;
        gPwmIsrPeriodSumUs += periodUs;
        if (gPwmIsrValidCycles < 65535U) ++gPwmIsrValidCycles;
        gPwmIsrHaveValidCycle = true;
        gPwmIsrLastValidCycleUs = nowUs;
      } else if (gPwmIsrRejectedCycles < 65535U) {
        ++gPwmIsrRejectedCycles;
      }
    }
    gPwmIsrLastRiseUs = nowUs;
    gPwmIsrHaveRise = true;
    gPwmIsrHaveHigh = false;
  } else if (gPwmIsrHaveRise) {
    gPwmIsrPendingHighUs = nowUs - gPwmIsrLastRiseUs;
    gPwmIsrHaveHigh = true;
  }
}

static void snapshotAndClearPwmCapture(PwmCaptureSnapshot &snapshot) {
#if defined(ARDUINO_ARCH_AVR)
  noInterrupts();
#else
  noInterrupts();
#endif
  snapshot.highSumUs = gPwmIsrHighSumUs;
  snapshot.periodSumUs = gPwmIsrPeriodSumUs;
  snapshot.lastValidCycleUs = gPwmIsrLastValidCycleUs;
  snapshot.validCycles = gPwmIsrValidCycles;
  snapshot.rejectedCycles = gPwmIsrRejectedCycles;
  snapshot.haveValidCycle = gPwmIsrHaveValidCycle;
  snapshot.lineHigh = gPwmIsrLineHigh;
  gPwmIsrHighSumUs = 0UL;
  gPwmIsrPeriodSumUs = 0UL;
  gPwmIsrValidCycles = 0U;
  gPwmIsrRejectedCycles = 0U;
  interrupts();
}

static bool temperatureInsideConfiguredRange(float temperatureC) {
  return isfinite(temperatureC) && temperatureC >= SENSOR_VALID_MIN_C &&
         temperatureC <= SENSOR_VALID_MAX_C;
}

static void acceptTemperatureSample(float directC) {
  gTemperature.directC = directC;
  if (!gTemperature.filterInitialized) {
    gTemperature.filteredC = directC;
    gTemperature.filterInitialized = true;
  } else {
    gTemperature.filteredC += TEMPERATURE_FILTER_ALPHA *
                              (directC - gTemperature.filteredC);
  }
  gTemperature.valid = true;
  gTemperature.hasSample = true;
  gTemperature.updatedThisLoop = true;
}

static void readThermistorTemperature() {
  uint32_t adcSum = 0UL;
  for (uint8_t i = 0U; i < THERMISTOR_SAMPLE_COUNT; ++i) {
    adcSum += (uint16_t)analogRead(PIN_THERMISTOR);
  }
  const uint16_t adc =
      (uint16_t)((adcSum + THERMISTOR_SAMPLE_COUNT / 2U) /
                 THERMISTOR_SAMPLE_COUNT);
  gTemperature.thermistorAdc = (int16_t)adc;
  gTemperature.hasSample = true;
  gTemperature.updatedThisLoop = true;

  if (adc <= THERMISTOR_ADC_LOW_FAULT || adc >= THERMISTOR_ADC_HIGH_FAULT) {
    gTemperature.valid = false;
    gTemperature.filterInitialized = false;
    gTemperature.thermistorOhms = NAN;
    return;
  }

  const float ratio = (float)adc / (1023.0f - (float)adc);
  const float resistance = THERMISTOR_SERIES_OHMS * ratio;
  gTemperature.thermistorOhms = resistance;
  if (!isfinite(resistance) || resistance <= 0.0f) {
    gTemperature.valid = false;
    gTemperature.filterInitialized = false;
    return;
  }

  const float nominalKelvin = THERMISTOR_NOMINAL_TEMP_C + 273.15f;
  const float inverseKelvin = (1.0f / nominalKelvin) +
      log(resistance / THERMISTOR_NOMINAL_OHMS) / THERMISTOR_BETA;
  if (!isfinite(inverseKelvin) || inverseKelvin <= 0.0f) {
    gTemperature.valid = false;
    gTemperature.filterInitialized = false;
    return;
  }
  const float temperatureC =
      (1.0f / inverseKelvin) - 273.15f + THERMISTOR_CALIBRATION_OFFSET_C;
  if (!temperatureInsideConfiguredRange(temperatureC)) {
    gTemperature.valid = false;
    gTemperature.filterInitialized = false;
    return;
  }
  acceptTemperatureSample(temperatureC);
}

static void readPwmTemperature() {
  PwmCaptureSnapshot snapshot = {};
  snapshotAndClearPwmCapture(snapshot);
  gTemperature.pwmValidCycles = snapshot.validCycles;
  gTemperature.pwmRejectedCycles = snapshot.rejectedCycles;
  const uint32_t nowUs = micros();
  gTemperature.pwmAgeMs = snapshot.haveValidCycle
                              ? (nowUs - snapshot.lastValidCycleUs) / 1000UL
                              : 0xFFFFFFFFUL;
  gTemperature.hasSample = true;
  gTemperature.updatedThisLoop = true;

  const bool fresh = snapshot.haveValidCycle &&
                     gTemperature.pwmAgeMs <= PWM_MISSING_TIMEOUT_MS;
  const bool enoughCycles =
      snapshot.validCycles >= PWM_MIN_VALID_CYCLES_PER_UPDATE &&
      snapshot.periodSumUs > 0UL;
  if (!fresh || !enoughCycles) {
    gTemperature.valid = false;
    return;
  }

  const float dutyPercent =
      100.0f * (float)snapshot.highSumUs / (float)snapshot.periodSumUs;
  const float frequencyHz =
      1000000.0f * (float)snapshot.validCycles / (float)snapshot.periodSumUs;
  gTemperature.pwmDutyPercent = dutyPercent;
  gTemperature.pwmFrequencyHz = frequencyHz;
  gTemperature.pwmAverageHighUs = snapshot.highSumUs / snapshot.validCycles;
  gTemperature.pwmAveragePeriodUs = snapshot.periodSumUs / snapshot.validCycles;
  if (!isfinite(frequencyHz) || frequencyHz < PWM_MIN_FREQUENCY_HZ ||
      frequencyHz > PWM_MAX_FREQUENCY_HZ ||
      !temperatureInsideConfiguredRange(dutyPercent)) {
    gTemperature.valid = false;
    return;
  }
  acceptTemperatureSample(dutyPercent);
}

static void updateTemperatureIfDue(uint32_t nowMs) {
  gTemperature.updatedThisLoop = false;
  if (!deadlineReached(nowMs, gNextSensorUpdateMs)) return;
  do {
    gNextSensorUpdateMs += SENSOR_UPDATE_INTERVAL_MS;
  } while (deadlineReached(nowMs, gNextSensorUpdateMs));

  if (CONFIGURED_TEMPERATURE_SOURCE == TEMPERATURE_SOURCE_THERMISTOR) {
    readThermistorTemperature();
  } else {
    readPwmTemperature();
  }
}

// Refresh PWM freshness between one-second measurement updates.
static void refreshPwmFreshness(uint32_t nowMs) {
  if (CONFIGURED_TEMPERATURE_SOURCE != TEMPERATURE_SOURCE_LASER_PWM) return;
  uint32_t lastValidUs;
  bool haveValid;
  noInterrupts();
  lastValidUs = gPwmIsrLastValidCycleUs;
  haveValid = gPwmIsrHaveValidCycle;
  interrupts();
  if (!haveValid) {
    if (elapsedAtLeast(nowMs, gBootMs, PWM_MISSING_TIMEOUT_MS)) {
      gTemperature.valid = false;
      gTemperature.pwmAgeMs = 0xFFFFFFFFUL;
    }
    return;
  }
  const uint32_t ageMs = (micros() - lastValidUs) / 1000UL;
  gTemperature.pwmAgeMs = ageMs;
  if (ageMs > PWM_MISSING_TIMEOUT_MS) gTemperature.valid = false;
}

// ============================================================================
// 8. PERSISTENT RECORD, WEAR LEVELING, AND TIME ACCOUNTING
// ============================================================================

static int eepromSlotCount() {
  return EEPROM.length() / (int)sizeof(PersistentRecordV1);
}
static int eepromSlotAddress(int slot) {
  return slot * (int)sizeof(PersistentRecordV1);
}
static uint32_t calculateRecordCrc(const PersistentRecordV1 &record) {
  const uint8_t *bytes = reinterpret_cast<const uint8_t *>(&record);
  const size_t count = offsetof(PersistentRecordV1, crc32);
  uint32_t crc = 0xFFFFFFFFUL;
  for (size_t i = 0U; i < count; ++i) {
    crc ^= bytes[i];
    for (uint8_t bit = 0U; bit < 8U; ++bit) {
      crc = (crc & 1UL) ? ((crc >> 1U) ^ 0xEDB88320UL) : (crc >> 1U);
    }
  }
  return crc ^ 0xFFFFFFFFUL;
}
static bool persistentRecordValid(const PersistentRecordV1 &record) {
  return record.magic == EEPROM_RECORD_MAGIC &&
         record.formatVersion == EEPROM_FORMAT_VERSION &&
         record.recordBytes == sizeof(PersistentRecordV1) &&
         record.crc32 == calculateRecordCrc(record);
}
static bool sequenceIsNewer(uint32_t candidate, uint32_t reference) {
  return candidate != reference &&
         (uint32_t)(candidate - reference) < 0x80000000UL;
}
static bool recordsMatch(const PersistentRecordV1 &a,
                         const PersistentRecordV1 &b) {
  const uint8_t *aa = reinterpret_cast<const uint8_t *>(&a);
  const uint8_t *bb = reinterpret_cast<const uint8_t *>(&b);
  for (size_t i = 0U; i < sizeof(PersistentRecordV1); ++i) {
    if (aa[i] != bb[i]) return false;
  }
  return true;
}
static bool findNewestPersistentRecord(PersistentRecordV1 &record,
                                       int &slotOut) {
  bool found = false;
  for (int slot = 0; slot < eepromSlotCount(); ++slot) {
    PersistentRecordV1 candidate = {};
    EEPROM.get(eepromSlotAddress(slot), candidate);
    if (!persistentRecordValid(candidate)) continue;
    if (!found || sequenceIsNewer(candidate.sequence, record.sequence)) {
      record = candidate;
      slotOut = slot;
      found = true;
    }
  }
  return found;
}
static void writeRecordPowerLossSafe(int address,
                                     const PersistentRecordV1 &record) {
  const uint8_t *bytes = reinterpret_cast<const uint8_t *>(&record);
  EEPROM.update(address, 0x00U);  // Invalidate the first magic byte.
  for (size_t i = 1U; i < sizeof(PersistentRecordV1); ++i) {
    EEPROM.update(address + (int)i, bytes[i]);
  }
  EEPROM.update(address, bytes[0]);  // Final byte makes the record valid.
}

static void initializePersistentData() {
  gPersistent = {};
  gPersistent.magic = EEPROM_RECORD_MAGIC;
  gPersistent.formatVersion = EEPROM_FORMAT_VERSION;
  gPersistent.recordBytes = sizeof(PersistentRecordV1);
  if (!findNewestPersistentRecord(gPersistent, gNewestEepromSlot)) {
    gPersistent = {};
    gPersistent.magic = EEPROM_RECORD_MAGIC;
    gPersistent.formatVersion = EEPROM_FORMAT_VERSION;
    gPersistent.recordBytes = sizeof(PersistentRecordV1);
    gNewestEepromSlot = -1;
    gEepromRecoveryOccurred = true;
    gCommitReasonsThisLoop |= COMMIT_REASON_RECOVERY;
  }
}

static void addElapsedToCounter(uint32_t elapsedMs, uint8_t index) {
  gTimeRemainderMs[index] += elapsedMs;
  if (gTimeRemainderMs[index] >= 1000UL) {
    const uint32_t wholeSeconds = gTimeRemainderMs[index] / 1000UL;
    switch (index) {
      case 0U: gPersistent.steadyStateSeconds += wholeSeconds; break;
      case 1U: gPersistent.powerCyclingHeatSeconds += wholeSeconds; break;
      case 2U: gPersistent.powerCyclingCoolSeconds += wholeSeconds; break;
      case 3U: gPersistent.measurementModeSeconds += wholeSeconds; break;
    }
    gTimeRemainderMs[index] -= wholeSeconds * 1000UL;
  }
}

static void accumulateOperatingTime(uint32_t nowMs) {
  const uint32_t elapsedMs = nowMs - gLastAccountingMs;
  gLastAccountingMs = nowMs;
  switch (gAccountingCategory) {
    case ACCOUNT_STEADY_STATE:
      addElapsedToCounter(elapsedMs, 0U);
      break;
    case ACCOUNT_POWER_HEATING:
      addElapsedToCounter(elapsedMs, 1U);
      break;
    case ACCOUNT_POWER_COOLING:
      addElapsedToCounter(elapsedMs, 2U);
      break;
    case ACCOUNT_MEASUREMENT:
      addElapsedToCounter(elapsedMs, 3U);
      break;
    case ACCOUNT_NONE:
      break;
  }
}

static bool commitPersistentData() {
  PersistentRecordV1 candidate = gPersistent;
  candidate.magic = EEPROM_RECORD_MAGIC;
  candidate.formatVersion = EEPROM_FORMAT_VERSION;
  candidate.recordBytes = sizeof(PersistentRecordV1);
  candidate.sequence = gPersistent.sequence + 1UL;
  candidate.crc32 = calculateRecordCrc(candidate);
  const int targetSlot =
      gNewestEepromSlot < 0 ? 0 : (gNewestEepromSlot + 1) % eepromSlotCount();
  writeRecordPowerLossSafe(eepromSlotAddress(targetSlot), candidate);

  PersistentRecordV1 readback = {};
  EEPROM.get(eepromSlotAddress(targetSlot), readback);
  if (!persistentRecordValid(readback) || !recordsMatch(candidate, readback)) {
    gEepromHealthy = false;
    return false;
  }
  gPersistent = readback;
  gNewestEepromSlot = targetSlot;
  gEepromHealthy = true;
  return true;
}

static void requestCommit(CommitReason reason) {
  gCommitReasonsThisLoop |= (uint16_t)reason;
}

static float eepromBudgetUsedPercent() {
  return 100.0f * (float)gPersistent.sequence /
         (float)EEPROM_CONSERVATIVE_COMMIT_BUDGET;
}

static void updatePeriodicCheckpoint(uint32_t nowMs) {
  if (!gCheckpointScheduleActive || !deadlineReached(nowMs, gNextCheckpointMs)) {
    return;
  }
  do {
    gNextCheckpointMs += EEPROM_CHECKPOINT_INTERVAL_MS;
  } while (deadlineReached(nowMs, gNextCheckpointMs));
  requestCommit(COMMIT_REASON_CHECKPOINT);
}

// ============================================================================
// 9. PID AND FAN TIME-PROPORTIONING
// ============================================================================

static void resetPid(uint32_t nowMs) {
  gPid = {};
  gPid.outputPercent = PID_BIAS_PERCENT;
  gPid.rawOutputPercent = PID_BIAS_PERCENT;
  gPid.lastUpdateMs = nowMs;
  gFanWindowStartMs = nowMs;
  gFanDwellInitialized = false;
}

static float updatePid(float setpointC, uint32_t nowMs) {
  if (!gTemperature.valid || !gTemperature.filterInitialized) return 100.0f;
  if (gPid.initialized &&
      !elapsedAtLeast(nowMs, gPid.lastUpdateMs, PID_SAMPLE_INTERVAL_MS)) {
    return gPid.outputPercent;
  }
  float dtS = (float)PID_SAMPLE_INTERVAL_MS / 1000.0f;
  if (gPid.initialized) {
    const uint32_t actualDtMs = nowMs - gPid.lastUpdateMs;
    if (actualDtMs > 0UL) dtS = (float)actualDtMs / 1000.0f;
  }
  gPid.lastUpdateMs = nowMs;
  gPid.errorC = gTemperature.filteredC - setpointC;
  gPid.pTermPercent = PID_KP_PERCENT_PER_C * gPid.errorC;

  float dTerm = 0.0f;
  if (gPid.havePreviousError && dtS > 0.0f) {
    dTerm = PID_KD_PERCENT_S_PER_C *
            (gPid.errorC - gPid.previousErrorC) / dtS;
  }
  gPid.dTermPercent = dTerm;

  float iCandidate = gPid.iTermPercent;
  if (PID_INTEGRAL_TIME_S > 0.0f) {
    iCandidate += (PID_KP_PERCENT_PER_C / PID_INTEGRAL_TIME_S) *
                  gPid.errorC * dtS;
  }
  const float rawCandidate = PID_BIAS_PERCENT + gPid.pTermPercent +
                             iCandidate + gPid.dTermPercent;
  const bool saturatingHigh = rawCandidate > PID_OUTPUT_MAX_PERCENT;
  const bool saturatingLow = rawCandidate < PID_OUTPUT_MIN_PERCENT;
  const bool drivesFartherHigh = saturatingHigh && gPid.errorC > 0.0f;
  const bool drivesFartherLow = saturatingLow && gPid.errorC < 0.0f;
  if (!drivesFartherHigh && !drivesFartherLow) gPid.iTermPercent = iCandidate;
  gPid.iTermPercent = clampFloat(gPid.iTermPercent, -100.0f, 100.0f);

  gPid.rawOutputPercent = PID_BIAS_PERCENT + gPid.pTermPercent +
                          gPid.iTermPercent + gPid.dTermPercent;
  gPid.outputPercent = clampFloat(gPid.rawOutputPercent,
                                  PID_OUTPUT_MIN_PERCENT,
                                  PID_OUTPUT_MAX_PERCENT);
  gPid.previousErrorC = gPid.errorC;
  gPid.havePreviousError = true;
  gPid.initialized = true;
  return gPid.outputPercent;
}

static uint32_t quantizedFanOnMs(float requestPercent) {
  if (requestPercent <= 0.0f) return 0UL;
  if (requestPercent >= 100.0f) return FAN_SSR_WINDOW_MS;
  uint32_t onMs = (uint32_t)(requestPercent *
                             (float)FAN_SSR_WINDOW_MS / 100.0f + 0.5f);
  if (onMs > 0UL && onMs < FAN_SSR_MIN_DWELL_MS) onMs = FAN_SSR_MIN_DWELL_MS;
  const uint32_t offMs = FAN_SSR_WINDOW_MS - onMs;
  if (offMs > 0UL && offMs < FAN_SSR_MIN_DWELL_MS) {
    onMs = FAN_SSR_WINDOW_MS - FAN_SSR_MIN_DWELL_MS;
  }
  return onMs;
}

static bool desiredPidFanState(float requestPercent, uint32_t nowMs) {
  if (requestPercent <= 0.0f) return false;
  if (requestPercent >= 100.0f) return true;
  uint32_t elapsed = nowMs - gFanWindowStartMs;
  if (elapsed >= FAN_SSR_WINDOW_MS) {
    gFanWindowStartMs += (elapsed / FAN_SSR_WINDOW_MS) * FAN_SSR_WINDOW_MS;
    elapsed = nowMs - gFanWindowStartMs;
  }
  return elapsed < quantizedFanOnMs(requestPercent);
}

static void commandFanImmediate(bool on, uint32_t nowMs) {
  if (gFanOn != on) {
    digitalWrite(PIN_FAN_SSR, on ? HIGH : LOW);
    gFanOn = on;
    gFanLastChangeMs = nowMs;
  } else {
    digitalWrite(PIN_FAN_SSR, on ? HIGH : LOW);
  }
  gFanDwellInitialized = true;
}

static void commandFanWithDwell(bool desiredOn, uint32_t nowMs) {
  if (!gFanDwellInitialized) {
    commandFanImmediate(desiredOn, nowMs);
    return;
  }
  if (desiredOn != gFanOn &&
      elapsedAtLeast(nowMs, gFanLastChangeMs, FAN_SSR_MIN_DWELL_MS)) {
    commandFanImmediate(desiredOn, nowMs);
  }
}

// ============================================================================
// 10. FAULTS, MODES, AND OUTPUT AUTHORITY
// ============================================================================

static void emitEvent(const __FlashStringHelper *eventCode);
static void printConfigurationSummary();

static bool lowSignalQualified(bool signalHigh, bool &timing,
                               uint32_t &lowSinceMs, uint32_t nowMs) {
  if (signalHigh) {
    timing = false;
    return false;
  }
  if (!timing) {
    timing = true;
    lowSinceMs = nowMs;
  }
  return elapsedAtLeast(nowMs, lowSinceMs, STATUS_LOW_CONFIRM_MS);
}

static void latchRuntimeFault(RuntimeFault fault) {
  if (gRuntimeFault != RUNTIME_FAULT_NONE || gConfigurationFault) return;
  gRuntimeFault = fault;
  gFaultResetArmed = false;
  requestCommit(COMMIT_REASON_FAULT);
  if (fault == RUNTIME_FAULT_LASER_OK) emitEvent(F("FAULT_LASER_OK"));
  else if (fault == RUNTIME_FAULT_VOLTAGE_OK) emitEvent(F("FAULT_VOLTAGE_OK"));
  else if (fault == RUNTIME_FAULT_TEMPERATURE_OK) emitEvent(F("FAULT_TEMPERATURE_OK"));
  else if (fault == RUNTIME_FAULT_TEMPERATURE_SENSOR) emitEvent(F("FAULT_SENSOR"));
  else if (fault == RUNTIME_FAULT_OVERTEMPERATURE) emitEvent(F("FAULT_OVERTEMPERATURE"));
}

static void evaluateWarningAndTemperatureFaults() {
  if (!gTemperature.hasSample || !gTemperature.updatedThisLoop ||
      gConfigurationFault) return;

  if (gTemperature.valid &&
      gTemperature.directC >= TEMPERATURE_HIGH_HIGH_C) {
    latchRuntimeFault(RUNTIME_FAULT_OVERTEMPERATURE);
    return;
  }

  const bool thermistorInvalid =
      CONFIGURED_TEMPERATURE_SOURCE == TEMPERATURE_SOURCE_THERMISTOR &&
      !gTemperature.valid;
  const bool pwmInvalidAfterOperation =
      CONFIGURED_TEMPERATURE_SOURCE == TEMPERATURE_SOURCE_LASER_PWM &&
      gLaserOperationHasBegun && !gTemperature.valid;
  if (thermistorInvalid || pwmInvalidAfterOperation) {
    latchRuntimeFault(RUNTIME_FAULT_TEMPERATURE_SENSOR);
    return;
  }

  if (!gTemperature.valid) return;
  if (!gWarningActive && gTemperature.directC >= TEMPERATURE_WARNING_C) {
    gWarningActive = true;
    emitEvent(F("TEMPERATURE_WARNING_ON"));
  } else if (gWarningActive &&
             gTemperature.directC <=
                 TEMPERATURE_WARNING_C - WARNING_RELEASE_MARGIN_C) {
    gWarningActive = false;
    emitEvent(F("TEMPERATURE_WARNING_OFF"));
  }
}

static void evaluateLaserStatusFaults(uint32_t nowMs) {
  if (gConfigurationFault || gRuntimeFault != RUNTIME_FAULT_NONE ||
      !gLaserOperationHasBegun) return;

  // Laser OK LOW is expected whenever Control Enable is intentionally OFF.
  if (gControlEnableCommanded &&
      lowSignalQualified(gLaserOkRaw, gLaserOkLowTiming,
                         gLaserOkLowSinceMs, nowMs)) {
    latchRuntimeFault(RUNTIME_FAULT_LASER_OK);
    return;
  }
  if (!gControlEnableCommanded) gLaserOkLowTiming = false;

  if (lowSignalQualified(gVoltageOkRaw, gVoltageOkLowTiming,
                         gVoltageOkLowSinceMs, nowMs)) {
    latchRuntimeFault(RUNTIME_FAULT_VOLTAGE_OK);
    return;
  }
  if (lowSignalQualified(gTemperatureOkRaw, gTemperatureOkLowTiming,
                         gTemperatureOkLowSinceMs, nowMs)) {
    latchRuntimeFault(RUNTIME_FAULT_TEMPERATURE_OK);
  }
}

static bool startupFeedbackReady() {
  return gTemperature.valid &&
         gTemperature.directC < TEMPERATURE_HIGH_HIGH_C &&
         gLaserOkRaw && gTemperatureOkRaw && gVoltageOkRaw;
}

static void resetRunState(uint32_t nowMs) {
  gStartupFeedbackQualified = false;
  gPowerPhaseInitialized = false;
  gLaserOperationHasBegun = false;
  gUpperThresholdStreak = 0U;
  gLowerThresholdStreak = 0U;
  gLaserOkLowTiming = false;
  gTemperatureOkLowTiming = false;
  gVoltageOkLowTiming = false;
  if (gTemperature.valid) {
    gTemperature.filteredC = gTemperature.directC;
    gTemperature.filterInitialized = true;
  } else {
    gTemperature.filterInitialized = false;
  }
  resetPid(nowMs);
}

static void beginNewRun(uint32_t nowMs) {
  gConfigurationFault = !validateConfiguration();
  if (gConfigurationFault) {
    gRunRequested = false;
    gCheckpointScheduleActive = false;
    emitEvent(F("CONFIGURATION_FAULT"));
    return;
  }
  gRunRequested = true;
  gStableEnableOffObserved = false;
  gCheckpointScheduleActive = true;
  gNextCheckpointMs = nowMs + EEPROM_CHECKPOINT_INTERVAL_MS;
  resetRunState(nowMs);
  printConfigurationSummary();
  emitEvent(F("RUN_REQUESTED"));
}

static void handleEnableSwitch(uint32_t nowMs) {
  if (gEnableSwitch.qualified && !gEnableSwitch.stableOn) {
    gStableEnableOffObserved = true;
    if (gRuntimeFault != RUNTIME_FAULT_NONE) gFaultResetArmed = true;
  }

  if (gEnableSwitch.fell && !TEST_MODE) {
    const bool hadActiveRun = gRunRequested;
    gRunRequested = false;
    gCheckpointScheduleActive = false;
    gStartupFeedbackQualified = false;
    gPowerPhaseInitialized = false;
    gUpperThresholdStreak = 0U;
    gLowerThresholdStreak = 0U;
    resetPid(nowMs);
    if (hadActiveRun || gRuntimeFault != RUNTIME_FAULT_NONE) {
      requestCommit(COMMIT_REASON_ENABLE_OFF);
      emitEvent(F("ENABLE_OFF"));
    }
  }

  if (!TEST_MODE && gEnableSwitch.rose && gStableEnableOffObserved &&
      gDigitalRunRequest) {
    if (gConfigurationFault) {
      emitEvent(F("CONFIGURATION_FAULT"));
      return;
    }
    if (gRuntimeFault != RUNTIME_FAULT_NONE) {
      if (!gFaultResetArmed) return;
      gRuntimeFault = RUNTIME_FAULT_NONE;
      gFaultResetArmed = false;
      emitEvent(F("RUNTIME_FAULT_CLEARED"));
    }
    beginNewRun(nowMs);
  }
}

static void processPowerCyclingThresholds() {
  if (!gTemperature.updatedThisLoop || !gTemperature.valid ||
      !gRunRequested || gRuntimeFault != RUNTIME_FAULT_NONE ||
      gConfigurationFault) {
    if (gTemperature.updatedThisLoop && !gTemperature.valid) {
      gUpperThresholdStreak = 0U;
      gLowerThresholdStreak = 0U;
    }
    return;
  }

  // This occurs before same-loop safety/override decisions, preserving the
  // required cycle-recording priority.
  if (gControllerState == STATE_POWER_CYCLING_HEATING) {
    gLowerThresholdStreak = 0U;
    if (gTemperature.directC >= POWER_CYCLING_UPPER_C) {
      if (gUpperThresholdStreak < 2U) ++gUpperThresholdStreak;
    } else {
      gUpperThresholdStreak = 0U;
    }
    if (gUpperThresholdStreak >= 2U) {
      gUpperThresholdStreak = 0U;
      ++gPersistent.powerCyclingCycleCount;
      gPowerCyclingPhase = POWER_PHASE_COOLING;
      requestCommit(COMMIT_REASON_CYCLE);
      emitEvent(F("CYCLE_COUNTED_PHASE_COOLING"));
    }
  } else if (gControllerState == STATE_POWER_CYCLING_COOLING) {
    gUpperThresholdStreak = 0U;
    if (gTemperature.directC <= POWER_CYCLING_LOWER_C) {
      if (gLowerThresholdStreak < 2U) ++gLowerThresholdStreak;
    } else {
      gLowerThresholdStreak = 0U;
    }
    if (gLowerThresholdStreak >= 2U) {
      gLowerThresholdStreak = 0U;
      gPowerCyclingPhase = POWER_PHASE_HEATING;
      requestCommit(COMMIT_REASON_PHASE);
      emitEvent(F("PHASE_HEATING"));
    }
  } else {
    gUpperThresholdStreak = 0U;
    gLowerThresholdStreak = 0U;
  }
}

static void determineControllerState(uint32_t nowMs) {
  (void)nowMs;
  gPreviousControllerState = gControllerState;
  if (gConfigurationFault) {
    gControllerState = STATE_CONFIGURATION_FAULT;
  } else if (gRuntimeFault != RUNTIME_FAULT_NONE) {
    gControllerState = STATE_RUNTIME_FAULT;
  } else if ((!TEST_MODE &&
              (!gEnableSwitch.qualified || !gEnableSwitch.stableOn)) ||
             !gRunRequested) {
    gControllerState = STATE_WAITING_FOR_OFF_TO_ON;
  } else {
    if (!gStartupFeedbackQualified && startupFeedbackReady()) {
      gStartupFeedbackQualified = true;
    }
    if (!gStartupFeedbackQualified) {
      gControllerState = STATE_CHECKING_NOT_READY;
    } else if (measurementModeRequested()) {
      gControllerState = STATE_MEASUREMENT_MODE;
    } else if (CONFIGURED_LT_MODE == LT_MODE_STEADY_STATE) {
      gControllerState = STATE_STEADY_STATE;
    } else {
      if (!gPowerPhaseInitialized) {
        gPowerCyclingPhase =
            (gTemperature.valid &&
             gTemperature.directC >= POWER_CYCLING_UPPER_C)
                ? POWER_PHASE_COOLING
                : POWER_PHASE_HEATING;
        gPowerPhaseInitialized = true;
      }
      gControllerState = gPowerCyclingPhase == POWER_PHASE_HEATING
                             ? STATE_POWER_CYCLING_HEATING
                             : STATE_POWER_CYCLING_COOLING;
    }
  }

  const bool wasMeasurement =
      gPreviousControllerState == STATE_MEASUREMENT_MODE;
  const bool isMeasurement = gControllerState == STATE_MEASUREMENT_MODE;
  if (wasMeasurement != isMeasurement) {
    resetPid(nowMs);
    requestCommit(COMMIT_REASON_MEASUREMENT);
    emitEvent(isMeasurement ? F("MEASUREMENT_ENTER")
                            : F("MEASUREMENT_EXIT"));
  }
}

static void commandLaser(bool controlEnable, ProfileId profileId) {
  if (!controlEnable || profileId == PROFILE_NONE) {
    // Shutdown order: stop modulation, then deassert Control Enable in the same
    // control update, with no deliberate delay.
    stopModulation();
    digitalWrite(PIN_CONTROL_ENABLE, LOW);
    gControlEnableCommanded = false;
    return;
  }
  // Startup order: Control Enable first, then modulation immediately afterward.
  if (!gControlEnableCommanded) {
    digitalWrite(PIN_CONTROL_ENABLE, HIGH);
    gControlEnableCommanded = true;
  }
  requestModulationProfile(profileId);
}

static AccountingCategory categoryForCurrentOutputs() {
  if (gControllerState == STATE_STEADY_STATE &&
      gControlEnableCommanded && gModulationCommanded) {
    return ACCOUNT_STEADY_STATE;
  }
  if (gControllerState == STATE_POWER_CYCLING_HEATING &&
      gControlEnableCommanded && gModulationCommanded) {
    return ACCOUNT_POWER_HEATING;
  }
  if (gControllerState == STATE_POWER_CYCLING_COOLING &&
      gRunRequested && (TEST_MODE || gEnableSwitch.stableOn)) {
    return ACCOUNT_POWER_COOLING;
  }
  if (gControllerState == STATE_MEASUREMENT_MODE &&
      gControlEnableCommanded && gModulationCommanded) {
    return ACCOUNT_MEASUREMENT;
  }
  return ACCOUNT_NONE;
}

static void applyControllerOutputs(uint32_t nowMs) {
  bool requestControlEnable = false;
  ProfileId requestProfile = PROFILE_NONE;
  bool forceFansFull = true;
  bool forceFansOff = false;
  bool usePid = false;
  float pidSetpointC = 0.0f;

  switch (gControllerState) {
    case STATE_STEADY_STATE:
      requestControlEnable = true;
      requestProfile = selectedLtProfileId();
      forceFansFull = STEADY_STATE_FAN_BEHAVIOR == FAN_BEHAVIOR_WIDE_OPEN;
      usePid = STEADY_STATE_FAN_BEHAVIOR == FAN_BEHAVIOR_PID;
      pidSetpointC = STEADY_STATE_SETPOINT_C;
      break;
    case STATE_POWER_CYCLING_HEATING:
      requestControlEnable = true;
      requestProfile = selectedLtProfileId();
      forceFansFull = false;
      forceFansOff = true;
      break;
    case STATE_POWER_CYCLING_COOLING:
      forceFansFull = true;
      break;
    case STATE_MEASUREMENT_MODE:
      requestControlEnable = true;
      requestProfile = PROFILE_MEASUREMENT;
      forceFansFull =
          MEASUREMENT_MODE_FAN_BEHAVIOR == FAN_BEHAVIOR_WIDE_OPEN;
      usePid = MEASUREMENT_MODE_FAN_BEHAVIOR == FAN_BEHAVIOR_PID;
      pidSetpointC = MEASUREMENT_MODE_SETPOINT_C;
      break;
    default:
      forceFansFull = true;
      break;
  }

  const ProfileId priorRequestedProfile = gRequestedProfileId;
  commandLaser(requestControlEnable, requestProfile);
  if (requestProfile != PROFILE_NONE &&
      requestProfile != priorRequestedProfile) {
    emitEvent(F("MODULATION_PROFILE_REQUESTED"));
  }

  if (gWarningActive || forceFansFull) {
    gFanRequestPercent = 100.0f;
    commandFanImmediate(true, nowMs);  // Safety/warning bypasses dwell.
  } else if (forceFansOff) {
    gFanRequestPercent = 0.0f;
    commandFanImmediate(false, nowMs);
  } else if (usePid) {
    gFanRequestPercent = updatePid(pidSetpointC, nowMs);
    commandFanWithDwell(desiredPidFanState(gFanRequestPercent, nowMs), nowMs);
  } else {
    gFanRequestPercent = 100.0f;
    commandFanImmediate(true, nowMs);
  }

  if (gControlEnableCommanded && gModulationCommanded &&
      !gLaserOperationHasBegun) {
    gLaserOperationHasBegun = true;
    emitEvent(F("LASER_OPERATION_BEGAN"));
  }
  gAccountingCategory = categoryForCurrentOutputs();
}

static void updateIndicators(uint32_t nowMs) {
  digitalWrite(PIN_ENABLE_ACTIVE_LED,
               gEnableSwitch.qualified && gEnableSwitch.stableOn ? HIGH : LOW);
  digitalWrite(PIN_LASER_OK_LED, gLaserOkRaw ? HIGH : LOW);

  bool faultLedOn = false;
  if (gConfigurationFault) {
    faultLedOn = (nowMs % 500UL) < 250UL;
  } else if (gRuntimeFault != RUNTIME_FAULT_NONE) {
    const uint8_t count = (uint8_t)gRuntimeFault;
    const uint32_t blinkSpanMs = (uint32_t)count * 400UL;
    const uint32_t cycleMs = blinkSpanMs + 1000UL;
    const uint32_t phaseMs = nowMs % cycleMs;
    faultLedOn = phaseMs < blinkSpanMs && (phaseMs % 400UL) < 200UL;
  } else if (gControllerState == STATE_CHECKING_NOT_READY) {
    faultLedOn = (nowMs % 1000UL) < 500UL;
  }
  digitalWrite(PIN_FAULT_LED, faultLedOn ? HIGH : LOW);
}

// ============================================================================
// 11. SERIAL TRACEABILITY
// ============================================================================

static ProfileId appliedProfileId() {
  uint8_t id;
  noInterrupts();
  id = gAppliedProfileIdIsr;
  interrupts();
  return (ProfileId)id;
}

static const __FlashStringHelper *activeFanStrategyName() {
  if (gWarningActive) return F("WARNING_FULL");
  if (gControllerState == STATE_POWER_CYCLING_HEATING) {
    return F("POWER_CYCLING_FANS_OFF");
  }
  if (gControllerState == STATE_POWER_CYCLING_COOLING) {
    return F("POWER_CYCLING_FULL");
  }
  if (gControllerState == STATE_STEADY_STATE) {
    return STEADY_STATE_FAN_BEHAVIOR == FAN_BEHAVIOR_PID
               ? F("PID") : F("WIDE_OPEN");
  }
  if (gControllerState == STATE_MEASUREMENT_MODE) {
    return MEASUREMENT_MODE_FAN_BEHAVIOR == FAN_BEHAVIOR_PID
               ? F("PID") : F("WIDE_OPEN");
  }
  return F("SAFE_STATE_FULL");
}

static float activeSetpointC() {
  if (gControllerState == STATE_STEADY_STATE) return STEADY_STATE_SETPOINT_C;
  if (gControllerState == STATE_MEASUREMENT_MODE) return MEASUREMENT_MODE_SETPOINT_C;
  return NAN;
}

static void printJsonString(const char *value) {
  Serial.print('"');
  while (*value) {
    const char c = *value++;
    if (c == '"' || c == '\\') Serial.print('\\');
    if ((uint8_t)c >= 0x20U) Serial.print(c);
  }
  Serial.print('"');
}

static void printJsonString(const __FlashStringHelper *value) {
  PGM_P p = reinterpret_cast<PGM_P>(value);
  Serial.print('"');
  while (true) {
    const char c = (char)pgm_read_byte(p++);
    if (c == '\0') break;
    if (c == '"' || c == '\\') Serial.print('\\');
    if ((uint8_t)c >= 0x20U) Serial.print(c);
  }
  Serial.print('"');
}

static void printJsonFloatOrNull(float value, uint8_t digits) {
  if (isfinite(value)) Serial.print(value, digits);
  else Serial.print(F("null"));
}

static void printJsonStatus(const char *type) {
  const ProfileId appliedId = appliedProfileId();
  const ResolvedProfile &applied = resolvedProfile(appliedId);
  Serial.print(F("{\"type\":")); printJsonString(type);
  Serial.print(F(",\"protocol\":1,\"elapsed_s\":"));
  Serial.print((millis() - gBootMs) / 1000UL);
  Serial.print(F(",\"state\":")); printJsonString(stateName(gControllerState));
  Serial.print(F(",\"lt_mode\":")); printJsonString(ltModeName(CONFIGURED_LT_MODE));
  Serial.print(F(",\"phase\":")); printJsonString(phaseName(gPowerCyclingPhase));
  Serial.print(F(",\"temperature_c\":"));
  printJsonFloatOrNull(gTemperature.valid ? gTemperature.directC : NAN, 3);
  Serial.print(F(",\"temperature_filtered_c\":"));
  printJsonFloatOrNull(gTemperature.filterInitialized ? gTemperature.filteredC : NAN, 3);
  Serial.print(F(",\"temperature_valid\":")); Serial.print(gTemperature.valid ? F("true") : F("false"));
  Serial.print(F(",\"setpoint_c\":")); printJsonFloatOrNull(activeSetpointC(), 2);
  Serial.print(F(",\"enable_switch\":"));
  Serial.print(gEnableSwitch.qualified && gEnableSwitch.stableOn ? F("true") : F("false"));
  Serial.print(F(",\"test_mode\":"));
  Serial.print(TEST_MODE ? F("true") : F("false"));
  Serial.print(F(",\"digital_run_request\":"));
  Serial.print(gDigitalRunRequest ? F("true") : F("false"));
  Serial.print(F(",\"run_requested\":"));
  Serial.print(gRunRequested ? F("true") : F("false"));
  Serial.print(F(",\"measurement_switch\":"));
  Serial.print((gMeasurementSwitch.qualified && gMeasurementSwitch.stableOn) || gGuiMeasurementRequest
                   ? F("true") : F("false"));
  Serial.print(F(",\"laser_ok\":")); Serial.print(gLaserOkRaw ? F("true") : F("false"));
  Serial.print(F(",\"temperature_ok\":")); Serial.print(gTemperatureOkRaw ? F("true") : F("false"));
  Serial.print(F(",\"voltage_ok\":")); Serial.print(gVoltageOkRaw ? F("true") : F("false"));
  Serial.print(F(",\"control_enable\":")); Serial.print(gControlEnableCommanded ? F("true") : F("false"));
  Serial.print(F(",\"modulation_on\":")); Serial.print(gModulationCommanded ? F("true") : F("false"));
  Serial.print(F(",\"profile\":")); printJsonString(profileIdName(appliedId));
  Serial.print(F(",\"prf_hz\":")); printJsonFloatOrNull(appliedId == PROFILE_NONE ? NAN : applied.realizedPrfHz, 3);
  Serial.print(F(",\"duty_percent\":")); printJsonFloatOrNull(appliedId == PROFILE_NONE ? NAN : applied.realizedDutyPercent, 3);
  Serial.print(F(",\"fan_on\":")); Serial.print(gFanOn ? F("true") : F("false"));
  Serial.print(F(",\"fan_request_percent\":")); Serial.print(gFanRequestPercent, 2);
  Serial.print(F(",\"warning\":")); Serial.print(gWarningActive ? F("true") : F("false"));
  Serial.print(F(",\"fault\":")); printJsonString(faultName(gRuntimeFault));
  Serial.print(F(",\"cycle_count\":")); Serial.print(gPersistent.powerCyclingCycleCount);
  Serial.print(F(",\"steady_seconds\":")); Serial.print(gPersistent.steadyStateSeconds);
  Serial.print(F(",\"heat_seconds\":")); Serial.print(gPersistent.powerCyclingHeatSeconds);
  Serial.print(F(",\"cool_seconds\":")); Serial.print(gPersistent.powerCyclingCoolSeconds);
  Serial.print(F(",\"measurement_seconds\":")); Serial.print(gPersistent.measurementModeSeconds);
  Serial.print(F(",\"eeprom_ok\":")); Serial.print(gEepromHealthy ? F("true") : F("false"));
  Serial.println('}');
}

static void printJsonReply(const char *type, const char *command,
                           bool ok, const char *reason) {
  Serial.print(F("{\"type\":")); printJsonString(type);
  Serial.print(F(",\"cmd\":")); printJsonString(command);
  Serial.print(F(",\"ok\":")); Serial.print(ok ? F("true") : F("false"));
  if (reason && reason[0]) {
    Serial.print(F(",\"reason\":")); printJsonString(reason);
  }
  Serial.println('}');
}

static char *findJsonValue(char *line, const char *key) {
  char pattern[24];
  const size_t keyLength = strlen(key);
  if (keyLength + 4U > sizeof(pattern)) return NULL;
  pattern[0] = '"';
  memcpy(pattern + 1, key, keyLength);
  pattern[keyLength + 1U] = '"';
  pattern[keyLength + 2U] = ':';
  pattern[keyLength + 3U] = '\0';
  char *value = strstr(line, pattern);
  if (!value) return NULL;
  if (strstr(value + 1, pattern) != NULL) return NULL;
  value += keyLength + 3U;
  while (*value == ' ' || *value == '\t') ++value;
  return value;
}

static bool serialJsonEnvelopeValid(const char *line) {
  bool inString = false;
  bool escaped = false;
  uint8_t depth = 0U;
  if (!line || *line != '{') return false;
  for (const char *p = line; *p; ++p) {
    const char c = *p;
    if (inString) {
      if (escaped) escaped = false;
      else if (c == '\\') escaped = true;
      else if (c == '"') inString = false;
      else if ((uint8_t)c < 0x20U) return false;
    } else if (c == '"') {
      inString = true;
    } else if (c == '{') {
      if (++depth > 1U) return false;
    } else if (c == '}') {
      if (depth == 0U) return false;
      --depth;
      if (depth == 0U && p[1] != '\0') return false;
    } else if (!(c == ':' || c == ',' || c == ' ' || c == '\t' ||
                 c == '-' || (c >= '0' && c <= '9') ||
                 (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '.')) {
      return false;
    }
  }
  return depth == 0U && !inString;
}

static bool parseJsonBool(char *value, bool &result) {
  if (strncmp(value, "true", 4U) == 0) { result = true; return true; }
  if (strncmp(value, "false", 5U) == 0) { result = false; return true; }
  return false;
}

static void handleSerialCommand(char *line, uint32_t nowMs) {
  if (!serialJsonEnvelopeValid(line)) {
    printJsonReply("ERROR", "", false, "invalid_json_object"); return;
  }
  char *cmdValue = findJsonValue(line, "cmd");
  if (!cmdValue || *cmdValue != '"') {
    printJsonReply("ERROR", "", false, "missing_cmd"); return;
  }
  ++cmdValue;
  char command[20];
  size_t i = 0U;
  while (*cmdValue && *cmdValue != '"' && i + 1U < sizeof(command)) command[i++] = *cmdValue++;
  command[i] = '\0';

  if (strcmp(command, "HELLO") == 0 || strcmp(command, "GET_STATUS") == 0) {
    printJsonReply("ACK", command, true, "");
    printJsonStatus("STATUS");
    return;
  }
  if (strcmp(command, "STOP") == 0) {
    gGuiMeasurementRequest = false;
    gDigitalRunRequest = false;
    digitalWrite(PIN_CONTROL_ENABLE, LOW);
    digitalWrite(PIN_MODULATION, LOW);
    gControlEnableCommanded = false;
    gModulationCommanded = false;
    gRunRequested = false;
    gStableEnableOffObserved = false;
    printJsonReply("ACK", command, true, "laser_outputs_requested_off");
    emitEvent(F("GUI_STOP"));
    return;
  }
  if (strcmp(command, "SET_RUN") == 0) {
    char *value = findJsonValue(line, "value");
    bool enabled = false;
    if (!value || !parseJsonBool(value, enabled)) {
      printJsonReply("ERROR", command, false, "value_must_be_boolean"); return;
    }
    gDigitalRunRequest = enabled;
    if (!enabled) {
      gRunRequested = false;
      gCheckpointScheduleActive = false;
      gStartupFeedbackQualified = false;
      gPowerPhaseInitialized = false;
      resetPid(nowMs);
      printJsonReply("ACK", command, true, "digital_run_request_off");
      return;
    }
    if ((!TEST_MODE && (!gEnableSwitch.qualified || !gEnableSwitch.stableOn)) ||
        gRuntimeFault != RUNTIME_FAULT_NONE || gConfigurationFault) {
      printJsonReply("ACK", command, true, "digital_run_request_on_waiting_for_interlocks");
      return;
    }
    beginNewRun(nowMs);
    printJsonReply("ACK", command, true, TEST_MODE
                                      ? "test_mode_run_requested"
                                      : "run_requested_both_permissions_on");
    return;
  }
  if (strcmp(command, "SET_MEASUREMENT") == 0) {
    char *value = findJsonValue(line, "value");
    bool enabled = false;
    if (!value || !parseJsonBool(value, enabled)) {
      printJsonReply("ERROR", command, false, "value_must_be_boolean"); return;
    }
    if (enabled && ((!TEST_MODE &&
                     (!gEnableSwitch.qualified || !gEnableSwitch.stableOn ||
                      !gStableEnableOffObserved)) ||
                    gRuntimeFault != RUNTIME_FAULT_NONE ||
                    gConfigurationFault)) {
      printJsonReply("ERROR", command, false, "physical_enable_or_safety_interlock"); return;
    }
    gGuiMeasurementRequest = enabled;
    resetPid(nowMs);
    printJsonReply("ACK", command, true, "");
    return;
  }
  if (strcmp(command, "SET_SETPOINT") == 0) {
    printJsonReply("ERROR", command, false, "setpoints_firmware_configured_in_protocol_v1");
    return;
  }
  printJsonReply("ERROR", command, false, "unknown_command");
}

static void pollSerialCommands(uint32_t nowMs) {
  while (Serial.available() > 0) {
    const char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      gSerialLine[gSerialLineLength] = '\0';
      if (gSerialLineLength) handleSerialCommand(gSerialLine, nowMs);
      gSerialLineLength = 0U;
    } else if (gSerialLineLength + 1U < SERIAL_LINE_BUFFER_SIZE &&
               (uint8_t)c >= 0x20U) {
      gSerialLine[gSerialLineLength++] = c;
    } else if (gSerialLineLength + 1U >= SERIAL_LINE_BUFFER_SIZE) {
      gSerialLineLength = 0U;
      printJsonReply("ERROR", "", false, "line_too_long");
    }
  }
}

static void printCsvHeader() {
  Serial.println(F(
      "record_type,elapsed_s,event_code,state,lt_mode,phase,temp_source,"
      "temp_valid,temp_direct_c,temp_filtered_c,enable_on,measurement_on,"
      "mod_switch_profile,laser_ok,temp_ok,voltage_ok,control_enable,"
      "modulation_on,applied_profile,realized_prf_hz,realized_pulse_us,"
      "realized_duty_pct,fan_behavior,fan_request_pct,fan_on,warning,fault,"
      "cycle_count,eeprom_commits,eeprom_budget_pct,steady_s,heat_s,cool_s,"
      "measurement_s,p_term_pct,i_term_pct,d_term_pct,pid_output_pct,eeprom_ok"));
}

static void printCsvFloatOrBlank(float value, uint8_t digits) {
  if (isfinite(value)) Serial.print(value, digits);
}

static void printCsvRecord(const __FlashStringHelper *recordType,
                           const __FlashStringHelper *eventCode) {
  const ProfileId appliedId = appliedProfileId();
  const ResolvedProfile &applied = resolvedProfile(appliedId);
  Serial.print(recordType); Serial.print(',');
  Serial.print((millis() - gBootMs) / 1000UL); Serial.print(',');
  Serial.print(eventCode); Serial.print(',');
  Serial.print(stateName(gControllerState)); Serial.print(',');
  Serial.print(ltModeName(CONFIGURED_LT_MODE)); Serial.print(',');
  Serial.print(phaseName(gPowerCyclingPhase)); Serial.print(',');
  Serial.print(temperatureSourceName(CONFIGURED_TEMPERATURE_SOURCE)); Serial.print(',');
  Serial.print(gTemperature.valid ? 1 : 0); Serial.print(',');
  if (gTemperature.valid) Serial.print(gTemperature.directC, 3); Serial.print(',');
  if (gTemperature.filterInitialized) Serial.print(gTemperature.filteredC, 3); Serial.print(',');
  Serial.print(gEnableSwitch.qualified && gEnableSwitch.stableOn ? 1 : 0); Serial.print(',');
  Serial.print(gMeasurementSwitch.qualified && gMeasurementSwitch.stableOn ? 1 : 0); Serial.print(',');
  Serial.print(profileIdName(selectedLtProfileId())); Serial.print(',');
  Serial.print(gLaserOkRaw ? 1 : 0); Serial.print(',');
  Serial.print(gTemperatureOkRaw ? 1 : 0); Serial.print(',');
  Serial.print(gVoltageOkRaw ? 1 : 0); Serial.print(',');
  Serial.print(gControlEnableCommanded ? 1 : 0); Serial.print(',');
  Serial.print(gModulationCommanded ? 1 : 0); Serial.print(',');
  Serial.print(profileIdName(appliedId)); Serial.print(',');
  if (appliedId != PROFILE_NONE) printCsvFloatOrBlank(applied.realizedPrfHz, 3); Serial.print(',');
  if (appliedId != PROFILE_NONE) printCsvFloatOrBlank(applied.realizedPulseWidthUs, 3); Serial.print(',');
  if (appliedId != PROFILE_NONE) printCsvFloatOrBlank(applied.realizedDutyPercent, 3); Serial.print(',');
  Serial.print(activeFanStrategyName()); Serial.print(',');
  Serial.print(gFanRequestPercent, 2); Serial.print(',');
  Serial.print(gFanOn ? 1 : 0); Serial.print(',');
  Serial.print(gWarningActive ? 1 : 0); Serial.print(',');
  Serial.print(faultName(gRuntimeFault)); Serial.print(',');
  Serial.print(gPersistent.powerCyclingCycleCount); Serial.print(',');
  Serial.print(gPersistent.sequence); Serial.print(',');
  Serial.print(eepromBudgetUsedPercent(), 3); Serial.print(',');
  Serial.print(gPersistent.steadyStateSeconds); Serial.print(',');
  Serial.print(gPersistent.powerCyclingHeatSeconds); Serial.print(',');
  Serial.print(gPersistent.powerCyclingCoolSeconds); Serial.print(',');
  Serial.print(gPersistent.measurementModeSeconds); Serial.print(',');
  Serial.print(gPid.pTermPercent, 3); Serial.print(',');
  Serial.print(gPid.iTermPercent, 3); Serial.print(',');
  Serial.print(gPid.dTermPercent, 3); Serial.print(',');
  Serial.print(gPid.outputPercent, 3); Serial.print(',');
  Serial.println(gEepromHealthy ? 1 : 0);
}

static void emitEvent(const __FlashStringHelper *eventCode) {
  if (CONFIGURED_SERIAL_FORMAT == SERIAL_CSV) printCsvRecord(F("EVENT"), eventCode);
}

static void printResolvedProfile(const __FlashStringHelper *label,
                                 ProfileId id) {
  const ModulationProfile &requested = configuredProfile(id);
  const ResolvedProfile &realized = resolvedProfile(id);
  Serial.print(F("  ")); Serial.print(label);
  Serial.print(F(": type=")); Serial.print(profileTypeName(requested.type));
  if (requested.type != MODULATION_CW) {
    Serial.print(F(" | requested_prf=")); Serial.print(realized.requestedPrfHz, 3);
    Serial.print(F(" Hz | realized_prf=")); Serial.print(realized.realizedPrfHz, 3);
    Serial.print(F(" Hz | requested_pulse=")); Serial.print(realized.requestedPulseWidthUs, 3);
    Serial.print(F(" us | realized_pulse=")); Serial.print(realized.realizedPulseWidthUs, 3);
    Serial.print(F(" us | realized_duty=")); Serial.print(realized.realizedDutyPercent, 3);
    Serial.print(F(" % | prf_error=")); Serial.print(realized.prfErrorPercent, 4);
    Serial.print(F(" % | pulse_error=")); Serial.print(realized.pulseErrorPercent, 4);
    Serial.print(F(" %"));
  }
  Serial.println();
}

static void printConfigurationSummary() {
  if (CONFIGURED_SERIAL_FORMAT == SERIAL_HUMAN_READABLE) return;
  if (CONFIGURED_SERIAL_FORMAT == SERIAL_CSV) {
    printCsvRecord(F("EVENT"), F("CONFIGURATION_SUMMARY"));
    return;
  }
  Serial.println(F("=== Validated run configuration ==="));
  Serial.print(F("  LT Mode: ")); Serial.println(ltModeName(CONFIGURED_LT_MODE));
  Serial.print(F("  Temperature source: "));
  Serial.println(temperatureSourceName(CONFIGURED_TEMPERATURE_SOURCE));
  Serial.print(F("  Active Mod Switch profile: "));
  Serial.println(profileIdName(selectedLtProfileId()));
  printResolvedProfile(F("LT profile 1"), PROFILE_LT_1);
  printResolvedProfile(F("LT profile 2"), PROFILE_LT_2);
  printResolvedProfile(F("Measurement profile"), PROFILE_MEASUREMENT);
  Serial.print(F("  Steady-State fan behavior: "));
  Serial.print(fanBehaviorName(STEADY_STATE_FAN_BEHAVIOR));
  Serial.print(F(" | setpoint=")); Serial.print(STEADY_STATE_SETPOINT_C, 2);
  Serial.println(F(" C"));
  Serial.print(F("  Measurement fan behavior: "));
  Serial.print(fanBehaviorName(MEASUREMENT_MODE_FAN_BEHAVIOR));
  Serial.print(F(" | setpoint=")); Serial.print(MEASUREMENT_MODE_SETPOINT_C, 2);
  Serial.println(F(" C"));
  Serial.print(F("  Power Cycling: lower=")); Serial.print(POWER_CYCLING_LOWER_C, 2);
  Serial.print(F(" C | upper=")); Serial.print(POWER_CYCLING_UPPER_C, 2);
  Serial.println(F(" C"));
  Serial.print(F("  Limits: warning=")); Serial.print(TEMPERATURE_WARNING_C, 2);
  Serial.print(F(" C | high-high=")); Serial.print(TEMPERATURE_HIGH_HIGH_C, 2);
  Serial.print(F(" C | valid=")); Serial.print(SENSOR_VALID_MIN_C, 2);
  Serial.print(F(" to ")); Serial.print(SENSOR_VALID_MAX_C, 2);
  Serial.println(F(" C"));
  Serial.print(F("  PID: Kp=")); Serial.print(PID_KP_PERCENT_PER_C, 3);
  Serial.print(F(" %/C | Ti=")); Serial.print(PID_INTEGRAL_TIME_S, 2);
  Serial.print(F(" s | Kd=")); Serial.print(PID_KD_PERCENT_S_PER_C, 3);
  Serial.print(F(" %*s/C | bias=")); Serial.print(PID_BIAS_PERCENT, 2);
  Serial.println(F(" %"));
}

static void printHumanStatus() {
  const ProfileId appliedId = appliedProfileId();
  const ResolvedProfile &applied = resolvedProfile(appliedId);
  Serial.print(F("[STATUS] elapsed_s=")); Serial.print((millis() - gBootMs) / 1000UL);
  Serial.print(F(" s | state=")); Serial.print(stateName(gControllerState));
  Serial.print(F(" | LT_mode=")); Serial.print(ltModeName(CONFIGURED_LT_MODE));
  Serial.print(F(" | phase=")); Serial.println(phaseName(gPowerCyclingPhase));

  Serial.print(F("  Temperature: source="));
  Serial.print(temperatureSourceName(CONFIGURED_TEMPERATURE_SOURCE));
  Serial.print(F(" | valid=")); Serial.print(gTemperature.valid ? F("YES") : F("NO"));
  Serial.print(F(" | direct="));
  if (gTemperature.valid) Serial.print(gTemperature.directC, 3); else Serial.print(F("N/A"));
  Serial.print(F(" C | filtered="));
  if (gTemperature.filterInitialized) Serial.print(gTemperature.filteredC, 3);
  else Serial.print(F("N/A"));
  Serial.println(F(" C"));
  if (CONFIGURED_TEMPERATURE_SOURCE == TEMPERATURE_SOURCE_THERMISTOR) {
    Serial.print(F("  Thermistor: ADC=")); Serial.print(gTemperature.thermistorAdc);
    Serial.print(F(" count | resistance=")); Serial.print(gTemperature.thermistorOhms, 1);
    Serial.println(F(" ohm"));
  } else {
    Serial.print(F("  PWM temperature: duty=")); Serial.print(gTemperature.pwmDutyPercent, 3);
    Serial.print(F(" % | frequency=")); Serial.print(gTemperature.pwmFrequencyHz, 3);
    Serial.print(F(" Hz | age=")); Serial.print(gTemperature.pwmAgeMs);
    Serial.print(F(" ms | valid_cycles=")); Serial.print(gTemperature.pwmValidCycles);
    Serial.print(F(" count | rejected_cycles=")); Serial.println(gTemperature.pwmRejectedCycles);
  }

  Serial.print(F("  Switches: Enable="));
  Serial.print(gEnableSwitch.qualified && gEnableSwitch.stableOn ? F("ON") : F("OFF"));
  Serial.print(F(" | Measurement="));
  Serial.print(gMeasurementSwitch.qualified && gMeasurementSwitch.stableOn ? F("ON") : F("OFF"));
  Serial.print(F(" | Mod_Switch=")); Serial.println(profileIdName(selectedLtProfileId()));
  Serial.print(F("  Laser status: Laser_OK=")); Serial.print(gLaserOkRaw ? F("HIGH") : F("LOW"));
  Serial.print(F(" | Temperature_OK=")); Serial.print(gTemperatureOkRaw ? F("HIGH") : F("LOW"));
  Serial.print(F(" | Voltage_OK=")); Serial.println(gVoltageOkRaw ? F("HIGH") : F("LOW"));

  Serial.print(F("  Commands: Control_Enable="));
  Serial.print(gControlEnableCommanded ? F("ON") : F("OFF"));
  Serial.print(F(" | Modulation=")); Serial.print(gModulationCommanded ? F("ON") : F("OFF"));
  Serial.print(F(" | requested_profile=")); Serial.print(profileIdName(gRequestedProfileId));
  Serial.print(F(" | applied_profile=")); Serial.println(profileIdName(appliedId));
  if (appliedId != PROFILE_NONE) {
    Serial.print(F("  Realized modulation: PRF=")); Serial.print(applied.realizedPrfHz, 3);
    Serial.print(F(" Hz | pulse_width=")); Serial.print(applied.realizedPulseWidthUs, 3);
    Serial.print(F(" us | duty=")); Serial.print(applied.realizedDutyPercent, 3);
    Serial.println(F(" %"));
  }

  Serial.print(F("  Fan: behavior=")); Serial.print(activeFanStrategyName());
  Serial.print(F(" | request=")); Serial.print(gFanRequestPercent, 2);
  Serial.print(F(" % | command=")); Serial.println(gFanOn ? F("ON") : F("OFF"));
  Serial.print(F("  PID: setpoint="));
  const float setpoint = activeSetpointC();
  if (isfinite(setpoint)) Serial.print(setpoint, 3); else Serial.print(F("N/A"));
  Serial.print(F(" C | P=")); Serial.print(gPid.pTermPercent, 3);
  Serial.print(F(" % | I=")); Serial.print(gPid.iTermPercent, 3);
  Serial.print(F(" % | D=")); Serial.print(gPid.dTermPercent, 3);
  Serial.print(F(" % | output=")); Serial.print(gPid.outputPercent, 3);
  Serial.println(F(" %"));

  Serial.print(F("  Safety: warning=")); Serial.print(gWarningActive ? F("ACTIVE") : F("NONE"));
  Serial.print(F(" | configuration_fault=")); Serial.print(gConfigurationFault ? F("YES") : F("NO"));
  Serial.print(F(" | runtime_fault=")); Serial.println(faultName(gRuntimeFault));
  Serial.print(F("  Persistent: cycle_count=")); Serial.print(gPersistent.powerCyclingCycleCount);
  Serial.print(F(" count | lifetime_EEPROM_commits=")); Serial.print(gPersistent.sequence);
  Serial.print(F(" count | budget_used=")); Serial.print(eepromBudgetUsedPercent(), 3);
  Serial.print(F(" % | planning_limit=")); Serial.print(EEPROM_PLANNING_LIMIT);
  Serial.print(F(" commits | EEPROM_health=")); Serial.println(gEepromHealthy ? F("OK") : F("WRITE_FAIL"));
  Serial.print(F("  Times: Steady-State=")); Serial.print(gPersistent.steadyStateSeconds);
  Serial.print(F(" s | Heat-Up=")); Serial.print(gPersistent.powerCyclingHeatSeconds);
  Serial.print(F(" s | Cooldown=")); Serial.print(gPersistent.powerCyclingCoolSeconds);
  Serial.print(F(" s | Measurement=")); Serial.print(gPersistent.measurementModeSeconds);
  Serial.println(F(" s"));
}

static void printScheduledStatusIfDue(uint32_t nowMs) {
  if (!deadlineReached(nowMs, gNextSerialStatusMs)) return;
  do {
    gNextSerialStatusMs += SERIAL_STATUS_INTERVAL_MS;
  } while (deadlineReached(nowMs, gNextSerialStatusMs));
  printJsonStatus("STATUS");
}

static bool measurementModeRequested() {
  return (gMeasurementSwitch.qualified && gMeasurementSwitch.stableOn) ||
         gGuiMeasurementRequest;
}

/*
  Legacy human diagnostics are retained for bench-only fallback, but GUI builds
  select machine-readable JSON. Keep this guard if a technician enables the
  legacy setting during isolated controller checks.
*/
// ============================================================================
// 12. SETUP AND NONBLOCKING MAIN LOOP
// ============================================================================

static void emitStateTransitionIfChanged() {
  if (gControllerState == gPreviousControllerState) return;
  switch (gControllerState) {
    case STATE_WAITING_FOR_OFF_TO_ON: emitEvent(F("STATE_WAITING_FOR_OFF_TO_ON")); break;
    case STATE_CHECKING_NOT_READY: emitEvent(F("STATE_CHECKING_NOT_READY")); break;
    case STATE_STEADY_STATE: emitEvent(F("STATE_STEADY_STATE")); break;
    case STATE_POWER_CYCLING_HEATING: emitEvent(F("STATE_POWER_CYCLING_HEATING")); break;
    case STATE_POWER_CYCLING_COOLING: emitEvent(F("STATE_POWER_CYCLING_COOLING")); break;
    case STATE_MEASUREMENT_MODE: break;
    case STATE_CONFIGURATION_FAULT: emitEvent(F("STATE_CONFIGURATION_FAULT")); break;
    case STATE_RUNTIME_FAULT: emitEvent(F("STATE_RUNTIME_FAULT")); break;
    case STATE_POWER_UP_SAFE: break;
  }
}

void setup() {
#if defined(ARDUINO_ARCH_AVR)
  MCUSR = 0U;
  wdt_disable();
#elif defined(ARDUINO_ARCH_RENESAS)
  // Renesas watchdog is initialized below after the safe outputs are set.
#endif
  initializeSafeOutputs();

  pinMode(PIN_ENABLE_SWITCH, INPUT_PULLUP);
  pinMode(PIN_MEASUREMENT_SWITCH, INPUT_PULLUP);
  pinMode(PIN_MOD_SWITCH, INPUT_PULLUP);
  pinMode(PIN_THERMISTOR, INPUT);
  pinMode(PIN_LASER_OK, INPUT);
  pinMode(PIN_TEMPERATURE_OK, INPUT);
  pinMode(PIN_VOLTAGE_OK, INPUT);
  pinMode(PIN_PWM_TEMPERATURE, INPUT);

  Serial.begin(115200UL);
  // Deliberately do not wait for Serial; the controller must run headless.

  gBootMs = millis();
  gLastAccountingMs = gBootMs;
  gNextSensorUpdateMs = gBootMs;
  gNextSerialStatusMs = gBootMs;
  gFanLastChangeMs = gBootMs;
  gFanWindowStartMs = gBootMs;

  initializeDebouncedSwitch(gEnableSwitch, PIN_ENABLE_SWITCH, gBootMs);
  initializeDebouncedSwitch(gMeasurementSwitch, PIN_MEASUREMENT_SWITCH, gBootMs);
  initializeDebouncedSwitch(gModSwitch, PIN_MOD_SWITCH, gBootMs);

  gLaserOkRaw = digitalRead(PIN_LASER_OK) == HIGH;
  gTemperatureOkRaw = digitalRead(PIN_TEMPERATURE_OK) == HIGH;
  gVoltageOkRaw = digitalRead(PIN_VOLTAGE_OK) == HIGH;
  gPwmIsrLineHigh = digitalRead(PIN_PWM_TEMPERATURE) == HIGH;
  if (CONFIGURED_TEMPERATURE_SOURCE == TEMPERATURE_SOURCE_LASER_PWM) {
    attachInterrupt(digitalPinToInterrupt(PIN_PWM_TEMPERATURE),
                    pwmTemperatureEdgeIsr, CHANGE);
  }

  gConfigurationFault = !validateConfiguration();
  initializePersistentData();
  resetPid(gBootMs);
  gControllerState = gConfigurationFault
                         ? STATE_CONFIGURATION_FAULT
                         : STATE_WAITING_FOR_OFF_TO_ON;
  gPreviousControllerState = gControllerState;

  Serial.println(F("{\"type\":\"HELLO\",\"protocol\":1,\"firmware\":\"LowPower_Laser_Controller\"}"));
  emitEvent(F("BOOT_SAFE"));
  if (gEepromRecoveryOccurred) {
    emitEvent(F("EEPROM_RECOVERY_INITIALIZED"));
  }
  if (gConfigurationFault) {
    emitEvent(F("CONFIGURATION_FAULT"));
  }

  updateIndicators(gBootMs);
#if defined(ARDUINO_ARCH_AVR)
  wdt_enable(WDTO_4S);
#elif defined(ARDUINO_ARCH_RENESAS)
  WDT.begin(4000UL);
#endif
}

void loop() {
  const uint32_t nowMs = millis();
  pollSerialCommands(nowMs);
  accumulateOperatingTime(nowMs);

  updateDebouncedSwitch(gEnableSwitch, PIN_ENABLE_SWITCH, nowMs);
  updateDebouncedSwitch(gMeasurementSwitch, PIN_MEASUREMENT_SWITCH, nowMs);
  updateDebouncedSwitch(gModSwitch, PIN_MOD_SWITCH, nowMs);
  if (!TEST_MODE && (!gEnableSwitch.qualified || !gEnableSwitch.stableOn)) {
    gGuiMeasurementRequest = false;
  }
  gLaserOkRaw = digitalRead(PIN_LASER_OK) == HIGH;
  gTemperatureOkRaw = digitalRead(PIN_TEMPERATURE_OK) == HIGH;
  gVoltageOkRaw = digitalRead(PIN_VOLTAGE_OK) == HIGH;

  updateTemperatureIfDue(nowMs);
  refreshPwmFreshness(nowMs);

  // Required priority: record a qualifying upper-threshold event before
  // same-loop faults, Enable OFF, or Measurement Mode override decisions.
  processPowerCyclingThresholds();
  evaluateWarningAndTemperatureFaults();
  evaluateLaserStatusFaults(nowMs);
  handleEnableSwitch(nowMs);

  determineControllerState(nowMs);
  emitStateTransitionIfChanged();
  applyControllerOutputs(nowMs);
  updateIndicators(nowMs);

  updatePeriodicCheckpoint(nowMs);
  if (gCommitReasonsThisLoop != COMMIT_REASON_NONE) {
    const uint16_t reasons = gCommitReasonsThisLoop;
    gCommitReasonsThisLoop = COMMIT_REASON_NONE;
    if (!commitPersistentData()) {
      emitEvent(F("EEPROM_WRITE_FAIL"));
    } else if ((reasons & COMMIT_REASON_RECOVERY) != 0U) {
      emitEvent(F("EEPROM_RECOVERY_COMMIT_OK"));
    }
  }

  printScheduledStatusIfDue(nowMs);
#if defined(ARDUINO_ARCH_AVR)
  wdt_reset();
#elif defined(ARDUINO_ARCH_RENESAS)
  WDT.refresh();
#endif
}
