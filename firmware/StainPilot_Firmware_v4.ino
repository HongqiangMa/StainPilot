/*
================================================================================
  StainPilot Firmware v4 - Dual-Profile Full-Range PID Temperature Control
================================================================================

  READ THIS FIRST
  ---------------
  This sketch is the firmware for the StainPilot automated staining/fluidics
  controller. It is intended for the Arduino Nano Every / ATmega4809 board.

  The PC GUI sends high-level text commands through USB serial, such as:
      Device?
      STATUS?
      HW?
      CH:1-3
      VOL:500
      TEMP:37
      H:30
      C:60
      STOP

  The firmware handles the low-level hardware details:
      - linear actuator signal generation
      - syringe-volume calibration and feedback checking
      - ST3215 serial-bus valve motor control
      - DS18B20 temperature sensing
      - bidirectional TEC / fan thermal control
      - safety state machine, errors, emergency stop, watchdog, and EEPROM

  TEMPERATURE-CONTROL SUMMARY
  ---------------------------
  This firmware uses full-range signed PID control from the first valid
  temperature measurement after TEMP:xx is accepted; there is no separate
  RAMP/acquisition stage. Positive signed TEC power denotes heating, negative
  signed power denotes cooling, and 0% denotes TEC off.

  Two gain profiles are used. The profile is selected from the sign of the
  interpolated equilibrium-power seed for the requested target, not from the
  instantaneous PID output. This keeps the intended heating/cooling tuning even
  when the controller briefly reverses TEC direction to brake an overshoot.

  Manual open-loop H:xx heating and C:xx cooling commands are retained as
  system-identification tools. H:0 or C:0 stops the respective manual override
  and starts fan cooldown. Normal temperature control should use TEMP:xx.

  Commanded temperature targets are limited to 4-95 C. Measured temperatures
  at or below 0 C or at or above 105 C trigger hard thermal shutdown.


  ------------------------------------------------------------------------------
  1. Arduino IDE setup
  ------------------------------------------------------------------------------

  Board:
      Arduino Nano Every

  Required libraries:
      Servo
      SCServo
      OneWire
      DallasTemperature
      EEPROM

  How to install libraries in Arduino IDE:
      Sketch -> Include Library -> Manage Libraries...
      Search and install:
          OneWire
          DallasTemperature
          SCServo

  Folder naming rule:
      Arduino IDE prefers the .ino file to be inside a folder with the same name.
      For example:

          StainPilot_Firmware_v4_DualPID_FullRange_MEAS_C_H/
              StainPilot_Firmware_v4_DualPID_FullRange_MEAS_C_H.ino

  Serial Monitor settings for manual testing:
      Baud rate: 115200
      Line ending: Newline or Both NL & CR


  ------------------------------------------------------------------------------
  2. Pin map used by this firmware
  ------------------------------------------------------------------------------

  Linear actuator:
      D5  -> actuator control signal
      A0  -> actuator analog position feedback

  Temperature sensor:
      D2  -> DS18B20 data pin
      Note: DS18B20 normally needs a pull-up resistor on the data line.

  TEC / fan driver control:
      D7  -> TEC enable
      D6  -> TEC direction / PWM side 1
      D10 -> TEC direction / PWM side 2, standard Arduino PWM
      D9  -> temperature fan ON/OFF control (LOW = OFF, HIGH = ON)

  ST3215 serial-bus valve servos:
      Serial1 is used for the ST3215 servo bus.
      On Nano Every, Serial is USB serial for the GUI, and Serial1 is the
      hardware UART pins for external serial devices.

  Important hardware safety note:
      Do NOT connect TEC, motors, or high-current loads directly to Arduino pins.
      Use suitable driver boards, MOSFETs, H-bridges, power supplies, common
      ground wiring, fuses/current limits, and flyback/protection as appropriate.


  ------------------------------------------------------------------------------
  3. Servo IDs and valve channels
  ------------------------------------------------------------------------------

  This firmware assumes two ST3215 valve/selector servos.

      SERVO_ID_CH1 controls logical valve group 1.
      SERVO_ID_CH2 controls logical valve group 2.

  The IDs in the code must match the IDs programmed into the real ST3215 motors.
  If your two motors are configured as ID 1 and ID 2, set:

      const int SERVO_ID_CH1 = 1;
      const int SERVO_ID_CH2 = 2;

  If the firmware cannot read a servo position, HW? and SELFTEST will report the
  valve as missing.


  ------------------------------------------------------------------------------
  4. Syringe / actuator calibration concept
  ------------------------------------------------------------------------------

  The GUI sends volume commands in microliters:

      VOL:500

  The firmware maps this target volume to an actuator pulse width in microseconds.
  It then checks the actuator's analog feedback and converts the raw analog value
  back to microliters.

  Important calibration constants:
      activeMaxVolumeUL        -> syringe capacity, e.g. 1000 or 5000 uL
      activeRawAtMinVolumeUL   -> raw feedback measured at 0 uL
      activeRawAtMaxVolumeUL   -> raw feedback measured at max volume

  Calibration workflow example for a 5000 uL syringe:
      1. Send CAL:UNLOCK
      2. Move actuator to the true 0 uL position, then send RAW?
      3. Record the returned raw value as RAW_MIN
      4. Move actuator to the true 5000 uL position, then send RAW?
      5. Record the returned raw value as RAW_MAX
      6. Send CAL:CAP=5000
      7. Send CAL:PRIM=<measured_line_priming_volume_uL>
      8. Send CAL:RAW_MIN=<measured_0uL_raw>
      9. Send CAL:RAW_MAX=<measured_5000uL_raw>
      10. Send CAL:SAVE
      11. Send CAL:LOCK

  Example:
      CAL:UNLOCK
      CAL:CAP=5000
      CAL:PRIM=200
      CAL:RAW_MIN=677.2
      CAL:RAW_MAX=245.5
      CAL:SAVE
      CAL:LOCK


  ------------------------------------------------------------------------------
  5. Command style
  ------------------------------------------------------------------------------

  This firmware uses three simple command types:

      Query command:   COMMAND?
      Set command:     COMMAND:value
      Action command:  COMMAND

  Examples:
      TEMP?       asks for current temperature state
      TEMP:37     sets target temperature to 37 C
      STOP        immediately enters safe stop state

  Older query forms such as VOL:? and CH:? are still accepted for compatibility,
  but the preferred style is VOL? and CH?.


  ------------------------------------------------------------------------------
  6. Normal command examples
  ------------------------------------------------------------------------------

      Device?       -> StainPilot
      FW?           -> firmware version
      HW?           -> hardware presence/configuration list
      LINK?         -> configured valve-1 linking channel
      STATUS?       -> full machine-readable status
      PING          -> PONG

      CH:1-3        -> move valve group 1 to channel 3
      CH:2-5        -> move valve group 2 to channel 5, then link group 1 to CH2
      CH?           -> query current valve channels

      VOL:500       -> move syringe actuator to 500 uL
      VOL?          -> query current syringe volume feedback
      RAW?          -> query raw actuator feedback for calibration/debugging
      CAP?          -> query active syringe capacity
      PRIM?         -> query calibrated reagent-line priming volume

      TEMP:37       -> enable temperature control at 37 C
      TEMP:OFF      -> disable temperature control; fan cooldown continues
      TEMP?         -> query temperature-control state
      H:xx          -> manual open-loop heating at xx% continuously (0-100%)
      H:0           -> stop manual heating and start fan cooldown
      H?            -> query manual-heating state
      C:xx          -> manual open-loop cooling at xx% continuously (0-100%)
      C:0           -> stop manual cooling and start fan cooldown
      C?            -> query manual-cooling state
      MEAS          -> request one non-blocking temperature measurement
      MEAS:ON       -> debug stream: measure every second and report temperature
                       plus signed TEC PWM duty cycle
      MEAS:OFF      -> stop the one-second debug measurement stream

      SHAKE:30      -> placeholder; currently returns shaker-missing warning
      TIME:600      -> start firmware incubation timer; emits INCUBATION_DONE

      STOP          -> emergency stop
      ABORT         -> same as STOP
      RESET         -> recover from STOPPED or ERROR state when safe
      CLEAR_ERR     -> clear last error/warning text


  ------------------------------------------------------------------------------
  7. State-machine concept
  ------------------------------------------------------------------------------

  This firmware uses three related states:

      System state:
          NORMAL, STOPPED, ERROR

      Motion state:
          IDLE, MOVING_VOLUME, MOVING_VALVE

      Thermal state:
          OFF, CONTROLLING, FAN_COOLDOWN, ERROR

  Why split the states?
      Valve/syringe movement is a protocol barrier: the next fluidic step should
      not run until the requested motion is confirmed.

      Temperature control is a background process: it should keep updating while
      the firmware still accepts STOP, STATUS?, TEMP?, and other safe commands.


  ------------------------------------------------------------------------------
  8. Safety notes
  ------------------------------------------------------------------------------

  - STOP/ABORT disables active motion and thermal outputs and enters STOPPED.
  - Fatal hardware errors enter ERROR and place outputs into a safer state.
  - Commanded temperature targets are limited to 4-95 C. Measured temperatures outside the 0-105 C safety window trigger hard shutdown.
  - The watchdog helps recover from firmware lockups.
  - Direct LA: and ST3215: motion commands are available without CAL:UNLOCK in
    this release. Calibration-changing commands remain protected.
  - Before real overnight experiments, test all commands with the device empty
    and then with water before using biological samples or expensive reagents.


  ------------------------------------------------------------------------------
  9. Suggested manual test sequence after uploading
  ------------------------------------------------------------------------------

      Device?
      FW?
      PING
      MEM?
      RESET_REASON?
      HW?
      STATUS?
      CAP?
      RAW?
      VOL?
      CH?
      TEMP?
      SELFTEST

  Then test motion carefully:
      CH:1-1
      CH:1-2
      VOL:0
      VOL:100
      VOL?
      STOP
      RESET

  Then test temperature only if the DS18B20 and TEC driver are wired correctly:
      TEMP?
      MEAS
      H:10
      H:0
      C:10
      C:0
      TEMP:25
      STATUS?
      TEMP:OFF

================================================================================
*/

#include <Servo.h>
#include <SCServo.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <EEPROM.h>
#include <avr/wdt.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>

#if !defined(__AVR_ATmega4809__)
#error "This firmware targets the Arduino Nano Every / ATmega4809. Select Arduino Nano Every before compiling."
#endif

/*
  StainPilot Firmware v4 - Dual-Profile Full-Range PID Temperature Control hardened state-machine version
  Board: Arduino Nano Every

  Purpose
  -------
  This firmware controls the StainPilot automated staining / fluidic channel
  switching module. The GUI sends high-level serial commands and the firmware
  owns the hardware-specific pin control, calibration, feedback checking and
  safety behavior.

  Major v4 temperature-control behavior
  -------------------------------------
  - Removes the initial RAMP/step-power stage completely.
  - Signed PID controls the TEC from the first valid temperature measurement.
  - Uses calibrated equilibrium-power feedforward seeds: 4 C = -71.2%,
    37 C = +11.5%, 45 C = +20.0%, 60 C = +33.6%,
    80 C = +57.3%, and 95 C = +74.7%.
  - PID output is free to command continuously from -100% cooling to +100% heating.
  - Uses derivative-on-measurement to reduce overshoot without setpoint derivative kick.
  - Includes output saturation and integral anti-windup.
  - PID equilibrium/integral baseline is retained in RAM for repeated use of the same target.
  - H:xx heating and C:xx cooling are retained for open-loop system-identification tests.
  - Temperature-control decisions run every 2 seconds.
  - PI? reports PID activity, learned baseline power, D-rate/D-term, and current PID output.
  - Commanded temperature targets are limited to 4-95 C.
  - Measured temperature outside the 0-105 C safety window triggers hard shutdown.
  - TEMP/SHAKE/TIME/CAL-changing commands are blocked while STOPPED or ERROR.
  - STOP turns off TEC immediately but keeps fan cooldown if thermal hardware was active.
  - Long malformed serial lines are discarded until newline after CMD_TOO_LONG.
  - RESET re-checks actuator feedback and valve servos before returning to NORMAL.
  - CLEAR_ERR no longer erases fatal error text while SYSTEM_ERROR is active.
  - Valve feedback checks are less aggressive to reduce false CH_FB failures.
  - Calibration save now rejects unsafe raw-min/raw-max separation.
  - Actuator PWM remains attached because this actuator needs PWM to hold/control position.
  - STOP/ERROR now command the feedback-estimated current actuator position instead of detaching.

  This Nano Every-hardened version removes Arduino String from command parsing
  and state storage, adds a watchdog, board guard, EEPROM version/CRC, EEPROM
  update-style writes, QUIET/VERBOSE serial modes, MEM? and RESET_REASON?
  diagnostics, and safer startup behavior for long unattended runs.

  Command style
  -------------
    Set command:      COMMAND:value
    Query command:    COMMAND?
    Action command:   COMMAND

  Main commands
  -------------
    Device?     -> StainPilot
    FW?         -> FW:StainPilot_v4
    HW?         -> detected actuator, valve, and temperature-sensor status
    STATUS?     -> current state, volume, channel, temperature and last errors
    CAP?        -> active syringe capacity in uL
    PRIM?       -> calibrated reagent-line priming volume in uL

    VOL:xxx     -> move syringe actuator to xxx uL; reply after feedback confirmation
    VOL?        -> query current volume feedback
    CH:1-x      -> move valve set 1 to channel x; reply after feedback confirmation
    CH:2-x      -> move valve set 2 to channel x and link valve set 1 to channel 2
    CH?         -> query valve positions
    LINK?       -> configured valve-1 linking channel, for example LINK:1-2

    TEMP:xx     -> set target temperature in C and enable control
    TEMP:OFF    -> disable temperature control; fan cooldown remains active
    TEMP?       -> query temperature-control state
    H:xx        -> manual open-loop heating at xx% continuously (0-100%)
    H:0         -> stop manual heating and start fan cooldown
    H?          -> query manual-heating state
    C:xx        -> manual open-loop cooling at xx% continuously (0-100%)
    C:0         -> stop manual cooling and start fan cooldown
    C?          -> query manual-cooling state
    PI?         -> query PID status
    MEAS        -> one immediate temperature measurement; kept for compatibility
    MEAS:ON     -> debug stream at one-second intervals
    MEAS:OFF    -> stop the debug stream

    SHAKE:xx    -> placeholder for future shaker hardware
    SHAKE?      -> query shaker state
    TIME:xxx    -> start firmware incubation timer; emits INCUBATION_DONE
    TIME?       -> query stored incubation time

    RAW?        -> raw actuator analog feedback for calibration
    LA:xxx      -> debug: direct actuator signal in us; no CAL unlock required
    ST3215:x-xxx   -> debug: move ST3215 servo ID x to raw position; no CAL unlock required

    STOP        -> emergency stop
    ABORT       -> emergency stop alias
    RESET       -> clear STOPPED/ERROR state and return to IDLE if hardware is safe
    CLEAR_ERR   -> clear last warning/error text without changing hardware
    PING        -> PONG
    ERR?        -> last error
    WARN?       -> last warning
    SELFTEST    -> active hardware self-test
    MEM?        -> approximate free SRAM in bytes
    RESET_REASON? / BOOT? -> reset flags captured at startup
    QUIET       -> suppress periodic automatic telemetry
    VERBOSE     -> allow periodic automatic telemetry
    MODE?       -> query QUIET/VERBOSE mode

    CAL?        -> print active calibration
    CAL:UNLOCK  -> unlock calibration-changing commands temporarily
    CAL:LOCK    -> lock calibration-changing commands
    CAL:CAP=x   -> set active syringe capacity in uL, requires CAL:UNLOCK
    CAL:PRIM=x  -> set reagent-line priming volume in uL, requires CAL:UNLOCK
    CAL:RAW_MIN=x / CAL:RAW_MAX=x -> set feedback calibration, requires CAL:UNLOCK
    CAL:SAVE    -> save calibration to EEPROM, requires CAL:UNLOCK
    CAL:DEFAULTS-> restore default calibration, requires CAL:UNLOCK

  Legacy compatibility
  --------------------
  VOL:?, CH:? and RAW:? are still accepted, but VOL?, CH? and RAW? are the
  preferred query forms.
*/


// ============================================================================
// Serial communication settings
// ============================================================================

#define PC_SERIAL Serial

const long PC_BAUD  = 115200;
const long ST3215_BAUD = 1000000;

const char DEVICE_NAME[]      = "StainPilot";
const char FIRMWARE_VERSION[] = "StainPilot_v4";
const int SERIAL_BUFFER_MAX_LEN = 80;
const int ERROR_TEXT_MAX_LEN = 32;
const int COMMAND_SAVE_MAX_LEN = 20;


// ============================================================================
// T16 linear actuator configuration
// ============================================================================

// Linear actuator control and analog feedback pins.
// ACTUATOR_SIGNAL_PIN sends a servo-style pulse to the actuator controller.
// POSITION_FB_PIN reads the actuator's analog position feedback voltage.
const int ACTUATOR_SIGNAL_PIN = 5;
const int POSITION_FB_PIN     = A0;

const int PULSE_RETRACT_US = 1000;
const int PULSE_EXTEND_US  = 2000;

const float MIN_VOLUME_UL = 0.0;

// Default syringe capacity. Runtime calibration can override this value.
// For 1 mL syringe: DEFAULT_MAX_VOLUME_UL = 1000.0
// For 5 mL syringe: DEFAULT_MAX_VOLUME_UL = 5000.0
// After changing syringe size, re-measure raw feedback at 0 uL and max volume.
const float DEFAULT_MAX_VOLUME_UL = 1000.0;
float activeMaxVolumeUL = DEFAULT_MAX_VOLUME_UL;

// Reagent-line priming volume. This value is queried by the GUI with PRIM?
// and can be changed persistently with CAL:PRIM=x followed by CAL:SAVE.
const float DEFAULT_PRIMING_VOLUME_UL = 200.0;
float activePrimingVolumeUL = DEFAULT_PRIMING_VOLUME_UL;

const float SYRINGE_STROKE_MM = 60.0;
const float ACTUATOR_MAX_STROKE_MM = 100.0;

/*
  Volume-to-signal calibration
  ----------------------------
  Host command: VOL:xxx, where xxx is the target volume in microliters.

  Actuator signal equation:

    signal_us = base_us + syringe_travel_mm * us_per_mm + offset_us

  With the current offset of 70 us and a 1000 uL syringe:
    VOL:0    -> 1070 us
    VOL:500  -> 1370 us
    VOL:1000 -> 1670 us

  With a 5000 uL syringe and the same 60 mm stroke:
    VOL:0    -> 1070 us
    VOL:2500 -> 1370 us
    VOL:5000 -> 1670 us
*/
const float ACTUATOR_SIGNAL_BASE_US = 1000.0;
const float ACTUATOR_US_PER_MM =
  (PULSE_EXTEND_US - PULSE_RETRACT_US) / ACTUATOR_MAX_STROKE_MM;
const float ACTUATOR_SIGNAL_OFFSET_US = 70.0;

const int MIN_ACTUATOR_SIGNAL_US = PULSE_RETRACT_US;
const int MAX_ACTUATOR_SIGNAL_US = PULSE_EXTEND_US;

/*
  Analog feedback calibration
  ---------------------------
  The actuator analog feedback is converted back to an estimated syringe volume
  using a linear calibration between the measured raw values at 0 uL and
  activeMaxVolumeUL.
*/
const float DEFAULT_RAW_AT_MIN_VOLUME_UL = 677.2;
const float DEFAULT_RAW_AT_MAX_VOLUME_UL = 245.5;
float activeRawAtMinVolumeUL = DEFAULT_RAW_AT_MIN_VOLUME_UL;
float activeRawAtMaxVolumeUL = DEFAULT_RAW_AT_MAX_VOLUME_UL;

// Broad plausibility range for detecting disconnected/shorted feedback.
const float RAW_FEEDBACK_MIN_PLAUSIBLE = 5.0;
const float RAW_FEEDBACK_MAX_PLAUSIBLE = 1018.0;
const int INVALID_VOLUME_READING = -99999;

const int FEEDBACK_AVG_COUNT = 100;
const float VOL_FEEDBACK_ACCEPT_TOLERANCE_UL = 50.0;
const int MAX_VOLUME_FEEDBACK_RETRIES = 1;
const unsigned long VOLUME_STABILITY_INTERVAL_MS = 1000;
const int VOLUME_STABILITY_TOLERANCE_UL = 10;
const int MAX_VOLUME_STABILITY_READS = 20;
const unsigned long VOLUME_MOVE_TIMEOUT_MS = 30000UL;

// Non-blocking rolling average for actuator feedback.
const unsigned long RAW_FEEDBACK_SAMPLE_INTERVAL_MS = 2UL;
const int RAW_FEEDBACK_ROLLING_COUNT = 32;


// ============================================================================
// TEC temperature-control configuration
// ============================================================================

// Temperature-control hardware pins.
// TEMPERATURE_SENSOR_PIN is for a DS18B20 1-Wire sensor.
// TEC_ENABLE_PIN, TEC_IN1_PIN and TEC_IN2_PIN should drive a suitable TEC/H-bridge
// driver, not the TEC directly.
// TEMP_FAN_CONTROL_PIN controls the cooling fan with digital ON/OFF output.
const int TEMPERATURE_SENSOR_PIN = 2;
const int TEC_ENABLE_PIN         = 7;
const int TEC_IN1_PIN            = 6;
const int TEC_IN2_PIN            = 10;
const int TEMP_FAN_CONTROL_PIN   = 9;

const float DEFAULT_TARGET_TEMP_C = 25.0;
const float MIN_TARGET_TEMP_C     = 4.0;
const float MAX_TARGET_TEMP_C     = 95.0;

// Full-range signed PID temperature-control architecture.
// There is no separate RAMP/acquisition controller. PID is active from the
// first valid temperature measurement after TEMP:xx is accepted.
//
// Signed convention:
//   + power = heating
//   - power = cooling
//
// Dual PID gain profiles.
//
// HEATING PROFILE: default tuned heating PID profile.
//   Kp = 7.0 %/C
//   Ki = 0.08 %/(C*s)
//   Kd = 140.0 %*s/C
//   Integral active within +/-1.0 C
//
// COOLING PROFILE: current tuned 4 C controller.
//   Kp = 9.0 %/C
//   Ki = 0.03 %/(C*s)
//   Kd = 220.0 %*s/C during the approach
//   Integral active within +/-0.5 C AND only after |dT/dt| <= 0.03 C/s
//
// Near the cooling target, the DS18B20's discrete temperature steps can make a
// large derivative gain produce unnecessary TEC power chatter. To preserve the
// strong braking that gave the desired cooldown response while quieting the TEC
// at equilibrium, ONLY the cooling derivative gain is scheduled with |error|:
//
//   |error| >= 0.50 C : Kd = 220
//   |error| <= 0.25 C : Kd = 80
//   0.25 < |error| < 0.50 C : linear blend from 80 to 220
//
// Heating Kd remains fixed at the default heating value.
//
// Profile selection is based on the calibrated equilibrium power for the target:
//   equilibrium power >= 0 -> HEATING profile
//   equilibrium power <  0 -> COOLING profile
// This avoids rapidly switching gains merely because the instantaneous PID output
// briefly reverses direction near the setpoint.
const float HEAT_PID_KP_PERCENT_PER_C = 7.0;
const float HEAT_PID_KI_PERCENT_PER_C_SECOND = 0.08;
const float HEAT_PID_KD_PERCENT_SECOND_PER_C = 140.0;
const float HEAT_PID_INTEGRAL_ACTIVE_WINDOW_C = 1.0;

const float COOL_PID_KP_PERCENT_PER_C = 9.0;
const float COOL_PID_KI_PERCENT_PER_C_SECOND = 0.03;
const float COOL_PID_KD_PERCENT_SECOND_PER_C = 220.0;  // Full approach damping.
const float COOL_PID_KD_NEAR_TARGET_PERCENT_SECOND_PER_C = 80.0;
const float COOL_PID_KD_NEAR_TARGET_ERROR_C = 0.25;
const float COOL_PID_KD_FULL_ERROR_C = 0.50;
const float COOL_PID_INTEGRAL_ACTIVE_WINDOW_C = 0.5;
const float COOL_PID_INTEGRAL_RATE_MAX_C_PER_S = 0.03;

// First-order low-pass filter for measured dT/dt.
// 0 -> maximum smoothing, 1 -> no smoothing.
const float PID_D_FILTER_ALPHA = 0.35;

const float PID_MIN_POWER_PERCENT = -100.0;
const float PID_MAX_POWER_PERCENT = 100.0;
const float TEC_MAX_POWER_PERCENT = 100.0;

// Equilibrium-power calibration points.
// These initialize the PID integral/feedforward baseline; they are not output limits.
//
// Existing calibrated points:
//   4 C  -> -71.2%
//   37 C -> +11.5%
//   45 C -> +20.0%
//   60 C -> +33.6%
//
// Estimated high-temperature points for PID validation:
//   80 C -> +57.3%
//   95 C -> +74.7%
//
// The 80 C and 95 C values are initial estimates from the measured open-loop
// equilibria H:30 -> ~56.44 C and H:60 -> 82.31 C. Refine these two values
// after the TEMP:80 and TEMP:95 validation runs if necessary.
const float EQ_CAL_TEMP_1_C = 4.0;
const float EQ_CAL_POWER_1_PERCENT = -71.2;
const float EQ_CAL_TEMP_2_C = 37.0;
const float EQ_CAL_POWER_2_PERCENT = 11.5;
const float EQ_CAL_TEMP_3_C = 45.0;
const float EQ_CAL_POWER_3_PERCENT = 20.0;
const float EQ_CAL_TEMP_4_C = 60.0;
const float EQ_CAL_POWER_4_PERCENT = 33.6;
const float EQ_CAL_TEMP_5_C = 80.0;
const float EQ_CAL_POWER_5_PERCENT = 57.3;
const float EQ_CAL_TEMP_6_C = 95.0;
const float EQ_CAL_POWER_6_PERCENT = 74.7;

const int TEC_PWM_100_PERCENT = 255;
const int TEC_PWM_50_PERCENT  = 128;
const int TEC_PWM_30_PERCENT  = 76;
const int TEC_PWM_0_PERCENT   = 0;

const unsigned long FAN_COOLDOWN_MS = 5UL * 60UL * 1000UL;

// Temperature-control decisions occur every 2 seconds.
// MEAS:ON can report every second without changing the PID/control-update cadence.
const unsigned long TEMP_SAMPLE_INTERVAL_MS       = 2000UL;
const unsigned long TEMP_DEBUG_SAMPLE_INTERVAL_MS = 1000UL;
const unsigned long DS18B20_CONVERSION_MS         = 750UL;

const float MIN_VALID_SENSOR_TEMP_C = -20.0;
// Sensor-valid range is deliberately wider than the safety window so that real
// out-of-range readings can trigger explicit thermal safety errors instead of
// being treated only as disconnected-sensor values.
const float MAX_VALID_SENSOR_TEMP_C = 110.0;

// Independent hard safety window for measured temperature. This is wider than
// the user-commandable 4-95 C target range. If the measured temperature is at or
// outside this 0-105 C window, TEC output is disabled, the fan is kept on, and
// the firmware enters an error state.
const float HARD_UNDERTEMP_C = 0.0;
const float HARD_OVERTEMP_C  = 105.0;


// ============================================================================
// ST3215 channel-switching servo configuration
// ============================================================================

// These IDs must match the IDs programmed into the physical ST3215 motors.
// If your motors are configured as ID 1 and ID 2, change SERVO_ID_CH1 to 1.
// Default IDs below reflect the IDs used during development.
// IMPORTANT: change these to match your real servo IDs.
// If your motors are ID 1 and ID 2, use:
//   const int SERVO_ID_CH1 = 1;
//   const int SERVO_ID_CH2 = 2;
const int SERVO_ID_CH1 = 3;
const int SERVO_ID_CH2 = 2;

const int MIN_CHANNEL = 1;
const int MAX_CHANNEL = 8;

const int ST3215_POSITION_MIN = 0;
const int ST3215_POSITION_MAX = 4095;

const int CH_STEP_SIZE    = 512;
const int CH1_OFFSET      = 240;
const int CH2_OFFSET      = 0;
const int CH_LINK_CHANNEL = 2;

const int ST3215_MOVE_SPEED = 1500;
const int ST3215_MOVE_ACC   = 50;
const unsigned long CH_FEEDBACK_CHECK_INTERVAL_MS = 1000;
const int CH_FEEDBACK_MAX_CHECKS = 8;
const int CH_POSITION_TOLERANCE_STEPS = 20;
const unsigned long VALVE_MOVE_TIMEOUT_MS = 10000UL;


// ============================================================================
// Global hardware objects
// ============================================================================

Servo actuator;
bool actuatorAttached = false;

SMS_STS st3215Servo;
char serialBuffer[SERIAL_BUFFER_MAX_LEN + 1] = {0};
uint8_t serialBufferIndex = 0;
bool discardSerialLine = false;  // True after CMD_TOO_LONG until newline clears the bad line.
bool verboseMode = false;
uint8_t lastResetFlags = 0;

OneWire temperatureOneWire(TEMPERATURE_SENSOR_PIN);
DallasTemperature temperatureSensors(&temperatureOneWire);


// ============================================================================
// Temperature-control state
// ============================================================================

bool temperatureControlEnabled = false;

// Manual open-loop heating override for system-identification step tests.
// H:30, for example, continuously commands +30% TEC heating and bypasses PID.
// Temperature is still sampled in the background so hard thermal safety
// shutdown remains active. H:0 or TEMP:OFF disables the override.
bool manualHeatingOverrideActive = false;
float manualHeatingPowerPercent = 0.0;

// Manual open-loop cooling override for system-identification step tests.
// C:60, for example, continuously commands -60% TEC cooling and bypasses PID.
// Temperature is still sampled in the background so hard thermal safety
// shutdown remains active. C:0 or TEMP:OFF disables the override.
bool manualCoolingOverrideActive = false;
float manualCoolingPowerPercent = 0.0;

float targetTemperatureC = DEFAULT_TARGET_TEMP_C;
float latestTemperatureC = NAN;
bool temperatureConversionPending = false;
unsigned long temperatureConversionStartMS = 0;
unsigned long lastTemperatureRequestMS = 0;
unsigned long lastTemperatureControlUpdateMS = 0;

// MEAS:ON enables a non-blocking one-second temperature/debug stream.
// It does not independently enable the TEC or fan.
bool continuousTemperatureDebugEnabled = false;

// PID controller state. The integral/output are signed:
//   positive = heating, negative = cooling.
// The existing PI variable names are retained for compatibility with the GUI
// and diagnostics, while the new D term is calculated from measured dT/dt.
bool piControlActive = false;
float piIntegralPowerPercent = 0.0;
float lastPIOutputPowerPercent = 0.0;
unsigned long lastPIUpdateMS = 0;

// Derivative-on-measurement state. The estimator runs on every completed PID
// control measurement so the D term can continuously damp rapid temperature motion.
bool pidDerivativeInitialized = false;
float pidLastTemperatureC = NAN;
unsigned long pidLastTemperatureMS = 0;
float pidFilteredTemperatureRateCPerS = 0.0;
float lastPIDDerivativePowerPercent = 0.0;


enum TECMode {
  TEC_MODE_OFF,
  TEC_MODE_HEATING,
  TEC_MODE_COOLING
};

TECMode tecMode = TEC_MODE_OFF;

// Remembers the most recent active TEC direction for diagnostics only.
// No 3 C direction-reversal threshold is used by temperature control.
TECMode lastActiveTECMode = TEC_MODE_OFF;

bool fanCooldownActive = false;
unsigned long fanCooldownStartMS = 0;
int currentTECPowerPercent = 0;  // Positive = heating, negative = cooling
bool temperatureSensorPresent = false;

long storedIncubationTimeSec = 0;
bool incubationTimerActive = false;
unsigned long incubationTimerStartMS = 0;
unsigned long incubationTimerDurationMS = 0;
const int MIN_SHAKE_RPM = 0;
const int MAX_SHAKE_RPM = 300;
const unsigned long MAX_TIME_SEC = 24UL * 60UL * 60UL;

int storedShakeRPM = 0;

char lastWarning[ERROR_TEXT_MAX_LEN] = "NONE";
char lastError[ERROR_TEXT_MAX_LEN]   = "NONE";


// ============================================================================
// Main state machines
// ============================================================================

// System state is the top-level safety state.
enum SystemState {
  SYSTEM_NORMAL,
  SYSTEM_STOPPED,
  SYSTEM_ERROR
};

// Motion state controls discrete fluidic barriers: valve and syringe motion.
enum MotionState {
  MOTION_IDLE,
  MOTION_MOVING_VOLUME,
  MOTION_MOVING_VALVE
};

// Thermal state runs in parallel to motion.
enum ThermalState {
  THERMAL_OFF,
  THERMAL_CONTROLLING,
  THERMAL_FAN_COOLDOWN,
  THERMAL_ERROR
};

SystemState systemState = SYSTEM_NORMAL;
MotionState motionState = MOTION_IDLE;
ThermalState thermalState = THERMAL_OFF;

// Active volume move context.
bool volumeMoveActive = false;
float activeTargetVolumeUL = 0.0;
int activeTargetSignalUS = 0;
int previousVolumeUL = INVALID_VOLUME_READING;
int currentVolumeUL = INVALID_VOLUME_READING;
int volumeCheckCount = 0;
int volumeFeedbackRetryCount = 0;
unsigned long volumeMoveStartMS = 0;
unsigned long lastVolumeCheckMS = 0;
char activeVolumeCommand[COMMAND_SAVE_MAX_LEN] = {0};

// Active valve move context.
bool valveMoveActive = false;
int activeLogicalGroup = 0;
int activeTargetChannel = 0;
int activeServoID = 0;
int activeTargetPosition = 0;
int activeValveStage = 0;  // 0 = main requested valve, 1 = link CH1 to channel 2 for group 2.
int valveCheckCount = 0;
unsigned long valveMoveStartMS = 0;
unsigned long lastValveCheckMS = 0;
char activeChannelCommand[COMMAND_SAVE_MAX_LEN] = {0};

// Raw-feedback rolling average state.
float rawFeedbackAverage = NAN;
bool rawFeedbackReady = false;
unsigned long lastRawFeedbackSampleMS = 0;

// Most recent feedback value known to be electrically plausible.
// STOP/ERROR uses this as a fallback if the live feedback becomes invalid while
// the actuator is moving, so the previous destination command is not left active.
float lastKnownValidRawFeedback = NAN;

// Advanced calibration/debug lock.
bool calibrationUnlocked = false;
unsigned long calibrationUnlockStartMS = 0;
const unsigned long CAL_UNLOCK_TIMEOUT_MS = 5UL * 60UL * 1000UL;

// EEPROM calibration storage.
const uint32_t CAL_EEPROM_MAGIC = 0x53504C54UL;  // "SPLT" = StainPilot.
const uint16_t CAL_EEPROM_VERSION = 2;
const int CAL_EEPROM_ADDR = 0;

struct CalibrationData {
  uint32_t magic;
  uint16_t version;
  float maxVolumeUL;
  float rawAtMinVolumeUL;
  float rawAtMaxVolumeUL;
  uint16_t crc;
};

// Priming calibration uses a separate EEPROM record so existing version-2
// syringe calibration remains valid after firmware with PRIM support is loaded.
const uint32_t PRIM_EEPROM_MAGIC = 0x5052494DUL;  // "PRIM".
const uint16_t PRIM_EEPROM_VERSION = 1;
const int PRIM_EEPROM_ADDR = CAL_EEPROM_ADDR + sizeof(CalibrationData);

struct PrimingCalibrationData {
  uint32_t magic;
  uint16_t version;
  float primingVolumeUL;
  uint16_t crc;
};

// Non-blocking one-shot measurement state.
bool manualTemperatureMeasurementPending = false;


// ============================================================================
// Function prototypes
// ============================================================================

void readSerialCommands();
void processCommand(const char* cmd);
bool commandIsAllowedWhileBusy(const char* cmd);
bool commandIsAllowedWhileStoppedOrError(const char* cmd);
bool commandBlockedBySystemState(const char* cmd);
bool movementCommandBlockedByState(const char* cmd);
void printFirmwareVersion();
void printHardwareStatus();
void printSystemStatus();
void printSyringeCapacity();
void printPrimingVolume();
void emergencyStop(const char* responseCode);
void resetFromStopOrError();
bool requiredHardwareReadyForReset();
void clearWarningsAndErrors();
void enterStoppedState();
void enterErrorState(const char* errorCode);
void setLastWarning(const char* warningCode);
void setLastError(const char* errorCode);
const char* systemStateToText();
const char* motionStateToText();
const char* thermalStateToText();
const char* tecModeToText();
void updateStateMachine();
void printLastError();
void printLastWarning();
void printSelfTest();
void printMemoryStatus();
void printResetReason();
void printModeStatus();
void setVerboseMode(bool enabled);
void serviceCalibrationLock();
void captureResetFlags();
void configureWatchdog();
void serviceWatchdog();
int freeMemory();
uint16_t computeCalibrationCRC(const CalibrationData& data);
uint16_t computePrimingCalibrationCRC(const PrimingCalibrationData& data);
void eepromUpdateBlock(int addr, const uint8_t* data, size_t length);
void loadCalibrationFromEEPROM();
void saveCalibrationToEEPROM();
void restoreDefaultCalibration();
void printCalibration();
void processCalibrationCommand(const char* cmd);
bool calibrationValuesAreSafe();
void safeCopy(char* dest, size_t destSize, const char* src);
bool equalsIgnoreCaseC(const char* a, const char* b);
bool startsWithC(const char* text, const char* prefix);
void unlockCalibration();
void lockCalibration();
bool advancedCommandsUnlocked();

void processVolumeCommand(const char* cmd);
void startVolumeMove(float requestedVolumeUL, const char* originalCmd);
void updateVolumeMove();
void finishVolumeMoveSuccess();
void failVolumeMove(const char* errorCode);
void moveToActuatorSignalUS(int signalUS);
void holdActuatorAtCurrentFeedbackPosition();
int volumeToActuatorSignalUS(float desiredVolumeUL);
void printVolumeFeedback();
void seedRawFeedbackAverage();
void serviceActuatorFeedback();
float readRawFeedback();
float rawFeedbackToVolume(float raw);
int readInstantVolumeFeedback();
bool actuatorFeedbackPlausible();

void processChannelCommand(const char* cmd);
void startChannelMove(int logicalGroup, int targetChannel, const char* originalCmd);
void beginActiveValveStage(int logicalGroup, int targetChannel, int stage);
void updateValveMove();
void finishValveMoveSuccess();
void failValveMove(const char* errorCode);
void printChannelFeedback();
void printLinkChannel();
bool detectST3215Servo(int servoID);
int circularPositionError(int currentPosition, int targetPosition);
int positionToNearestChannel(int logicalGroup, int position);
bool valvePositionIsAligned(int logicalGroup, int position, int* channelOut);
int getServoIDFromLogicalGroup(int logicalGroup);
int getChannelOffset(int logicalGroup);
int getGoalPositionForChannel(int logicalGroup, int channel);

void processTemperatureCommand(const char* cmd);
void processManualHeatingCommand(const char* cmd);
void printManualHeatingStatus();
void processManualCoolingCommand(const char* cmd);
void printManualCoolingStatus();
void printTemperatureStatus();
void serviceTemperatureControl();
void requestTemperatureConversion();
bool readCompletedTemperatureConversion();
bool temperatureReadingIsValid(float temperatureC);
void applyTemperatureControl();
void setTECHeatingPower(int pwmValue);
void setTECCoolingPower(int pwmValue);
void prepareTECBridgeForDirectionChange();
void stopTEC();
void turnTemperatureFanOn();
void turnTemperatureFanOff();
void serviceFanCooldown();
void measureTemperatureOnce();
void enableContinuousTemperatureDebug();
void disableContinuousTemperatureDebug();
void printTemperatureDebugFeedback();
void disableTemperatureControl(bool printConfirmation);
int pwmValueToPercent(int pwmValue);
int percentToPWM(float percent);
float getEquilibriumPowerSeedPercent(float targetC);
void resetPIDDerivativeState();
void updatePIDTemperatureRate(float measuredTemperatureC);
void resetPIController(bool resetLearnedPower);
float getActivePIDDerivativeGain(bool useCoolingPID, float temperatureErrorC);
float updatePIDPower(float temperatureErrorC);
void printPIStatus();
void printTemperatureControlFeedback();

void processShakeCommand(const char* cmd);
void printShakeStatus();
void processTimeCommand(const char* cmd);
void printTimeStatus();
void serviceIncubationTimer();
void cancelIncubationTimer();

void processLinearActuatorDebugCommand(const char* cmd);
void processST3215DebugCommand(const char* cmd);
void processLinearActuatorRawFeedbackDebugCommand();

bool isIntegerText(const char* value);
bool isFloatText(const char* value);
void safeCopy(char* dest, size_t destSize, const char* src);
bool startsWithC(const char* text, const char* prefix);
bool equalsIgnoreCaseC(const char* a, const char* b);

float clampFloat(float value, float minValue, float maxValue);
int constrainInt(int value, int minValue, int maxValue);


// ============================================================================
// Arduino setup and loop
// ============================================================================

void setup() {
  // setup() runs once after power-up or reset.
  // The first priority is safety: record why the board reset, enable watchdog,
  // and put all outputs into a known OFF/SAFE state before libraries or motors
  // have a chance to drive anything unexpectedly.
  captureResetFlags();
  configureWatchdog();

  // Put outputs into a safe state before initializing higher-level libraries.
  pinMode(TEC_ENABLE_PIN, OUTPUT);
  digitalWrite(TEC_ENABLE_PIN, LOW);
  pinMode(TEC_IN1_PIN, OUTPUT);
  digitalWrite(TEC_IN1_PIN, LOW);
  pinMode(TEC_IN2_PIN, OUTPUT);
  digitalWrite(TEC_IN2_PIN, LOW);
  pinMode(TEMP_FAN_CONTROL_PIN, OUTPUT);
  turnTemperatureFanOff();
  pinMode(ACTUATOR_SIGNAL_PIN, INPUT);

  PC_SERIAL.begin(PC_BAUD);

  loadCalibrationFromEEPROM();

  // Do not attach or move the actuator at startup.
  pinMode(ACTUATOR_SIGNAL_PIN, INPUT);
  seedRawFeedbackAverage();

  Serial1.begin(ST3215_BAUD);
  st3215Servo.pSerial = &Serial1;

  stopTEC();
  turnTemperatureFanOff();

  temperatureSensors.begin();
  temperatureSensors.setResolution(12);
  temperatureSensors.setWaitForConversion(false);
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);

  systemState = SYSTEM_NORMAL;
  motionState = MOTION_IDLE;
  thermalState = THERMAL_OFF;
}


void loop() {
  // loop() is intentionally short and non-blocking.
  // Each service function does a small amount of work and returns quickly.
  // This keeps STOP, STATUS?, and watchdog servicing responsive even during
  // long operations such as valve movement, syringe movement, or temperature
  // control.
  serviceWatchdog();             // Tell watchdog that firmware is still alive.
  serviceCalibrationLock();      // Auto-lock advanced commands after timeout.
  serviceActuatorFeedback();     // Update rolling analog feedback average.
  readSerialCommands();          // Parse and dispatch any new GUI command.
  serviceTemperatureControl();   // Background DS18B20 + TEC control loop.
  serviceFanCooldown();          // Keep fan on briefly after TEMP:OFF or error.
  updateStateMachine();          // Advance valve/syringe motion state machine.
  serviceIncubationTimer();      // Emit completion only after firmware time expires.
}


// ============================================================================
// Serial command handling
// ============================================================================

void readSerialCommands() {
  // Read characters from USB serial into a fixed-size command buffer.
  // Commands are processed only after a newline or carriage return.
  // A fixed char[] buffer is used instead of Arduino String to avoid heap
  // fragmentation during long unattended runs.
  while (PC_SERIAL.available()) {
    char c = (char)PC_SERIAL.read();

    // If a command line was too long, ignore the rest of that line so the
    // second half of a malformed command cannot be accidentally parsed.
    if (discardSerialLine) {
      if (c == '\n' || c == '\r') {
        discardSerialLine = false;
        serialBufferIndex = 0;
        serialBuffer[0] = '\0';
      }
      continue;
    }

    if (c == '\n' || c == '\r') {
      serialBuffer[serialBufferIndex] = '\0';

      char* cmd = serialBuffer;
      while (*cmd == ' ' || *cmd == '\t') cmd++;
      char* tail = cmd + strlen(cmd);
      while (tail > cmd && (tail[-1] == ' ' || tail[-1] == '\t')) {
        tail--;
        *tail = '\0';
      }

      if (cmd[0] != '\0') {
        processCommand(cmd);
      }

      serialBufferIndex = 0;
      serialBuffer[0] = '\0';
    }
    else {
      if (serialBufferIndex < SERIAL_BUFFER_MAX_LEN) {
        serialBuffer[serialBufferIndex++] = c;
        serialBuffer[serialBufferIndex] = '\0';
      }
      else {
        serialBufferIndex = 0;
        serialBuffer[0] = '\0';
        discardSerialLine = true;
        setLastError("CMD_TOO_LONG");
        PC_SERIAL.println(F("ERR:CMD_TOO_LONG"));
      }
    }
  }
}

void processCommand(const char* cmd) {
  // Main command router.
  // Keep this function as a clear map from text commands to handler functions.
  // Action/safety/query commands are handled first because they should work even
  // when a motion is active or the system is stopped/error.
  if (cmd == NULL || cmd[0] == '\0') return;

  if (strcmp(cmd, "STOP") == 0) { emergencyStop("STOP:OK"); return; }
  if (strcmp(cmd, "ABORT") == 0) { emergencyStop("ABORT:OK"); return; }
  if (strcmp(cmd, "RESET") == 0) { resetFromStopOrError(); return; }
  if (strcmp(cmd, "CLEAR_ERR") == 0) { clearWarningsAndErrors(); return; }
  if (strcmp(cmd, "PING") == 0) { PC_SERIAL.println(F("PONG")); return; }
  if (strcmp(cmd, "ERR?") == 0) { printLastError(); return; }
  if (strcmp(cmd, "WARN?") == 0) { printLastWarning(); return; }
  if (strcmp(cmd, "MEM?") == 0) { printMemoryStatus(); return; }
  if (strcmp(cmd, "RESET_REASON?") == 0 || strcmp(cmd, "BOOT?") == 0) { printResetReason(); return; }
  if (strcmp(cmd, "QUIET") == 0) { setVerboseMode(false); return; }
  if (strcmp(cmd, "VERBOSE") == 0) { setVerboseMode(true); return; }
  if (strcmp(cmd, "MODE?") == 0) { printModeStatus(); return; }
  // In STOPPED or ERROR state, allow only safe queries and RESET/CLEAR_ERR.
  // Do not allow TEMP:xx, SHAKE:xx, TIME:xx, CAL changes, or motion commands
  // until RESET has restored SYSTEM_NORMAL.
  if (commandBlockedBySystemState(cmd)) return;

  if (strcmp(cmd, "CAL:UNLOCK") == 0) { unlockCalibration(); return; }
  if (strcmp(cmd, "CAL:LOCK") == 0) { lockCalibration(); return; }

  if (strcmp(cmd, "CAL?") == 0 || startsWithC(cmd, "CAL:")) { processCalibrationCommand(cmd); return; }
  if (movementCommandBlockedByState(cmd)) return;

  if (strcmp(cmd, "Device?") == 0) PC_SERIAL.println(DEVICE_NAME);
  else if (strcmp(cmd, "FW?") == 0) printFirmwareVersion();
  else if (strcmp(cmd, "HW?") == 0) printHardwareStatus();
  else if (strcmp(cmd, "STATUS?") == 0) printSystemStatus();
  else if (strcmp(cmd, "CAP?") == 0) printSyringeCapacity();
  else if (strcmp(cmd, "PRIM?") == 0) printPrimingVolume();
  else if (strcmp(cmd, "SELFTEST") == 0) printSelfTest();
  else if (strcmp(cmd, "VOL?") == 0 || strcmp(cmd, "VOL:?") == 0) printVolumeFeedback();
  else if (startsWithC(cmd, "VOL:")) processVolumeCommand(cmd);
  else if (strcmp(cmd, "CH?") == 0 || strcmp(cmd, "CH:?") == 0) printChannelFeedback();
  else if (strcmp(cmd, "LINK?") == 0) printLinkChannel();
  else if (startsWithC(cmd, "CH:")) processChannelCommand(cmd);
  else if (strcmp(cmd, "RAW?") == 0 || strcmp(cmd, "RAW:?") == 0) processLinearActuatorRawFeedbackDebugCommand();
  else if (strcmp(cmd, "TEMP?") == 0) printTemperatureStatus();
  else if (strcmp(cmd, "H?") == 0) printManualHeatingStatus();
  else if (startsWithC(cmd, "H:")) processManualHeatingCommand(cmd);
  else if (strcmp(cmd, "C?") == 0) printManualCoolingStatus();
  else if (startsWithC(cmd, "C:")) processManualCoolingCommand(cmd);
  else if (strcmp(cmd, "PI?") == 0) printPIStatus();
  else if (startsWithC(cmd, "TEMP:")) processTemperatureCommand(cmd);
  else if (equalsIgnoreCaseC(cmd, "MEAS:ON")) enableContinuousTemperatureDebug();
  else if (equalsIgnoreCaseC(cmd, "MEAS:OFF")) disableContinuousTemperatureDebug();
  else if (equalsIgnoreCaseC(cmd, "MEAS")) measureTemperatureOnce();
  else if (strcmp(cmd, "MEAS?") == 0) printTemperatureStatus();
  else if (strcmp(cmd, "SHAKE?") == 0) printShakeStatus();
  else if (startsWithC(cmd, "SHAKE:")) processShakeCommand(cmd);
  else if (strcmp(cmd, "TIME?") == 0) printTimeStatus();
  else if (startsWithC(cmd, "TIME:")) processTimeCommand(cmd);
  else if (startsWithC(cmd, "LA:")) processLinearActuatorDebugCommand(cmd);
  else if (startsWithC(cmd, "ST3215:")) processST3215DebugCommand(cmd);
  else {
    setLastError("UNKNOWN_CMD");
    PC_SERIAL.print(F("ERR:UNKNOWN_CMD:"));
    PC_SERIAL.println(cmd);
  }
}


bool commandIsAllowedWhileBusy(const char* cmd) {
  if (strcmp(cmd, "Device?") == 0 || strcmp(cmd, "FW?") == 0 || strcmp(cmd, "HW?") == 0 ||
      strcmp(cmd, "STATUS?") == 0 || strcmp(cmd, "CAP?") == 0 || strcmp(cmd, "PRIM?") == 0 || strcmp(cmd, "SELFTEST") == 0 ||
      strcmp(cmd, "MEM?") == 0 || strcmp(cmd, "RESET_REASON?") == 0 || strcmp(cmd, "BOOT?") == 0 ||
      strcmp(cmd, "MODE?") == 0 || strcmp(cmd, "QUIET") == 0 || strcmp(cmd, "VERBOSE") == 0 ||
      strcmp(cmd, "VOL?") == 0 || strcmp(cmd, "VOL:?") == 0 || strcmp(cmd, "CH?") == 0 || strcmp(cmd, "CH:?") == 0 || strcmp(cmd, "LINK?") == 0 ||
      strcmp(cmd, "RAW?") == 0 || strcmp(cmd, "RAW:?") == 0 || strcmp(cmd, "TEMP?") == 0 || strcmp(cmd, "H?") == 0 || strcmp(cmd, "C?") == 0 || strcmp(cmd, "PI?") == 0 ||
      equalsIgnoreCaseC(cmd, "MEAS") || equalsIgnoreCaseC(cmd, "MEAS:ON") ||
      equalsIgnoreCaseC(cmd, "MEAS:OFF") || strcmp(cmd, "MEAS?") == 0 ||
      strcmp(cmd, "SHAKE?") == 0 || strcmp(cmd, "TIME?") == 0 || strcmp(cmd, "ERR?") == 0 || strcmp(cmd, "WARN?") == 0 ||
      strcmp(cmd, "PING") == 0 || strcmp(cmd, "CLEAR_ERR") == 0 || strcmp(cmd, "CAL?") == 0) return true;

  if (startsWithC(cmd, "TEMP:") || startsWithC(cmd, "H:") || startsWithC(cmd, "C:")) return true;
  if (startsWithC(cmd, "TIME:") || startsWithC(cmd, "SHAKE:")) return true;
  return false;
}


bool commandIsAllowedWhileStoppedOrError(const char* cmd) {
  // Safe commands while stopped/error: identification, status, diagnostics,
  // passive queries, and explicit recovery commands.
  if (strcmp(cmd, "RESET") == 0 || strcmp(cmd, "STOP") == 0 || strcmp(cmd, "ABORT") == 0) return true;
  if (strcmp(cmd, "CLEAR_ERR") == 0) return true;
  if (strcmp(cmd, "Device?") == 0 || strcmp(cmd, "FW?") == 0 || strcmp(cmd, "HW?") == 0 ||
      strcmp(cmd, "STATUS?") == 0 || strcmp(cmd, "CAP?") == 0 || strcmp(cmd, "PRIM?") == 0 || strcmp(cmd, "SELFTEST") == 0 ||
      strcmp(cmd, "MEM?") == 0 || strcmp(cmd, "RESET_REASON?") == 0 || strcmp(cmd, "BOOT?") == 0 ||
      strcmp(cmd, "MODE?") == 0 || strcmp(cmd, "QUIET") == 0 || strcmp(cmd, "VERBOSE") == 0 ||
      strcmp(cmd, "VOL?") == 0 || strcmp(cmd, "VOL:?") == 0 || strcmp(cmd, "CH?") == 0 || strcmp(cmd, "CH:?") == 0 || strcmp(cmd, "LINK?") == 0 ||
      strcmp(cmd, "RAW?") == 0 || strcmp(cmd, "RAW:?") == 0 || strcmp(cmd, "TEMP?") == 0 || strcmp(cmd, "H?") == 0 || strcmp(cmd, "C?") == 0 || strcmp(cmd, "PI?") == 0 ||
      equalsIgnoreCaseC(cmd, "MEAS:ON") || equalsIgnoreCaseC(cmd, "MEAS:OFF") ||
      strcmp(cmd, "MEAS?") == 0 ||
      strcmp(cmd, "SHAKE?") == 0 || strcmp(cmd, "TIME?") == 0 || strcmp(cmd, "ERR?") == 0 || strcmp(cmd, "WARN?") == 0 ||
      strcmp(cmd, "PING") == 0 || strcmp(cmd, "CAL?") == 0) return true;
  return false;
}


bool commandBlockedBySystemState(const char* cmd) {
  if (systemState == SYSTEM_NORMAL) return false;
  if (commandIsAllowedWhileStoppedOrError(cmd)) return false;

  if (systemState == SYSTEM_ERROR) PC_SERIAL.println(F("ERR:ERROR_STATE"));
  else PC_SERIAL.println(F("ERR:STOPPED"));
  return true;
}


bool movementCommandBlockedByState(const char* cmd) {
  // Prevent unsafe command overlap.
  // Example: do not start a new VOL or CH movement while the valve/syringe is
  // already moving, but still allow safe queries such as STATUS? and STOP.

  bool isQueryCommand =
    strcmp(cmd, "VOL?") == 0 || strcmp(cmd, "VOL:?") == 0 ||
    strcmp(cmd, "CH?")  == 0 || strcmp(cmd, "CH:?")  == 0 ||
    strcmp(cmd, "LINK?") == 0 ||
    strcmp(cmd, "RAW?") == 0 || strcmp(cmd, "RAW:?") == 0;

  bool isMotionOrDebugCommand = !isQueryCommand &&
    (startsWithC(cmd, "VOL:") || startsWithC(cmd, "CH:") || startsWithC(cmd, "LA:") || startsWithC(cmd, "ST3215:"));

  if (motionState != MOTION_IDLE && !commandIsAllowedWhileBusy(cmd)) {
    setLastError("BUSY");
    PC_SERIAL.println(F("ERR:BUSY"));
    return true;
  }

  if ((systemState == SYSTEM_ERROR || systemState == SYSTEM_STOPPED) && isMotionOrDebugCommand) {
    if (systemState == SYSTEM_ERROR) PC_SERIAL.println(F("ERR:ERROR_STATE"));
    else PC_SERIAL.println(F("ERR:STOPPED"));
    return true;
  }
  return false;
}


void printFirmwareVersion() {
  PC_SERIAL.print(F("FW:"));
  PC_SERIAL.println(FIRMWARE_VERSION);
}


void printSyringeCapacity() {
  PC_SERIAL.print(F("CAP:"));
  PC_SERIAL.println((int)round(activeMaxVolumeUL));
}


void printPrimingVolume() {
  PC_SERIAL.print(F("PRIM:"));
  PC_SERIAL.println((int)round(activePrimingVolumeUL));
}


void printHardwareStatus() {
  bool actuatorOK = actuatorFeedbackPlausible();
  bool valve1OK = detectST3215Servo(SERVO_ID_CH1);
  bool valve2OK = detectST3215Servo(SERVO_ID_CH2);
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);

  PC_SERIAL.print(F("HW:ACTUATOR="));
  PC_SERIAL.print(actuatorOK ? F("OK") : F("MISSING"));
  PC_SERIAL.print(F(",VALVE1="));
  PC_SERIAL.print(valve1OK ? F("OK") : F("MISSING"));
  PC_SERIAL.print(F(",VALVE2="));
  PC_SERIAL.print(valve2OK ? F("OK") : F("MISSING"));
  PC_SERIAL.print(F(",TEMP_SENSOR="));
  PC_SERIAL.println(temperatureSensorPresent ? F("OK") : F("MISSING"));
}


void printSystemStatus() {
  float raw = readRawFeedback();
  int volumeUL = (int)round(rawFeedbackToVolume(raw));
  int positionCH1 = st3215Servo.ReadPos(SERVO_ID_CH1);
  int positionCH2 = st3215Servo.ReadPos(SERVO_ID_CH2);

  PC_SERIAL.print(F("STATUS:STATE=")); PC_SERIAL.print(systemStateToText());
  PC_SERIAL.print(F(",MOTION=")); PC_SERIAL.print(motionStateToText());
  PC_SERIAL.print(F(",THERMAL=")); PC_SERIAL.print(thermalStateToText());
  PC_SERIAL.print(F(",VOL="));
  if (raw < RAW_FEEDBACK_MIN_PLAUSIBLE || raw > RAW_FEEDBACK_MAX_PLAUSIBLE) PC_SERIAL.print(F("ERR"));
  else PC_SERIAL.print(volumeUL);
  PC_SERIAL.print(F(",TARGET_VOL="));
  if (motionState == MOTION_MOVING_VOLUME) PC_SERIAL.print((int)round(activeTargetVolumeUL));
  else PC_SERIAL.print(F("NA"));
  PC_SERIAL.print(F(",CH1="));
  int channelCH1 = 0;
  if (positionCH1 == -1 || !valvePositionIsAligned(1, positionCH1, &channelCH1)) PC_SERIAL.print(F("ERR"));
  else PC_SERIAL.print(channelCH1);
  PC_SERIAL.print(F(",CH2="));
  int channelCH2 = 0;
  if (positionCH2 == -1 || !valvePositionIsAligned(2, positionCH2, &channelCH2)) PC_SERIAL.print(F("ERR"));
  else PC_SERIAL.print(channelCH2);
  PC_SERIAL.print(F(",TEMP="));
  if (temperatureReadingIsValid(latestTemperatureC)) PC_SERIAL.print(latestTemperatureC, 2);
  else PC_SERIAL.print(F("NA"));
  PC_SERIAL.print(F(",TARGET_TEMP=")); PC_SERIAL.print(targetTemperatureC, 1);
  PC_SERIAL.print(F(",TEC=")); PC_SERIAL.print(tecModeToText());
  PC_SERIAL.print(F(",POWER=")); PC_SERIAL.print(currentTECPowerPercent);
  PC_SERIAL.print(F(",MANUAL_HEAT=")); PC_SERIAL.print(manualHeatingOverrideActive ? F("ON") : F("OFF"));
  PC_SERIAL.print(F(",MANUAL_COOL=")); PC_SERIAL.print(manualCoolingOverrideActive ? F("ON") : F("OFF"));
  PC_SERIAL.print(F(",MODE=")); PC_SERIAL.print(verboseMode ? F("VERBOSE") : F("QUIET"));
  PC_SERIAL.print(F(",MEM=")); PC_SERIAL.print(freeMemory());
  PC_SERIAL.print(F(",WARN=")); PC_SERIAL.print(lastWarning);
  PC_SERIAL.print(F(",ERR=")); PC_SERIAL.println(lastError);
}


void printMemoryStatus() {
  PC_SERIAL.print(F("MEM:FREE="));
  PC_SERIAL.println(freeMemory());
}


void printResetReason() {
  PC_SERIAL.print(F("RESET_REASON:FLAGS=0x"));
  PC_SERIAL.println(lastResetFlags, HEX);
}


void printModeStatus() {
  PC_SERIAL.print(F("MODE:"));
  PC_SERIAL.println(verboseMode ? F("VERBOSE") : F("QUIET"));
}


void setVerboseMode(bool enabled) {
  verboseMode = enabled;
  PC_SERIAL.println(enabled ? F("VERBOSE:OK") : F("QUIET:OK"));
}


void emergencyStop(const char* responseCode) {
  enterStoppedState();
  PC_SERIAL.println(responseCode);
}


void enterStoppedState() {
  bool thermalWasActive = temperatureControlEnabled || manualHeatingOverrideActive || manualCoolingOverrideActive || fanCooldownActive || (tecMode != TEC_MODE_OFF) || (currentTECPowerPercent != 0);

  cancelIncubationTimer();

  temperatureControlEnabled = false;
  manualHeatingOverrideActive = false;
  manualHeatingPowerPercent = 0.0;
  manualCoolingOverrideActive = false;
  manualCoolingPowerPercent = 0.0;
  temperatureConversionPending = false;
  manualTemperatureMeasurementPending = false;
  continuousTemperatureDebugEnabled = false;
  stopTEC();
  lastActiveTECMode = TEC_MODE_OFF;
  piControlActive = false;
  lastPIOutputPowerPercent = 0.0;
  lastPIUpdateMS = 0;

  // STOP must disable heating/cooling immediately, but keeping the fan on for
  // cooldown is safer if the thermal system was recently active.
  if (thermalWasActive) {
    turnTemperatureFanOn();
    fanCooldownActive = true;
    fanCooldownStartMS = millis();
    thermalState = THERMAL_FAN_COOLDOWN;
  }
  else {
    turnTemperatureFanOff();
    fanCooldownActive = false;
    thermalState = THERMAL_OFF;
  }

  holdActuatorAtCurrentFeedbackPosition();

  // Do not detach the linear actuator here: this actuator needs a PWM command to
  // hold/control position. STOP commands the live feedback-estimated position,
  // or the last known valid feedback position if the live reading has failed.

  st3215Servo.EnableTorque(SERVO_ID_CH1, 0);
  st3215Servo.EnableTorque(SERVO_ID_CH2, 0);

  volumeMoveActive = false;
  valveMoveActive = false;
  activeVolumeCommand[0] = '\0';
  activeChannelCommand[0] = '\0';

  motionState = MOTION_IDLE;
  systemState = SYSTEM_STOPPED;
  setLastWarning("STOPPED");
}


void enterErrorState(const char* errorCode) {
  setLastError(errorCode);
  cancelIncubationTimer();
  volumeMoveActive = false;
  valveMoveActive = false;
  activeVolumeCommand[0] = '\0';
  activeChannelCommand[0] = '\0';
  motionState = MOTION_IDLE;

  temperatureControlEnabled = false;
  manualHeatingOverrideActive = false;
  manualHeatingPowerPercent = 0.0;
  manualCoolingOverrideActive = false;
  manualCoolingPowerPercent = 0.0;
  temperatureConversionPending = false;
  manualTemperatureMeasurementPending = false;
  continuousTemperatureDebugEnabled = false;
  stopTEC();
  lastActiveTECMode = TEC_MODE_OFF;
  piControlActive = false;
  lastPIOutputPowerPercent = 0.0;
  lastPIUpdateMS = 0;
  turnTemperatureFanOn();
  fanCooldownActive = true;
  fanCooldownStartMS = millis();
  thermalState = THERMAL_ERROR;

  holdActuatorAtCurrentFeedbackPosition();

  // A fatal error must stop valve drive as well as TEC/actuator motion.
  // Without this, a servo that timed out or lost feedback could continue trying
  // to reach its previous target while the firmware already reports ERROR.
  st3215Servo.EnableTorque(SERVO_ID_CH1, 0);
  st3215Servo.EnableTorque(SERVO_ID_CH2, 0);

  // Keep actuator PWM attached because this actuator needs PWM to hold/control
  // its position. New motion commands are blocked in SYSTEM_ERROR until RESET.
  systemState = SYSTEM_ERROR;
}


void resetFromStopOrError() {
  if (motionState != MOTION_IDLE) { PC_SERIAL.println(F("ERR:BUSY")); return; }

  // Before returning to normal operation, re-check required hardware so RESET
  // does not hide a real actuator or valve failure.
  if (!requiredHardwareReadyForReset()) return;

  safeCopy(lastWarning, sizeof(lastWarning), "NONE");
  safeCopy(lastError, sizeof(lastError), "NONE");
  volumeMoveActive = false;
  valveMoveActive = false;
  systemState = SYSTEM_NORMAL;
  motionState = MOTION_IDLE;
  if (!temperatureControlEnabled && !fanCooldownActive) thermalState = THERMAL_OFF;
  PC_SERIAL.println(F("RESET:OK"));
}


bool requiredHardwareReadyForReset() {
  if (!actuatorFeedbackPlausible()) {
    setLastError("ACTUATOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:ACTUATOR_NOT_CONNECTED"));
    return false;
  }

  int positionCH1 = st3215Servo.ReadPos(SERVO_ID_CH1);
  if (positionCH1 == -1) {
    setLastError("VALVE1_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:VALVE1_NOT_CONNECTED"));
    return false;
  }
  if (!valvePositionIsAligned(1, positionCH1, NULL)) {
    setLastError("VALVE1_NOT_ALIGNED");
    PC_SERIAL.println(F("ERR:VALVE1_NOT_ALIGNED"));
    return false;
  }

  int positionCH2 = st3215Servo.ReadPos(SERVO_ID_CH2);
  if (positionCH2 == -1) {
    setLastError("VALVE2_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:VALVE2_NOT_CONNECTED"));
    return false;
  }
  if (!valvePositionIsAligned(2, positionCH2, NULL)) {
    setLastError("VALVE2_NOT_ALIGNED");
    PC_SERIAL.println(F("ERR:VALVE2_NOT_ALIGNED"));
    return false;
  }

  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);
  if (!temperatureSensorPresent) setLastWarning("TEMP_SENSOR_NOT_CONNECTED");

  return true;
}

void clearWarningsAndErrors() {
  // Do not erase fatal error text while still in SYSTEM_ERROR. The GUI/user
  // should see the true reason until RESET succeeds.
  if (systemState == SYSTEM_ERROR) {
    safeCopy(lastWarning, sizeof(lastWarning), "NONE");
    PC_SERIAL.println(F("ERR:ERROR_STATE_RESET_REQUIRED"));
    return;
  }

  safeCopy(lastWarning, sizeof(lastWarning), "NONE");
  safeCopy(lastError, sizeof(lastError), "NONE");
  PC_SERIAL.println(F("CLEAR_ERR:OK"));
}


void setLastWarning(const char* warningCode) { safeCopy(lastWarning, sizeof(lastWarning), warningCode); }
void setLastError(const char* errorCode) { safeCopy(lastError, sizeof(lastError), errorCode); }


const char* systemStateToText() {
  switch (systemState) {
    case SYSTEM_NORMAL:  return "NORMAL";
    case SYSTEM_STOPPED: return "STOPPED";
    case SYSTEM_ERROR:   return "ERROR";
  }
  return "UNKNOWN";
}


const char* motionStateToText() {
  switch (motionState) {
    case MOTION_IDLE:          return "IDLE";
    case MOTION_MOVING_VOLUME: return "MOVING_VOLUME";
    case MOTION_MOVING_VALVE:  return "MOVING_VALVE";
  }
  return "UNKNOWN";
}


const char* thermalStateToText() {
  switch (thermalState) {
    case THERMAL_OFF:          return "OFF";
    case THERMAL_CONTROLLING:  return "CONTROLLING";
    case THERMAL_FAN_COOLDOWN: return "FAN_COOLDOWN";
    case THERMAL_ERROR:        return "ERROR";
  }
  return "UNKNOWN";
}


const char* tecModeToText() {
  switch (tecMode) {
    case TEC_MODE_OFF:     return "OFF";
    case TEC_MODE_HEATING: return "HEATING";
    case TEC_MODE_COOLING: return "COOLING";
  }
  return "UNKNOWN";
}


void updateStateMachine() {
  // Motion state machine.
  // This is where discrete fluidic operations are advanced step-by-step.
  // It does not use long blocking loops; it checks feedback periodically and
  // returns to loop(), so serial commands and temperature safety remain active.
  if (systemState != SYSTEM_NORMAL) return;
  switch (motionState) {
    case MOTION_MOVING_VOLUME: updateVolumeMove(); break;
    case MOTION_MOVING_VALVE:  updateValveMove(); break;
    case MOTION_IDLE:
    default: break;
  }
}


// ============================================================================
// Volume command processing and state-machine update
// ============================================================================

void processVolumeCommand(const char* cmd) {
  // VOL:xxx command.
  // The value xxx is an absolute syringe position in microliters, not a relative
  // dispense amount. For example, VOL:500 means move to the calibrated 500 uL
  // position and reply only after feedback confirms the move.

  const char* value = cmd + 4;
  if (!isFloatText(value)) {
    setLastError("INVALID_NUMBER");
    PC_SERIAL.println(F("ERR:INVALID_NUMBER"));
    return;
  }

  float requestedVolumeUL = atof(value);
  if (requestedVolumeUL < MIN_VOLUME_UL || requestedVolumeUL > activeMaxVolumeUL) {
    setLastError("VOL_RANGE");
    PC_SERIAL.println(F("ERR:VOL_RANGE"));
    return;
  }
  startVolumeMove(requestedVolumeUL, cmd);
}


void startVolumeMove(float requestedVolumeUL, const char* originalCmd) {
  // Start a non-blocking volume move.
  // This function sends the actuator signal once, stores the target, and then
  // lets updateVolumeMove() check the feedback over time.

  if (!actuatorFeedbackPlausible()) {
    enterErrorState("ACTUATOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:ACTUATOR_NOT_CONNECTED"));
    return;
  }

  activeTargetVolumeUL = requestedVolumeUL;
  activeTargetSignalUS = volumeToActuatorSignalUS(requestedVolumeUL);
  safeCopy(activeVolumeCommand, sizeof(activeVolumeCommand), originalCmd);
  previousVolumeUL = INVALID_VOLUME_READING;
  currentVolumeUL = INVALID_VOLUME_READING;
  volumeCheckCount = 0;
  volumeFeedbackRetryCount = 0;
  volumeMoveStartMS = millis();
  lastVolumeCheckMS = millis();

  moveToActuatorSignalUS(activeTargetSignalUS);
  volumeMoveActive = true;
  motionState = MOTION_MOVING_VOLUME;
}


void updateVolumeMove() {
  // Non-blocking actuator feedback check.
  // Called repeatedly from updateStateMachine(). It waits for the rolling
  // feedback volume to become stable and close to the target. On success it
  // prints VOL:<target>. A stable out-of-tolerance reading gets one bounded
  // feedback correction before entering ERROR. The overall timeout is unchanged.

  if (!volumeMoveActive) {
    motionState = MOTION_IDLE;
    return;
  }

  unsigned long now = millis();

  if (now - volumeMoveStartMS > VOLUME_MOVE_TIMEOUT_MS) {
    failVolumeMove("VOL_TIMEOUT");
    return;
  }

  if (now - lastVolumeCheckMS < VOLUME_STABILITY_INTERVAL_MS) {
    return;
  }
  lastVolumeCheckMS = now;
  volumeCheckCount++;

  float raw = readRawFeedback();

  if (raw < RAW_FEEDBACK_MIN_PLAUSIBLE || raw > RAW_FEEDBACK_MAX_PLAUSIBLE) {
    enterErrorState("ACTUATOR_FB_RANGE");
    PC_SERIAL.println(F("ERR:ACTUATOR_FB_RANGE"));
    return;
  }

  currentVolumeUL = (int)round(rawFeedbackToVolume(raw));

  if (previousVolumeUL != INVALID_VOLUME_READING &&
      abs(currentVolumeUL - previousVolumeUL) <= VOLUME_STABILITY_TOLERANCE_UL) {
    float errorUL = currentVolumeUL - activeTargetVolumeUL;

    if (abs(errorUL) <= VOL_FEEDBACK_ACCEPT_TOLERANCE_UL) {
      finishVolumeMoveSuccess();
    }
    else if (volumeFeedbackRetryCount < MAX_VOLUME_FEEDBACK_RETRIES) {
      volumeFeedbackRetryCount++;

      // The actuator already receives continuous PWM: repeating the same pulse
      // cannot correct a stable position error. Apply one error-based correction
      // using the calibrated volume-to-travel scale. Never command outside the
      // syringe's calibrated 0..CAP travel, even when feedback is inaccurate.
      float correctionUS = -errorUL / activeMaxVolumeUL *
                           SYRINGE_STROKE_MM * ACTUATOR_US_PER_MM;
      int minSignalUS = volumeToActuatorSignalUS(MIN_VOLUME_UL);
      int maxSignalUS = volumeToActuatorSignalUS(activeMaxVolumeUL);
      activeTargetSignalUS = constrainInt(
        (int)round(activeTargetSignalUS + correctionUS), minSignalUS, maxSignalUS);
      moveToActuatorSignalUS(activeTargetSignalUS);

      // Require fresh stability samples for this attempt. Do not reset the
      // overall start time, target volume, or motion state; STOP remains live.
      previousVolumeUL = INVALID_VOLUME_READING;
      volumeCheckCount = 0;
      lastVolumeCheckMS = now;
      PC_SERIAL.print(F("WARN:VOL_RETRY:"));
      PC_SERIAL.println(currentVolumeUL);
    }
    else {
      failVolumeMove("VOL_FB");
    }
    return;
  }

  previousVolumeUL = currentVolumeUL;

  if (volumeCheckCount >= MAX_VOLUME_STABILITY_READS) {
    failVolumeMove("VOL_STABILITY");
  }
}


void finishVolumeMoveSuccess() {
  volumeMoveActive = false;
  motionState = MOTION_IDLE;
  // Keep lastError for diagnostics until CLEAR_ERR or RESET.

  PC_SERIAL.print(F("VOL:"));
  PC_SERIAL.println((int)round(activeTargetVolumeUL));
}


void failVolumeMove(const char* errorCode) {
  volumeMoveActive = false;
  motionState = MOTION_IDLE;
  enterErrorState(errorCode);

  PC_SERIAL.print(F("ERR:"));
  PC_SERIAL.print(errorCode);
  PC_SERIAL.print(F(":"));
  PC_SERIAL.println(currentVolumeUL);
}


void moveToActuatorSignalUS(int signalUS) {
  signalUS = constrainInt(signalUS, MIN_ACTUATOR_SIGNAL_US, MAX_ACTUATOR_SIGNAL_US);

  if (!actuatorAttached) {
    actuator.attach(ACTUATOR_SIGNAL_PIN, PULSE_RETRACT_US, PULSE_EXTEND_US);
    actuatorAttached = true;
  }

  actuator.writeMicroseconds(signalUS);
}


void holdActuatorAtCurrentFeedbackPosition() {
  // This actuator needs a continuous PWM signal to hold/control position.
  // During STOP or ERROR, command the best available estimate of the current
  // position rather than leaving the previous destination command active.
  if (!actuatorAttached) return;

  float raw = readRawFeedback();
  bool liveFeedbackValid =
    raw >= RAW_FEEDBACK_MIN_PLAUSIBLE && raw <= RAW_FEEDBACK_MAX_PLAUSIBLE;

  if (!liveFeedbackValid) {
    // If feedback failed during motion, fall back to the most recent valid value.
    raw = lastKnownValidRawFeedback;
    if (isnan(raw) ||
        raw < RAW_FEEDBACK_MIN_PLAUSIBLE ||
        raw > RAW_FEEDBACK_MAX_PLAUSIBLE) {
      setLastWarning("ACT_HOLD_FB_UNAVAILABLE");
      return;
    }
    setLastWarning("ACT_HOLD_LAST_VALID_FB");
  }

  float currentVolume = rawFeedbackToVolume(raw);
  int holdSignalUS = volumeToActuatorSignalUS(currentVolume);
  actuator.writeMicroseconds(holdSignalUS);
}


int volumeToActuatorSignalUS(float desiredVolumeUL) {
  desiredVolumeUL = clampFloat(desiredVolumeUL, MIN_VOLUME_UL, activeMaxVolumeUL);

  float actuatorMoveMM = desiredVolumeUL / activeMaxVolumeUL * SYRINGE_STROKE_MM;
  actuatorMoveMM = clampFloat(actuatorMoveMM, 0.0, ACTUATOR_MAX_STROKE_MM);

  float signalUS = ACTUATOR_SIGNAL_BASE_US +
                   actuatorMoveMM * ACTUATOR_US_PER_MM +
                   ACTUATOR_SIGNAL_OFFSET_US;

  signalUS = clampFloat(signalUS, MIN_ACTUATOR_SIGNAL_US, MAX_ACTUATOR_SIGNAL_US);

  return (int)round(signalUS);
}


// ============================================================================
// Actuator feedback
// ============================================================================

void processLinearActuatorRawFeedbackDebugCommand() {
  float raw = readRawFeedback();

  PC_SERIAL.print(F("RAW:"));
  PC_SERIAL.println(raw, 1);
}


void printVolumeFeedback() {
  if (!actuatorFeedbackPlausible()) {
    setLastError("ACTUATOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:ACTUATOR_NOT_CONNECTED"));
    return;
  }

  int volumeUL = readInstantVolumeFeedback();

  if (volumeUL == INVALID_VOLUME_READING) {
    return;
  }

  PC_SERIAL.print(F("VOL:"));
  PC_SERIAL.println(volumeUL);
}


void seedRawFeedbackAverage() {
  long sum = 0;
  for (int i = 0; i < RAW_FEEDBACK_ROLLING_COUNT; i++) {
    sum += analogRead(POSITION_FB_PIN);
  }
  rawFeedbackAverage = sum / (float)RAW_FEEDBACK_ROLLING_COUNT;
  rawFeedbackReady = true;
  if (rawFeedbackAverage >= RAW_FEEDBACK_MIN_PLAUSIBLE &&
      rawFeedbackAverage <= RAW_FEEDBACK_MAX_PLAUSIBLE) {
    lastKnownValidRawFeedback = rawFeedbackAverage;
  }
  lastRawFeedbackSampleMS = millis();
}


void serviceActuatorFeedback() {
  // Non-blocking rolling average of the actuator feedback pin.
  // Instead of taking 100 analog samples with delay(), this takes one sample at
  // a time and updates an exponential/rolling average. This keeps the firmware
  // responsive to STOP and STATUS?.

  unsigned long now = millis();
  if (now - lastRawFeedbackSampleMS < RAW_FEEDBACK_SAMPLE_INTERVAL_MS) {
    return;
  }

  lastRawFeedbackSampleMS = now;
  float sample = analogRead(POSITION_FB_PIN);

  if (!rawFeedbackReady || isnan(rawFeedbackAverage)) {
    rawFeedbackAverage = sample;
    rawFeedbackReady = true;
  }
  else {
    rawFeedbackAverage = rawFeedbackAverage +
                         (sample - rawFeedbackAverage) / RAW_FEEDBACK_ROLLING_COUNT;
  }

  if (rawFeedbackAverage >= RAW_FEEDBACK_MIN_PLAUSIBLE &&
      rawFeedbackAverage <= RAW_FEEDBACK_MAX_PLAUSIBLE) {
    lastKnownValidRawFeedback = rawFeedbackAverage;
  }
}


float readRawFeedback() {
  if (!rawFeedbackReady || isnan(rawFeedbackAverage)) {
    seedRawFeedbackAverage();
  }
  return rawFeedbackAverage;
}


float rawFeedbackToVolume(float raw) {
  float denominator = activeRawAtMaxVolumeUL - activeRawAtMinVolumeUL;
  if (abs(denominator) < 0.001) {
    return MIN_VOLUME_UL;
  }

  float volumeUL =
    (raw - activeRawAtMinVolumeUL) /
    denominator * activeMaxVolumeUL;

  return clampFloat(volumeUL, MIN_VOLUME_UL, activeMaxVolumeUL);
}


int readInstantVolumeFeedback() {
  float raw = readRawFeedback();

  if (raw < RAW_FEEDBACK_MIN_PLAUSIBLE || raw > RAW_FEEDBACK_MAX_PLAUSIBLE) {
    setLastError("ACTUATOR_FB_RANGE");
    PC_SERIAL.println(F("ERR:ACTUATOR_FB_RANGE"));
    return INVALID_VOLUME_READING;
  }

  return (int)round(rawFeedbackToVolume(raw));
}


bool actuatorFeedbackPlausible() {
  float raw = readRawFeedback();
  return raw >= RAW_FEEDBACK_MIN_PLAUSIBLE && raw <= RAW_FEEDBACK_MAX_PLAUSIBLE;
}


// ============================================================================
// Channel command processing and state-machine update
// ============================================================================

void processChannelCommand(const char* cmd) {
  // CH:g-c command.
  // g is logical valve group, normally 1 or 2.
  // c is the target channel number, normally 1 through 8.
  // Example: CH:1-3 moves valve group 1 to channel 3.

  const char* colonPtr = strchr(cmd, ':');
  const char* dashPtr  = strchr(cmd, '-');
  if (colonPtr == NULL || dashPtr == NULL || dashPtr <= colonPtr) {
    setLastError("CH_FORMAT");
    PC_SERIAL.println(F("ERR:CH_FORMAT"));
    return;
  }

  char groupText[8];
  char channelText[8];
  size_t groupLen = dashPtr - colonPtr - 1;
  size_t channelLen = strlen(dashPtr + 1);
  if (groupLen == 0 || groupLen >= sizeof(groupText) || channelLen == 0 || channelLen >= sizeof(channelText)) {
    setLastError("CH_FORMAT");
    PC_SERIAL.println(F("ERR:CH_FORMAT"));
    return;
  }
  memcpy(groupText, colonPtr + 1, groupLen);
  groupText[groupLen] = '\0';
  safeCopy(channelText, sizeof(channelText), dashPtr + 1);

  if (!isIntegerText(groupText) || !isIntegerText(channelText)) {
    setLastError("INVALID_NUMBER");
    PC_SERIAL.println(F("ERR:INVALID_NUMBER"));
    return;
  }

  int logicalGroup  = atoi(groupText);
  int targetChannel = atoi(channelText);
  if (logicalGroup < 1 || logicalGroup > 2) { setLastError("CH_GROUP"); PC_SERIAL.println(F("ERR:CH_GROUP")); return; }
  if (targetChannel < MIN_CHANNEL || targetChannel > MAX_CHANNEL) { setLastError("CH_RANGE"); PC_SERIAL.println(F("ERR:CH_RANGE")); return; }
  startChannelMove(logicalGroup, targetChannel, cmd);
}


void startChannelMove(int logicalGroup, int targetChannel, const char* originalCmd) {
  int servoID = getServoIDFromLogicalGroup(logicalGroup);
  if (!detectST3215Servo(servoID)) {
    if (logicalGroup == 1) { enterErrorState("VALVE1_NOT_CONNECTED"); PC_SERIAL.println(F("ERR:VALVE1_NOT_CONNECTED")); }
    else { enterErrorState("VALVE2_NOT_CONNECTED"); PC_SERIAL.println(F("ERR:VALVE2_NOT_CONNECTED")); }
    return;
  }
  safeCopy(activeChannelCommand, sizeof(activeChannelCommand), originalCmd);
  beginActiveValveStage(logicalGroup, targetChannel, 0);
  valveMoveActive = true;
  motionState = MOTION_MOVING_VALVE;
}


void beginActiveValveStage(int logicalGroup, int targetChannel, int stage) {
  activeLogicalGroup = logicalGroup;
  activeTargetChannel = targetChannel;
  activeValveStage = stage;
  activeServoID = getServoIDFromLogicalGroup(logicalGroup);
  activeTargetPosition = getGoalPositionForChannel(logicalGroup, targetChannel);
  valveCheckCount = 0;
  valveMoveStartMS = millis();
  lastValveCheckMS = millis();

  st3215Servo.EnableTorque(activeServoID, 1);
  st3215Servo.WritePosEx(activeServoID, activeTargetPosition, ST3215_MOVE_SPEED, ST3215_MOVE_ACC);
}


void updateValveMove() {
  // Non-blocking ST3215 valve feedback check.
  // The command reply is delayed until the servo position is close enough to the
  // target. This protects the fluidic protocol from pumping through the wrong
  // channel while still allowing STOP and STATUS? during movement.

  if (!valveMoveActive) {
    motionState = MOTION_IDLE;
    return;
  }

  unsigned long now = millis();

  if (now - valveMoveStartMS > VALVE_MOVE_TIMEOUT_MS) {
    failValveMove("CH_TIMEOUT");
    return;
  }

  if (now - lastValveCheckMS < CH_FEEDBACK_CHECK_INTERVAL_MS) {
    return;
  }
  lastValveCheckMS = now;
  valveCheckCount++;

  int currentPosition = st3215Servo.ReadPos(activeServoID);
  if (currentPosition != -1) {
    int positionError = circularPositionError(currentPosition, activeTargetPosition);

    if (positionError <= CH_POSITION_TOLERANCE_STEPS) {
      // If moving logical group 2, also link logical group 1 to CH_LINK_CHANNEL.
      if (startsWithC(activeChannelCommand, "CH:2-") && activeValveStage == 0) {
        if (!detectST3215Servo(SERVO_ID_CH1)) {
          enterErrorState("VALVE1_NOT_CONNECTED");
          PC_SERIAL.println(F("ERR:VALVE1_NOT_CONNECTED"));
          return;
        }
        beginActiveValveStage(1, CH_LINK_CHANNEL, 1);
        return;
      }

      finishValveMoveSuccess();
      return;
    }
  }

  if (valveCheckCount >= CH_FEEDBACK_MAX_CHECKS) {
    failValveMove("CH_FB");
  }
}


void finishValveMoveSuccess() {
  valveMoveActive = false;
  motionState = MOTION_IDLE;
  // Keep lastError for diagnostics until CLEAR_ERR or RESET.
  PC_SERIAL.println(activeChannelCommand);
}


void failValveMove(const char* errorCode) {
  valveMoveActive = false;
  motionState = MOTION_IDLE;
  enterErrorState(errorCode);

  PC_SERIAL.print(F("ERR:"));
  PC_SERIAL.print(errorCode);
  PC_SERIAL.print(F(":"));
  PC_SERIAL.println(activeServoID);
}


// ============================================================================
// Channel feedback and channel-position conversion
// ============================================================================

void printChannelFeedback() {
  int positionCH1 = st3215Servo.ReadPos(SERVO_ID_CH1);
  int positionCH2 = st3215Servo.ReadPos(SERVO_ID_CH2);
  int channelCH1 = 0;
  int channelCH2 = 0;

  PC_SERIAL.print(F("CH:1-"));
  if (positionCH1 == -1 || !valvePositionIsAligned(1, positionCH1, &channelCH1)) {
    PC_SERIAL.println(F("ERR"));
  }
  else {
    PC_SERIAL.println(channelCH1);
  }

  PC_SERIAL.print(F("CH:2-"));
  if (positionCH2 == -1 || !valvePositionIsAligned(2, positionCH2, &channelCH2)) {
    PC_SERIAL.println(F("ERR"));
  }
  else {
    PC_SERIAL.println(channelCH2);
  }
}


void printLinkChannel() {
  PC_SERIAL.print(F("LINK:1-"));
  PC_SERIAL.println(CH_LINK_CHANNEL);
}


bool detectST3215Servo(int servoID) {
  int position = st3215Servo.ReadPos(servoID);
  return position != -1;
}


int circularPositionError(int currentPosition, int targetPosition) {
  int rawError = abs(currentPosition - targetPosition);
  return min(rawError, 4096 - rawError);
}


int positionToNearestChannel(int logicalGroup, int position) {
  int offset = getChannelOffset(logicalGroup);

  float channelFloat = ((float)(position - offset) / (float)CH_STEP_SIZE) + 1.0;
  int nearestChannel = (int)round(channelFloat);

  return constrainInt(nearestChannel, MIN_CHANNEL, MAX_CHANNEL);
}


bool valvePositionIsAligned(int logicalGroup, int position, int* channelOut) {
  if (position < ST3215_POSITION_MIN || position > ST3215_POSITION_MAX) return false;

  int nearestChannel = positionToNearestChannel(logicalGroup, position);
  int targetPosition = getGoalPositionForChannel(logicalGroup, nearestChannel);
  int positionError = circularPositionError(position, targetPosition);

  if (positionError > CH_POSITION_TOLERANCE_STEPS) return false;

  if (channelOut != NULL) *channelOut = nearestChannel;
  return true;
}


int getServoIDFromLogicalGroup(int logicalGroup) {
  if (logicalGroup == 1) return SERVO_ID_CH1;
  if (logicalGroup == 2) return SERVO_ID_CH2;
  return SERVO_ID_CH1;
}


int getChannelOffset(int logicalGroup) {
  if (logicalGroup == 1) return CH1_OFFSET;
  if (logicalGroup == 2) return CH2_OFFSET;
  return 0;
}


int getGoalPositionForChannel(int logicalGroup, int channel) {
  channel = constrainInt(channel, MIN_CHANNEL, MAX_CHANNEL);

  int offset = getChannelOffset(logicalGroup);
  int position = offset + (channel - 1) * CH_STEP_SIZE;

  return constrainInt(position, ST3215_POSITION_MIN, ST3215_POSITION_MAX);
}


// ============================================================================
// Temperature control
// ============================================================================

void processManualHeatingCommand(const char* cmd) {
  // H:xx manual open-loop heating command for thermal system identification.
  // Example: H:30 continuously commands +30% heating until H:0, TEMP:OFF,
  // TEMP:xx, STOP/ABORT, RESET/error, or the hard thermal safety limit.
  const char* value = cmd + 2;

  if (!isFloatText(value)) {
    setLastError("INVALID_NUMBER");
    PC_SERIAL.println(F("ERR:INVALID_NUMBER"));
    return;
  }

  float requestedPowerPercent = atof(value);
  if (requestedPowerPercent < 0.0 || requestedPowerPercent > 100.0) {
    setLastError("H_RANGE");
    PC_SERIAL.println(F("ERR:H_RANGE"));
    return;
  }

  // H:xx always takes ownership away from PID and manual cooling.
  temperatureControlEnabled = false;
  manualCoolingOverrideActive = false;
  manualCoolingPowerPercent = 0.0;
  piControlActive = false;
  lastPIOutputPowerPercent = 0.0;
  lastPIUpdateMS = 0;
  resetPIDDerivativeState();

  if (requestedPowerPercent <= 0.0) {
    manualHeatingOverrideActive = false;
    manualHeatingPowerPercent = 0.0;
    stopTEC();

    turnTemperatureFanOn();
    fanCooldownActive = true;
    fanCooldownStartMS = millis();
    thermalState = THERMAL_FAN_COOLDOWN;

    PC_SERIAL.println(F("H:0"));
    return;
  }

  // Require a temperature sensor so independent hard thermal safety shutdown
  // remains available during an open-loop heating experiment.
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);
  if (!temperatureSensorPresent) {
    manualHeatingOverrideActive = false;
    manualHeatingPowerPercent = 0.0;
    stopTEC();
    setLastError("TEMP_SENSOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:TEMP_SENSOR_NOT_CONNECTED"));
    return;
  }

  manualHeatingOverrideActive = true;
  manualHeatingPowerPercent = requestedPowerPercent;
  fanCooldownActive = false;
  thermalState = THERMAL_CONTROLLING;
  turnTemperatureFanOn();
  setTECHeatingPower(percentToPWM(manualHeatingPowerPercent));

  // Keep temperature sampling alive even if MEAS:ON is not enabled, so the
  // hard thermal safety checks still run. MATLAB can additionally send
  // MEAS:ON to receive one-second measurement records.
  lastTemperatureRequestMS = millis() - TEMP_SAMPLE_INTERVAL_MS;
  if (!temperatureConversionPending) requestTemperatureConversion();

  PC_SERIAL.print(F("H:"));
  PC_SERIAL.println(manualHeatingPowerPercent, 1);
}


void printManualHeatingStatus() {
  PC_SERIAL.print(F("H:"));
  PC_SERIAL.print(manualHeatingOverrideActive ? F("ON") : F("OFF"));
  PC_SERIAL.print(F(",POWER="));
  PC_SERIAL.println(manualHeatingOverrideActive ? manualHeatingPowerPercent : 0.0, 1);
}


void processManualCoolingCommand(const char* cmd) {
  // C:xx manual open-loop cooling command for thermal system identification.
  // Example: C:60 continuously commands -60% cooling until C:0, TEMP:OFF,
  // TEMP:xx, STOP/ABORT, RESET/error, or the hard thermal safety limit.
  const char* value = cmd + 2;

  if (!isFloatText(value)) {
    setLastError("INVALID_NUMBER");
    PC_SERIAL.println(F("ERR:INVALID_NUMBER"));
    return;
  }

  float requestedPowerPercent = atof(value);
  if (requestedPowerPercent < 0.0 || requestedPowerPercent > 100.0) {
    setLastError("C_RANGE");
    PC_SERIAL.println(F("ERR:C_RANGE"));
    return;
  }

  // C:xx always takes ownership away from PID and manual heating.
  temperatureControlEnabled = false;
  manualHeatingOverrideActive = false;
  manualHeatingPowerPercent = 0.0;
  piControlActive = false;
  lastPIOutputPowerPercent = 0.0;
  lastPIUpdateMS = 0;
  resetPIDDerivativeState();

  if (requestedPowerPercent <= 0.0) {
    manualCoolingOverrideActive = false;
    manualCoolingPowerPercent = 0.0;
    stopTEC();

    turnTemperatureFanOn();
    fanCooldownActive = true;
    fanCooldownStartMS = millis();
    thermalState = THERMAL_FAN_COOLDOWN;

    PC_SERIAL.println(F("C:0"));
    return;
  }

  // Require a temperature sensor so the independent hard safety shutdown remains
  // available during an open-loop cooling experiment.
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);
  if (!temperatureSensorPresent) {
    manualCoolingOverrideActive = false;
    manualCoolingPowerPercent = 0.0;
    stopTEC();
    setLastError("TEMP_SENSOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:TEMP_SENSOR_NOT_CONNECTED"));
    return;
  }

  manualCoolingOverrideActive = true;
  manualCoolingPowerPercent = requestedPowerPercent;
  fanCooldownActive = false;
  thermalState = THERMAL_CONTROLLING;
  turnTemperatureFanOn();
  setTECCoolingPower(percentToPWM(manualCoolingPowerPercent));

  // Keep temperature sampling alive even if MEAS:ON is not enabled, so the
  // 0-105 C hard safety window remains active. MATLAB can additionally send
  // MEAS:ON to receive one-second measurement records.
  lastTemperatureRequestMS = millis() - TEMP_SAMPLE_INTERVAL_MS;
  if (!temperatureConversionPending) requestTemperatureConversion();

  PC_SERIAL.print(F("C:"));
  PC_SERIAL.println(manualCoolingPowerPercent, 1);
}


void printManualCoolingStatus() {
  PC_SERIAL.print(F("C:"));
  PC_SERIAL.print(manualCoolingOverrideActive ? F("ON") : F("OFF"));
  PC_SERIAL.print(F(",POWER=-"));
  PC_SERIAL.println(manualCoolingOverrideActive ? manualCoolingPowerPercent : 0.0, 1);
}


void processTemperatureCommand(const char* cmd) {
  // TEMP:xx command.
  // This starts background temperature control and returns immediately after the
  // target is accepted. It does NOT block until the sample reaches temperature.
  // If a future protocol needs to wait for temperature, implement that as a
  // separate non-blocking state such as WAIT_TEMP.

  const char* value = cmd + 5;
  if (equalsIgnoreCaseC(value, "OFF")) { disableTemperatureControl(true); return; }
  if (!isFloatText(value)) { setLastError("INVALID_NUMBER"); PC_SERIAL.println(F("ERR:INVALID_NUMBER")); return; }

  float requestedTargetC = atof(value);
  if (requestedTargetC < MIN_TARGET_TEMP_C || requestedTargetC > MAX_TARGET_TEMP_C) {
    setLastError("TEMP_RANGE"); PC_SERIAL.println(F("ERR:TEMP_RANGE")); return;
  }

  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);
  if (!temperatureSensorPresent) { setLastError("TEMP_SENSOR_NOT_CONNECTED"); PC_SERIAL.println(F("ERR:TEMP_SENSOR_NOT_CONNECTED")); return; }

  // A TEMP setpoint exits either manual open-loop mode before PID takes over.
  if (manualHeatingOverrideActive || manualCoolingOverrideActive) {
    manualHeatingOverrideActive = false;
    manualHeatingPowerPercent = 0.0;
    manualCoolingOverrideActive = false;
    manualCoolingPowerPercent = 0.0;
    stopTEC();
  }

  // Every newly enabled or genuinely changed TEMP command starts a fresh
  // full-range PID session. Assign the target before resetPIController() so the
  // PID baseline can be seeded from equilibrium calibration for the NEW target.
  bool wasTemperatureControlEnabled = temperatureControlEnabled;
  bool targetChanged = abs(requestedTargetC - targetTemperatureC) > 0.01;

  targetTemperatureC = requestedTargetC;
  resetPIController(targetChanged || !wasTemperatureControlEnabled);
  temperatureControlEnabled = true;

  // Force the next completed conversion to apply the new target immediately.
  lastTemperatureControlUpdateMS = millis() - TEMP_SAMPLE_INTERVAL_MS;
  if (!wasTemperatureControlEnabled) {
    lastActiveTECMode = TEC_MODE_OFF;
  }
  fanCooldownActive = false;
  thermalState = THERMAL_CONTROLLING;
  turnTemperatureFanOn();
  // Keep lastError for diagnostics until CLEAR_ERR or RESET.

  if (!temperatureConversionPending) requestTemperatureConversion();
  PC_SERIAL.print(F("TEMP:"));
  PC_SERIAL.println(targetTemperatureC, 1);
}


void printTemperatureStatus() {
  PC_SERIAL.print(F("TEMP:"));
  if (temperatureReadingIsValid(latestTemperatureC)) PC_SERIAL.print(latestTemperatureC, 2);
  else PC_SERIAL.print(F("NA"));
  PC_SERIAL.print(F(",TARGET="));
  PC_SERIAL.print(targetTemperatureC, 1);
  PC_SERIAL.print(F(",CTRL="));
  PC_SERIAL.print(temperatureControlEnabled ? "ON" : "OFF");
  PC_SERIAL.print(F(",MANUAL_HEAT="));
  PC_SERIAL.print(manualHeatingOverrideActive ? "ON" : "OFF");
  PC_SERIAL.print(F(",MANUAL_COOL="));
  PC_SERIAL.print(manualCoolingOverrideActive ? "ON" : "OFF");
  PC_SERIAL.print(F(",TEC="));
  PC_SERIAL.print(tecModeToText());
  PC_SERIAL.print(F(",POWER="));
  PC_SERIAL.print(currentTECPowerPercent);
  PC_SERIAL.print(F(",SENSOR="));
  PC_SERIAL.println(temperatureSensorPresent ? "OK" : "MISSING");
}


void serviceTemperatureControl() {
  // Background temperature service.
  // PID control and manual H:xx/C:xx modes keep background temperature sampling alive.
  // MEAS:ON requests conversions every second for logging, while PID control
  // decisions remain on the normal 2-second cadence. Manual H:xx/C:xx power is held
  // continuously by PWM and is not recomputed from temperature.

  if (!temperatureControlEnabled &&
      !manualHeatingOverrideActive &&
      !manualCoolingOverrideActive &&
      !continuousTemperatureDebugEnabled &&
      !manualTemperatureMeasurementPending &&
      !temperatureConversionPending) {
    return;
  }

  unsigned long now = millis();

  bool periodicMeasurementEnabled =
    temperatureControlEnabled || manualHeatingOverrideActive || manualCoolingOverrideActive || continuousTemperatureDebugEnabled;

  unsigned long requestIntervalMS =
    continuousTemperatureDebugEnabled
      ? TEMP_DEBUG_SAMPLE_INTERVAL_MS
      : TEMP_SAMPLE_INTERVAL_MS;

  if (periodicMeasurementEnabled &&
      !temperatureConversionPending &&
      now - lastTemperatureRequestMS >= requestIntervalMS) {
    requestTemperatureConversion();
  }

  if (temperatureConversionPending &&
      now - temperatureConversionStartMS >= DS18B20_CONVERSION_MS) {
    readCompletedTemperatureConversion();
  }
}


void requestTemperatureConversion() {
  temperatureSensors.requestTemperatures();
  temperatureConversionPending = true;
  temperatureConversionStartMS = millis();
  lastTemperatureRequestMS = temperatureConversionStartMS;
}


bool readCompletedTemperatureConversion() {
  temperatureConversionPending = false;

  float measuredTemperatureC = temperatureSensors.getTempCByIndex(0);
  if (!temperatureReadingIsValid(measuredTemperatureC)) {
    latestTemperatureC = NAN;
    temperatureSensorPresent = false;
    manualTemperatureMeasurementPending = false;
    continuousTemperatureDebugEnabled = false;

    stopTEC();
    if (temperatureControlEnabled || manualHeatingOverrideActive || manualCoolingOverrideActive) {
      enterErrorState("TEMP_SENSOR");
    }
    else {
      setLastError("TEMP_SENSOR");
    }
    PC_SERIAL.println(F("ERR:TEMP_SENSOR"));
    return false;
  }

  temperatureSensorPresent = true;
  latestTemperatureC = measuredTemperatureC;

  if (latestTemperatureC >= HARD_OVERTEMP_C) {
    continuousTemperatureDebugEnabled = false;
    enterErrorState("OVERTEMP");
    PC_SERIAL.println(F("ERR:OVERTEMP"));
    return false;
  }

  if (latestTemperatureC <= HARD_UNDERTEMP_C) {
    continuousTemperatureDebugEnabled = false;
    enterErrorState("UNDERTEMP");
    PC_SERIAL.println(F("ERR:UNDERTEMP"));
    return false;
  }

  unsigned long now = millis();

  // MEAS:ON increases measurement/reporting frequency only. The normal TEC
  // decision interval remains 2 seconds so enabling debug does not change the
  // thermal-control behavior being observed.
  if (temperatureControlEnabled &&
      now - lastTemperatureControlUpdateMS >= TEMP_SAMPLE_INTERVAL_MS) {
    applyTemperatureControl();
    lastTemperatureControlUpdateMS = now;
  }

  bool manualReplyPending = manualTemperatureMeasurementPending;

  if (manualReplyPending) {
    manualTemperatureMeasurementPending = false;
    PC_SERIAL.print(F("TEMP:"));
    PC_SERIAL.println(latestTemperatureC, 2);
  }

  if (continuousTemperatureDebugEnabled) {
    printTemperatureDebugFeedback();
  }
  else if (!manualReplyPending &&
           (temperatureControlEnabled || manualHeatingOverrideActive || manualCoolingOverrideActive) &&
           verboseMode) {
    printTemperatureControlFeedback();
  }

  return true;
}


bool temperatureReadingIsValid(float temperatureC) {
  if (isnan(temperatureC)) return false;
  if (temperatureC == DEVICE_DISCONNECTED_C) return false;

  return temperatureC >= MIN_VALID_SENSOR_TEMP_C &&
         temperatureC <= MAX_VALID_SENSOR_TEMP_C;
}


int pwmValueToPercent(int pwmValue) {
  pwmValue = constrainInt(pwmValue, 0, 255);
  return (int)round((pwmValue * 100.0) / 255.0);
}


void printTemperatureControlFeedback() {
  PC_SERIAL.print(F("TEMP:"));
  PC_SERIAL.print(latestTemperatureC, 2);
  PC_SERIAL.print(F(",POWER="));
  PC_SERIAL.print(currentTECPowerPercent);
  PC_SERIAL.print(F(",TEC="));
  PC_SERIAL.println(tecModeToText());
}


void printTemperatureDebugFeedback() {
  // Debug stream format:
  //   23.47, +30%
  // Positive duty means heating, negative duty means cooling, and 0% means
  // that the H-bridge is disabled.
  PC_SERIAL.print(latestTemperatureC, 2);
  PC_SERIAL.print(F(", "));

  if (currentTECPowerPercent > 0) {
    PC_SERIAL.print('+');
  }

  PC_SERIAL.print(currentTECPowerPercent);
  PC_SERIAL.println('%');
}


int percentToPWM(float percent) {
  percent = clampFloat(percent, 0.0, 100.0);
  return constrainInt((int)round(percent * 255.0 / 100.0), 0, 255);
}


float getEquilibriumPowerSeedPercent(float targetC) {
  // Use calibrated/estimated equilibrium points as the PID feedforward baseline.
  // PID remains free to command anywhere from -100% cooling to +100% heating.
  //
  // Piecewise-linear equilibrium calibration:
  //   4  -> 37 C : -71.2% -> +11.5%
  //   37 -> 45 C : +11.5% -> +20.0%
  //   45 -> 60 C : +20.0% -> +33.6%
  //   60 -> 80 C : +33.6% -> +57.3%
  //   80 -> 95 C : +57.3% -> +74.7%
  //
  // Below/above the calibrated target range, hold the nearest endpoint.
  if (targetC <= EQ_CAL_TEMP_1_C) {
    return EQ_CAL_POWER_1_PERCENT;
  }

  if (targetC < EQ_CAL_TEMP_2_C) {
    float fraction =
      (targetC - EQ_CAL_TEMP_1_C) /
      (EQ_CAL_TEMP_2_C - EQ_CAL_TEMP_1_C);

    return EQ_CAL_POWER_1_PERCENT +
      fraction * (EQ_CAL_POWER_2_PERCENT - EQ_CAL_POWER_1_PERCENT);
  }

  if (targetC < EQ_CAL_TEMP_3_C) {
    float fraction =
      (targetC - EQ_CAL_TEMP_2_C) /
      (EQ_CAL_TEMP_3_C - EQ_CAL_TEMP_2_C);

    return EQ_CAL_POWER_2_PERCENT +
      fraction * (EQ_CAL_POWER_3_PERCENT - EQ_CAL_POWER_2_PERCENT);
  }

  if (targetC < EQ_CAL_TEMP_4_C) {
    float fraction =
      (targetC - EQ_CAL_TEMP_3_C) /
      (EQ_CAL_TEMP_4_C - EQ_CAL_TEMP_3_C);

    return EQ_CAL_POWER_3_PERCENT +
      fraction * (EQ_CAL_POWER_4_PERCENT - EQ_CAL_POWER_3_PERCENT);
  }

  if (targetC < EQ_CAL_TEMP_5_C) {
    float fraction =
      (targetC - EQ_CAL_TEMP_4_C) /
      (EQ_CAL_TEMP_5_C - EQ_CAL_TEMP_4_C);

    return EQ_CAL_POWER_4_PERCENT +
      fraction * (EQ_CAL_POWER_5_PERCENT - EQ_CAL_POWER_4_PERCENT);
  }

  if (targetC < EQ_CAL_TEMP_6_C) {
    float fraction =
      (targetC - EQ_CAL_TEMP_5_C) /
      (EQ_CAL_TEMP_6_C - EQ_CAL_TEMP_5_C);

    return EQ_CAL_POWER_5_PERCENT +
      fraction * (EQ_CAL_POWER_6_PERCENT - EQ_CAL_POWER_5_PERCENT);
  }

  return EQ_CAL_POWER_6_PERCENT;
}

void resetPIDDerivativeState() {
  pidDerivativeInitialized = false;
  pidLastTemperatureC = NAN;
  pidLastTemperatureMS = 0;
  pidFilteredTemperatureRateCPerS = 0.0;
  lastPIDDerivativePowerPercent = 0.0;
}


void updatePIDTemperatureRate(float measuredTemperatureC) {
  // Estimate dT/dt from successive completed control measurements.
  // This is derivative-on-measurement, not derivative-on-error, so changing
  // TEMP:xx does not create a derivative kick.
  unsigned long now = millis();

  if (!pidDerivativeInitialized ||
      !temperatureReadingIsValid(pidLastTemperatureC) ||
      pidLastTemperatureMS == 0) {
    pidDerivativeInitialized = true;
    pidLastTemperatureC = measuredTemperatureC;
    pidLastTemperatureMS = now;
    pidFilteredTemperatureRateCPerS = 0.0;
    return;
  }

  unsigned long elapsedMS = now - pidLastTemperatureMS;
  if (elapsedMS > 0 && elapsedMS < 30000UL) {
    float dtSeconds = elapsedMS / 1000.0;
    float rawRateCPerS =
      (measuredTemperatureC - pidLastTemperatureC) / dtSeconds;

    pidFilteredTemperatureRateCPerS =
      PID_D_FILTER_ALPHA * rawRateCPerS +
      (1.0 - PID_D_FILTER_ALPHA) * pidFilteredTemperatureRateCPerS;
  }

  pidLastTemperatureC = measuredTemperatureC;
  pidLastTemperatureMS = now;
}


void resetPIController(bool resetLearnedPower) {
  // Function name retained for command/code compatibility. The controller is
  // now full-range PID; there is no RAMP-to-PID latch state.
  piControlActive = false;
  lastPIOutputPowerPercent = 0.0;
  lastPIUpdateMS = 0;
  resetPIDDerivativeState();

  if (resetLearnedPower) {
    piIntegralPowerPercent =
      getEquilibriumPowerSeedPercent(targetTemperatureC);
  }
}


float getActivePIDDerivativeGain(bool useCoolingPID, float temperatureErrorC) {
  // Heating uses the fixed default derivative gain.
  if (!useCoolingPID) {
    return HEAT_PID_KD_PERCENT_SECOND_PER_C;
  }

  // Cooling uses strong derivative braking while approaching the target, then
  // reduces Kd near equilibrium so DS18B20 quantization does not create large
  // TEC power oscillations.
  float absErrorC = abs(temperatureErrorC);

  if (absErrorC <= COOL_PID_KD_NEAR_TARGET_ERROR_C) {
    return COOL_PID_KD_NEAR_TARGET_PERCENT_SECOND_PER_C;
  }

  if (absErrorC >= COOL_PID_KD_FULL_ERROR_C) {
    return COOL_PID_KD_PERCENT_SECOND_PER_C;
  }

  // Smooth linear transition between the quiet and full-damping regions.
  float blendFraction =
    (absErrorC - COOL_PID_KD_NEAR_TARGET_ERROR_C) /
    (COOL_PID_KD_FULL_ERROR_C - COOL_PID_KD_NEAR_TARGET_ERROR_C);

  return COOL_PID_KD_NEAR_TARGET_PERCENT_SECOND_PER_C +
    blendFraction *
    (COOL_PID_KD_PERCENT_SECOND_PER_C -
     COOL_PID_KD_NEAR_TARGET_PERCENT_SECOND_PER_C);
}


float updatePIDPower(float temperatureErrorC) {
  // Signed full-range PID with derivative on measured temperature.
  // Positive output heats; negative output cools.
  //
  // Gain scheduling is based on the calibrated equilibrium-power sign for the
  // requested TARGET, not on the instantaneous output sign. This means a 4 C
  // session keeps the cooling-tuned dynamics even if PID briefly adds heat to
  // brake an undershoot, while 37/45/60/80/95 C sessions keep the heating
  // gains even if PID briefly commands cooling to brake an overshoot.
  unsigned long now = millis();
  float dtSeconds = TEMP_SAMPLE_INTERVAL_MS / 1000.0;

  if (piControlActive && lastPIUpdateMS != 0) {
    unsigned long elapsedMS = now - lastPIUpdateMS;
    if (elapsedMS > 0 && elapsedMS < 30000UL) {
      dtSeconds = elapsedMS / 1000.0;
    }
  }

  float equilibriumSeed =
    getEquilibriumPowerSeedPercent(targetTemperatureC);

  bool useCoolingPID = equilibriumSeed < 0.0;

  float kp = useCoolingPID ?
    COOL_PID_KP_PERCENT_PER_C :
    HEAT_PID_KP_PERCENT_PER_C;

  float ki = useCoolingPID ?
    COOL_PID_KI_PERCENT_PER_C_SECOND :
    HEAT_PID_KI_PERCENT_PER_C_SECOND;

  float kd =
    getActivePIDDerivativeGain(useCoolingPID, temperatureErrorC);

  float integralWindowC = useCoolingPID ?
    COOL_PID_INTEGRAL_ACTIVE_WINDOW_C :
    HEAT_PID_INTEGRAL_ACTIVE_WINDOW_C;

  // Heating profile: default tuned profile -- integral is active inside +/-1 C.
  // Cooling profile: use a narrower +/-0.5 C window and wait until the thermal
  // motion is slow before integrating. This prevents the I term from adding
  // excessive cooling while the cold plate is still approaching 4 C quickly.
  bool integralActive =
    abs(temperatureErrorC) <= integralWindowC;

  if (useCoolingPID) {
    integralActive = integralActive &&
      abs(pidFilteredTemperatureRateCPerS) <= COOL_PID_INTEGRAL_RATE_MAX_C_PER_S;
  }

  float proposedIntegral = piIntegralPowerPercent;

  if (integralActive) {
    proposedIntegral =
      piIntegralPowerPercent +
      ki * temperatureErrorC * dtSeconds;

    proposedIntegral = clampFloat(
      proposedIntegral,
      PID_MIN_POWER_PERCENT,
      PID_MAX_POWER_PERCENT
    );
  }

  float proportionalPower =
    kp * temperatureErrorC;

  float derivativePower =
    -kd * pidFilteredTemperatureRateCPerS;

  float proposedOutput =
    proposedIntegral + proportionalPower + derivativePower;

  bool saturatingHigh =
    proposedOutput > PID_MAX_POWER_PERCENT && temperatureErrorC > 0.0;

  bool saturatingLow =
    proposedOutput < PID_MIN_POWER_PERCENT && temperatureErrorC < 0.0;

  if (integralActive && !saturatingHigh && !saturatingLow) {
    piIntegralPowerPercent = proposedIntegral;
  }

  float outputPercent =
    piIntegralPowerPercent + proportionalPower + derivativePower;

  outputPercent = clampFloat(
    outputPercent,
    PID_MIN_POWER_PERCENT,
    PID_MAX_POWER_PERCENT
  );

  lastPIDDerivativePowerPercent = derivativePower;
  lastPIOutputPowerPercent = outputPercent;
  lastPIUpdateMS = now;
  return outputPercent;
}

void printPIStatus() {
  // PI? command is retained for GUI compatibility, but reports full PID status.
  float equilibriumSeed =
    getEquilibriumPowerSeedPercent(targetTemperatureC);

  bool useCoolingPID = equilibriumSeed < 0.0;

  float kp = useCoolingPID ?
    COOL_PID_KP_PERCENT_PER_C :
    HEAT_PID_KP_PERCENT_PER_C;

  float ki = useCoolingPID ?
    COOL_PID_KI_PERCENT_PER_C_SECOND :
    HEAT_PID_KI_PERCENT_PER_C_SECOND;

  float statusTemperatureErrorC =
    temperatureReadingIsValid(latestTemperatureC) ?
    (targetTemperatureC - latestTemperatureC) : 999.0;

  float kd =
    getActivePIDDerivativeGain(useCoolingPID, statusTemperatureErrorC);

  float integralWindowC = useCoolingPID ?
    COOL_PID_INTEGRAL_ACTIVE_WINDOW_C :
    HEAT_PID_INTEGRAL_ACTIVE_WINDOW_C;

  bool integralActive =
    temperatureReadingIsValid(latestTemperatureC) &&
    abs(targetTemperatureC - latestTemperatureC) <= integralWindowC;

  if (useCoolingPID) {
    integralActive = integralActive &&
      abs(pidFilteredTemperatureRateCPerS) <= COOL_PID_INTEGRAL_RATE_MAX_C_PER_S;
  }

  PC_SERIAL.print(F("PID:ACTIVE="));
  PC_SERIAL.print(piControlActive ? F("ON") : F("OFF"));
  PC_SERIAL.print(F(",PROFILE="));
  PC_SERIAL.print(useCoolingPID ? F("COOL") : F("HEAT"));
  PC_SERIAL.print(F(",BASE="));
  PC_SERIAL.print(piIntegralPowerPercent, 2);
  PC_SERIAL.print(F(",EQ_SEED="));
  PC_SERIAL.print(equilibriumSeed, 2);
  PC_SERIAL.print(F(",OUT="));
  PC_SERIAL.print(lastPIOutputPowerPercent, 2);
  PC_SERIAL.print(F(",D_RATE="));
  PC_SERIAL.print(pidFilteredTemperatureRateCPerS, 4);
  PC_SERIAL.print(F(",D_TERM="));
  PC_SERIAL.print(lastPIDDerivativePowerPercent, 2);
  PC_SERIAL.print(F(",KP="));
  PC_SERIAL.print(kp, 2);
  PC_SERIAL.print(F(",KI="));
  PC_SERIAL.print(ki, 3);
  PC_SERIAL.print(F(",I_WINDOW="));
  PC_SERIAL.print(integralWindowC, 2);
  PC_SERIAL.print(F(",I_ACTIVE="));
  PC_SERIAL.print(integralActive ? F("ON") : F("OFF"));
  if (useCoolingPID) {
    PC_SERIAL.print(F(",I_RATE_MAX="));
    PC_SERIAL.print(COOL_PID_INTEGRAL_RATE_MAX_C_PER_S, 3);
  }
  PC_SERIAL.print(F(",KD="));
  PC_SERIAL.print(kd, 2);
  if (useCoolingPID) {
    PC_SERIAL.print(F(",KD_NEAR="));
    PC_SERIAL.print(COOL_PID_KD_NEAR_TARGET_PERCENT_SECOND_PER_C, 2);
    PC_SERIAL.print(F(",KD_FAR="));
    PC_SERIAL.print(COOL_PID_KD_PERCENT_SECOND_PER_C, 2);
    PC_SERIAL.print(F(",KD_NEAR_ERR="));
    PC_SERIAL.print(COOL_PID_KD_NEAR_TARGET_ERROR_C, 2);
    PC_SERIAL.print(F(",KD_FULL_ERR="));
    PC_SERIAL.print(COOL_PID_KD_FULL_ERROR_C, 2);
  }
  PC_SERIAL.print(F(",D_ALPHA="));
  PC_SERIAL.println(PID_D_FILTER_ALPHA, 2);
}

void applyTemperatureControl() {
  // =======================================================================
  // Full-range signed dual-profile PID controller
  // =======================================================================
  // PID controls the entire heating/cooling trajectory. There is no RAMP,
  // capture window, first-crossing latch, or fallback controller.
  //
  //   output = equilibrium_baseline
  //          + Kp * (target - measured)
  //          + Ki * integral(error)
  //          - Kd * d(measured temperature)/dt
  //
  // Positive output heats; negative output cools. Output is limited to +/-100%.

  if (!temperatureControlEnabled) {
    stopTEC();
    piControlActive = false;
    lastPIOutputPowerPercent = 0.0;
    return;
  }

  turnTemperatureFanOn();

  if (!temperatureReadingIsValid(latestTemperatureC)) {
    stopTEC();
    piControlActive = false;
    lastPIOutputPowerPercent = 0.0;
    return;
  }

  // Update derivative-on-measurement before calculating PID output. On the
  // first completed reading after TEMP:xx, the derivative estimator initializes
  // at zero, avoiding an artificial derivative kick.
  updatePIDTemperatureRate(latestTemperatureC);

  float temperatureErrorC =
    targetTemperatureC - latestTemperatureC;

  piControlActive = true;

  float pidPowerPercent =
    updatePIDPower(temperatureErrorC);

  if (pidPowerPercent > 0.0) {
    setTECHeatingPower(percentToPWM(pidPowerPercent));
  }
  else if (pidPowerPercent < 0.0) {
    setTECCoolingPower(percentToPWM(-pidPowerPercent));
  }
  else {
    stopTEC();
  }
}


void prepareTECBridgeForDirectionChange() {
  // Disable bridge output before changing current direction.
  digitalWrite(TEC_ENABLE_PIN, LOW);
  analogWrite(TEC_IN1_PIN, 0);
  analogWrite(TEC_IN2_PIN, 0);
  digitalWrite(TEC_IN1_PIN, LOW);
  digitalWrite(TEC_IN2_PIN, LOW);
  delay(5);  // Conservative TEC/H-bridge direction-change dead time.
}


void setTECHeatingPower(int pwmValue) {
  pwmValue = constrainInt(pwmValue, 0, 255);

  if (pwmValue == 0) {
    stopTEC();
    return;
  }

  prepareTECBridgeForDirectionChange();

  // Heating: EN HIGH, IN1 LOW, IN2 standard Arduino PWM.
  digitalWrite(TEC_IN1_PIN, LOW);
  analogWrite(TEC_IN2_PIN, pwmValue);
  digitalWrite(TEC_ENABLE_PIN, HIGH);
  tecMode = TEC_MODE_HEATING;
  lastActiveTECMode = TEC_MODE_HEATING;
  currentTECPowerPercent = pwmValueToPercent(pwmValue);
}


void setTECCoolingPower(int pwmValue) {
  pwmValue = constrainInt(pwmValue, 0, 255);

  if (pwmValue == 0) {
    stopTEC();
    return;
  }

  prepareTECBridgeForDirectionChange();

  // Cooling: EN HIGH, IN1 standard Arduino PWM, IN2 LOW.
  analogWrite(TEC_IN1_PIN, pwmValue);
  analogWrite(TEC_IN2_PIN, 0);
  digitalWrite(TEC_IN2_PIN, LOW);
  digitalWrite(TEC_ENABLE_PIN, HIGH);
  tecMode = TEC_MODE_COOLING;
  lastActiveTECMode = TEC_MODE_COOLING;
  currentTECPowerPercent = -pwmValueToPercent(pwmValue);
}


void stopTEC() {
  digitalWrite(TEC_ENABLE_PIN, LOW);
  analogWrite(TEC_IN1_PIN, 0);
  analogWrite(TEC_IN2_PIN, 0);
  digitalWrite(TEC_IN1_PIN, LOW);
  digitalWrite(TEC_IN2_PIN, LOW);
  tecMode = TEC_MODE_OFF;
  currentTECPowerPercent = 0;
  // Preserve lastActiveTECMode for diagnostics only; no 3 C reversal hysteresis is used.
}


void turnTemperatureFanOn() {
  // Hardware-verified fan control: D9 HIGH turns the fan ON.
  digitalWrite(TEMP_FAN_CONTROL_PIN, HIGH);
}


void turnTemperatureFanOff() {
  // Hardware-verified fan control: D9 LOW turns the fan OFF.
  digitalWrite(TEMP_FAN_CONTROL_PIN, LOW);
}

void serviceFanCooldown() {
  if (!fanCooldownActive || temperatureControlEnabled || manualHeatingOverrideActive || manualCoolingOverrideActive) {
    return;
  }

  if (millis() - fanCooldownStartMS >= FAN_COOLDOWN_MS) {
    fanCooldownActive = false;
    turnTemperatureFanOff();
    if (!temperatureControlEnabled && !manualHeatingOverrideActive && !manualCoolingOverrideActive && systemState != SYSTEM_ERROR) {
      thermalState = THERMAL_OFF;
    }
  }
}


void measureTemperatureOnce() {
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);
  if (!temperatureSensorPresent) {
    setLastError("TEMP_SENSOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:TEMP_SENSOR_NOT_CONNECTED"));
    return;
  }

  if (temperatureConversionPending) {
    setLastError("MEAS_BUSY");
    PC_SERIAL.println(F("ERR:MEAS_BUSY"));
    return;
  }

  manualTemperatureMeasurementPending = true;
  requestTemperatureConversion();
}


void enableContinuousTemperatureDebug() {
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);
  if (!temperatureSensorPresent) {
    setLastError("TEMP_SENSOR_NOT_CONNECTED");
    PC_SERIAL.println(F("ERR:TEMP_SENSOR_NOT_CONNECTED"));
    return;
  }

  continuousTemperatureDebugEnabled = true;

  // Start the first debug measurement immediately when the sensor bus is free.
  if (!temperatureConversionPending) {
    requestTemperatureConversion();
  }

  PC_SERIAL.println(F("MEAS:ON"));
}


void disableContinuousTemperatureDebug() {
  continuousTemperatureDebugEnabled = false;

  // Restore the normal 2-second schedule from the most recent control update,
  // rather than waiting 2 seconds from the final debug request.
  if (temperatureControlEnabled) {
    unsigned long now = millis();
    unsigned long elapsedSinceControlMS = now - lastTemperatureControlUpdateMS;

    if (elapsedSinceControlMS >= TEMP_SAMPLE_INTERVAL_MS) {
      lastTemperatureRequestMS = now - TEMP_SAMPLE_INTERVAL_MS;
    }
    else {
      lastTemperatureRequestMS = now - elapsedSinceControlMS;
    }
  }

  PC_SERIAL.println(F("MEAS:OFF"));
}


void disableTemperatureControl(bool printConfirmation) {
  temperatureControlEnabled = false;
  manualHeatingOverrideActive = false;
  manualHeatingPowerPercent = 0.0;
  manualCoolingOverrideActive = false;
  manualCoolingPowerPercent = 0.0;
  temperatureConversionPending = false;
  manualTemperatureMeasurementPending = false;
  stopTEC();
  lastActiveTECMode = TEC_MODE_OFF;
  piControlActive = false;
  lastPIOutputPowerPercent = 0.0;
  lastPIUpdateMS = 0;

  // Keep piIntegralPowerPercent in RAM so TEMP:OFF followed by the same target
  // can reuse the learned equilibrium-power estimate during this power session.
  turnTemperatureFanOn();
  fanCooldownActive = true;
  fanCooldownStartMS = millis();
  thermalState = THERMAL_FAN_COOLDOWN;

  if (printConfirmation) {
    PC_SERIAL.println(F("TEMP:OFF"));
  }
}


// ============================================================================
// Placeholder shaker and firmware-controlled incubation commands
// ============================================================================

void processShakeCommand(const char* cmd) {
  // Placeholder for future shaker hardware.
  // The command is accepted and range-checked so the GUI can already use SHAKE
  // fields, but the firmware returns a warning because no shaker driver is
  // implemented in this version.

  const char* value = cmd + 6;
  if (!isIntegerText(value)) { setLastError("INVALID_NUMBER"); PC_SERIAL.println(F("ERR:INVALID_NUMBER")); return; }
  int rpm = atoi(value);
  if (rpm < MIN_SHAKE_RPM || rpm > MAX_SHAKE_RPM) { setLastError("SHAKE_RANGE"); PC_SERIAL.println(F("ERR:SHAKE_RANGE")); return; }
  storedShakeRPM = rpm;
  setLastWarning("SHAKER_NOT_CONNECTED");
  PC_SERIAL.println(F("WARN:SHAKER_NOT_CONNECTED"));
}


void printShakeStatus() {
  PC_SERIAL.print(F("SHAKE:"));
  PC_SERIAL.print(storedShakeRPM);
  PC_SERIAL.println(F(",HW=MISSING"));
}


void processTimeCommand(const char* cmd) {
  // Start or restart a non-blocking firmware incubation timer. The immediate
  // TIME echo confirms acceptance only. The GUI must wait for INCUBATION_DONE
  // before advancing to the next protocol operation.

  const char* value = cmd + 5;
  if (!isIntegerText(value)) { setLastError("INVALID_NUMBER"); PC_SERIAL.println(F("ERR:INVALID_NUMBER")); return; }
  unsigned long requestedTimeSec = strtoul(value, NULL, 10);
  if (requestedTimeSec > MAX_TIME_SEC) { setLastError("TIME_RANGE"); PC_SERIAL.println(F("ERR:TIME_RANGE")); return; }
  storedIncubationTimeSec = requestedTimeSec;
  incubationTimerStartMS = millis();
  incubationTimerDurationMS = requestedTimeSec * 1000UL;
  incubationTimerActive = true;
  PC_SERIAL.print(F("TIME:"));
  PC_SERIAL.println(storedIncubationTimeSec);

  // Preserve the same command contract for TIME:0 without waiting for another
  // pass through loop().
  serviceIncubationTimer();
}


void printTimeStatus() {
  PC_SERIAL.print(F("TIME:"));
  PC_SERIAL.println(storedIncubationTimeSec);
}


void serviceIncubationTimer() {
  if (!incubationTimerActive) return;

  // STOP and ERROR must never leave a delayed completion event behind.
  if (systemState != SYSTEM_NORMAL) {
    cancelIncubationTimer();
    return;
  }

  // Unsigned subtraction remains correct when millis() wraps around.
  unsigned long elapsedMS = millis() - incubationTimerStartMS;
  if (elapsedMS < incubationTimerDurationMS) return;

  incubationTimerActive = false;
  incubationTimerDurationMS = 0;
  PC_SERIAL.println(F("INCUBATION_DONE"));
}


void cancelIncubationTimer() {
  incubationTimerActive = false;
  incubationTimerDurationMS = 0;
}


// ============================================================================
// Debug functions
// ============================================================================

void processLinearActuatorDebugCommand(const char* cmd) {
  // LA:microseconds is an advanced direct actuator command.
  // It bypasses volume calibration and should be used only for calibration or
  // debugging. This release does not require CAL:UNLOCK for LA: commands.
  // Normal protocols should use VOL:xxx.

  const char* value = cmd + 3;
  if (!isIntegerText(value)) { PC_SERIAL.println(F("ERR:LA")); return; }
  int signalUS = atoi(value);
  if (signalUS < MIN_ACTUATOR_SIGNAL_US || signalUS > MAX_ACTUATOR_SIGNAL_US) { setLastError("LA_RANGE"); PC_SERIAL.println(F("ERR:LA_RANGE")); return; }
  moveToActuatorSignalUS(signalUS);
  PC_SERIAL.print(F("LA:")); PC_SERIAL.println(signalUS);
}


void processST3215DebugCommand(const char* cmd) {
  // ST3215:id-position is an advanced direct servo-position command.
  // It bypasses logical channel conversion and should be used only for valve
  // calibration/debugging. This release does not require CAL:UNLOCK for
  // ST3215: commands.

  const char* colonPtr = strchr(cmd, ':');
  const char* dashPtr  = strchr(cmd, '-');
  if (colonPtr == NULL || dashPtr == NULL || dashPtr <= colonPtr) { PC_SERIAL.println(F("ERR:ST3215")); return; }

  char servoIDText[8];
  char positionText[12];
  size_t idLen = dashPtr - colonPtr - 1;
  size_t posLen = strlen(dashPtr + 1);
  if (idLen == 0 || idLen >= sizeof(servoIDText) || posLen == 0 || posLen >= sizeof(positionText)) { PC_SERIAL.println(F("ERR:ST3215")); return; }
  memcpy(servoIDText, colonPtr + 1, idLen);
  servoIDText[idLen] = '\0';
  safeCopy(positionText, sizeof(positionText), dashPtr + 1);

  if (!isIntegerText(servoIDText) || !isIntegerText(positionText)) { PC_SERIAL.println(F("ERR:ST3215")); return; }
  int servoID = atoi(servoIDText);
  int targetPosition = atoi(positionText);
  if (servoID != SERVO_ID_CH1 && servoID != SERVO_ID_CH2) {
    setLastError("ST3215_ID");
    PC_SERIAL.println(F("ERR:ST3215_ID"));
    return;
  }
  if (targetPosition < ST3215_POSITION_MIN || targetPosition > ST3215_POSITION_MAX) { setLastError("ST3215_RANGE"); PC_SERIAL.println(F("ERR:ST3215_RANGE")); return; }

  st3215Servo.EnableTorque(servoID, 1);
  st3215Servo.WritePosEx(servoID, targetPosition, ST3215_MOVE_SPEED, ST3215_MOVE_ACC);
  PC_SERIAL.print(F("ST3215:")); PC_SERIAL.print(servoID); PC_SERIAL.print(F("-")); PC_SERIAL.println(targetPosition);
}



// ============================================================================
// Error/warning, self-test and calibration helpers
// ============================================================================

void printLastError() {
  PC_SERIAL.print(F("ERR:"));
  PC_SERIAL.println(lastError);
}


void printLastWarning() {
  PC_SERIAL.print(F("WARN:"));
  PC_SERIAL.println(lastWarning);
}


void printSelfTest() {
  bool actuatorOK = actuatorFeedbackPlausible();
  bool valve1OK = detectST3215Servo(SERVO_ID_CH1);
  bool valve2OK = detectST3215Servo(SERVO_ID_CH2);
  temperatureSensorPresent = (temperatureSensors.getDeviceCount() > 0);

  PC_SERIAL.print(F("SELFTEST:ACTUATOR="));
  PC_SERIAL.print(actuatorOK ? "OK" : "MISSING");
  PC_SERIAL.print(F(",VALVE1="));
  PC_SERIAL.print(valve1OK ? "OK" : "MISSING");
  PC_SERIAL.print(F(",VALVE2="));
  PC_SERIAL.print(valve2OK ? "OK" : "MISSING");
  PC_SERIAL.print(F(",TEMP_SENSOR="));
  PC_SERIAL.print(temperatureSensorPresent ? "OK" : "MISSING");
  PC_SERIAL.print(F(",CAL_UNLOCK="));
  PC_SERIAL.println(calibrationUnlocked ? "YES" : "NO");
}


void serviceCalibrationLock() {
  if (calibrationUnlocked && millis() - calibrationUnlockStartMS > CAL_UNLOCK_TIMEOUT_MS) {
    calibrationUnlocked = false;
    setLastWarning("CAL_LOCK_TIMEOUT");
  }
}


void unlockCalibration() {
  calibrationUnlocked = true;
  calibrationUnlockStartMS = millis();
  PC_SERIAL.println(F("CAL:UNLOCK:OK"));
}


void lockCalibration() {
  calibrationUnlocked = false;
  PC_SERIAL.println(F("CAL:LOCK:OK"));
}


bool advancedCommandsUnlocked() {
  if (!calibrationUnlocked) {
    setLastError("CAL_LOCKED");
    PC_SERIAL.println(F("ERR:CAL_LOCKED"));
    return false;
  }
  calibrationUnlockStartMS = millis();
  return true;
}


void loadCalibrationFromEEPROM() {
  CalibrationData data;
  EEPROM.get(CAL_EEPROM_ADDR, data);
  bool crcOK = (data.crc == computeCalibrationCRC(data));

  if (data.magic == CAL_EEPROM_MAGIC &&
      data.version == CAL_EEPROM_VERSION &&
      crcOK &&
      data.maxVolumeUL >= 100.0 && data.maxVolumeUL <= 10000.0 &&
      data.rawAtMinVolumeUL >= RAW_FEEDBACK_MIN_PLAUSIBLE && data.rawAtMinVolumeUL <= RAW_FEEDBACK_MAX_PLAUSIBLE &&
      data.rawAtMaxVolumeUL >= RAW_FEEDBACK_MIN_PLAUSIBLE && data.rawAtMaxVolumeUL <= RAW_FEEDBACK_MAX_PLAUSIBLE &&
      abs(data.rawAtMaxVolumeUL - data.rawAtMinVolumeUL) > 1.0) {
    activeMaxVolumeUL = data.maxVolumeUL;
    activeRawAtMinVolumeUL = data.rawAtMinVolumeUL;
    activeRawAtMaxVolumeUL = data.rawAtMaxVolumeUL;
  }
  else {
    restoreDefaultCalibration();
    if (data.magic == CAL_EEPROM_MAGIC && !crcOK) setLastWarning("CAL_CRC_FAIL");
  }

  PrimingCalibrationData primingData;
  EEPROM.get(PRIM_EEPROM_ADDR, primingData);
  bool primingCrcOK = (primingData.crc == computePrimingCalibrationCRC(primingData));
  if (primingData.magic == PRIM_EEPROM_MAGIC &&
      primingData.version == PRIM_EEPROM_VERSION &&
      primingCrcOK &&
      primingData.primingVolumeUL >= 0.0 && primingData.primingVolumeUL <= 10000.0) {
    activePrimingVolumeUL = primingData.primingVolumeUL;
  }
  else {
    activePrimingVolumeUL = DEFAULT_PRIMING_VOLUME_UL;
  }
}


void saveCalibrationToEEPROM() {
  CalibrationData data = {};
  data.magic = CAL_EEPROM_MAGIC;
  data.version = CAL_EEPROM_VERSION;
  data.maxVolumeUL = activeMaxVolumeUL;
  data.rawAtMinVolumeUL = activeRawAtMinVolumeUL;
  data.rawAtMaxVolumeUL = activeRawAtMaxVolumeUL;
  data.crc = computeCalibrationCRC(data);
  eepromUpdateBlock(CAL_EEPROM_ADDR, (const uint8_t*)&data, sizeof(CalibrationData));

  PrimingCalibrationData primingData = {};
  primingData.magic = PRIM_EEPROM_MAGIC;
  primingData.version = PRIM_EEPROM_VERSION;
  primingData.primingVolumeUL = activePrimingVolumeUL;
  primingData.crc = computePrimingCalibrationCRC(primingData);
  eepromUpdateBlock(PRIM_EEPROM_ADDR, (const uint8_t*)&primingData, sizeof(PrimingCalibrationData));
}


void restoreDefaultCalibration() {
  activeMaxVolumeUL = DEFAULT_MAX_VOLUME_UL;
  activeRawAtMinVolumeUL = DEFAULT_RAW_AT_MIN_VOLUME_UL;
  activeRawAtMaxVolumeUL = DEFAULT_RAW_AT_MAX_VOLUME_UL;
  activePrimingVolumeUL = DEFAULT_PRIMING_VOLUME_UL;
}


void printCalibration() {
  PC_SERIAL.print(F("CAL:CAP="));
  PC_SERIAL.print(activeMaxVolumeUL, 1);
  PC_SERIAL.print(F(",RAW_MIN="));
  PC_SERIAL.print(activeRawAtMinVolumeUL, 1);
  PC_SERIAL.print(F(",RAW_MAX="));
  PC_SERIAL.print(activeRawAtMaxVolumeUL, 1);
  PC_SERIAL.print(F(",PRIM="));
  PC_SERIAL.print(activePrimingVolumeUL, 1);
  PC_SERIAL.print(F(",UNLOCK="));
  PC_SERIAL.println(calibrationUnlocked ? "YES" : "NO");
}


void processCalibrationCommand(const char* cmd) {
  // Calibration command handler.
  // CAL? is always allowed for reading settings.
  // Changing or saving calibration requires CAL:UNLOCK to reduce accidental
  // hardware movement or accidental EEPROM changes.

  if (strcmp(cmd, "CAL?") == 0) { printCalibration(); return; }
  if (!advancedCommandsUnlocked()) return;

  if (strcmp(cmd, "CAL:SAVE") == 0) {
    if (!calibrationValuesAreSafe()) { setLastError("CAL_UNSAFE"); PC_SERIAL.println(F("ERR:CAL_UNSAFE")); return; }
    saveCalibrationToEEPROM(); PC_SERIAL.println(F("CAL:SAVE:OK")); return;
  }
  if (strcmp(cmd, "CAL:DEFAULTS") == 0) { restoreDefaultCalibration(); PC_SERIAL.println(F("CAL:DEFAULTS:OK")); return; }

  const char* eqPtr = strchr(cmd, '=');
  if (eqPtr == NULL) { setLastError("CAL_FORMAT"); PC_SERIAL.println(F("ERR:CAL_FORMAT")); return; }

  char key[16];
  char value[20];
  size_t keyLen = eqPtr - (cmd + 4);
  if (keyLen == 0 || keyLen >= sizeof(key)) { setLastError("CAL_FORMAT"); PC_SERIAL.println(F("ERR:CAL_FORMAT")); return; }
  memcpy(key, cmd + 4, keyLen); key[keyLen] = '\0';
  safeCopy(value, sizeof(value), eqPtr + 1);

  if (!isFloatText(value)) { setLastError("INVALID_NUMBER"); PC_SERIAL.println(F("ERR:INVALID_NUMBER")); return; }
  float numericValue = atof(value);

  if (strcmp(key, "CAP") == 0) {
    if (numericValue < 100.0 || numericValue > 10000.0) { setLastError("CAL_CAP_RANGE"); PC_SERIAL.println(F("ERR:CAL_CAP_RANGE")); return; }
    activeMaxVolumeUL = numericValue;
    PC_SERIAL.print(F("CAL:CAP=")); PC_SERIAL.println(activeMaxVolumeUL, 1); return;
  }
  if (strcmp(key, "PRIM") == 0) {
    if (numericValue < 0.0 || numericValue > 10000.0) { setLastError("CAL_PRIM_RANGE"); PC_SERIAL.println(F("ERR:CAL_PRIM_RANGE")); return; }
    activePrimingVolumeUL = numericValue;
    PC_SERIAL.print(F("CAL:PRIM=")); PC_SERIAL.println(activePrimingVolumeUL, 1); return;
  }
  if (strcmp(key, "RAW_MIN") == 0) {
    if (numericValue < RAW_FEEDBACK_MIN_PLAUSIBLE || numericValue > RAW_FEEDBACK_MAX_PLAUSIBLE) { setLastError("CAL_RAW_RANGE"); PC_SERIAL.println(F("ERR:CAL_RAW_RANGE")); return; }
    activeRawAtMinVolumeUL = numericValue;
    PC_SERIAL.print(F("CAL:RAW_MIN=")); PC_SERIAL.println(activeRawAtMinVolumeUL, 1); return;
  }
  if (strcmp(key, "RAW_MAX") == 0) {
    if (numericValue < RAW_FEEDBACK_MIN_PLAUSIBLE || numericValue > RAW_FEEDBACK_MAX_PLAUSIBLE) { setLastError("CAL_RAW_RANGE"); PC_SERIAL.println(F("ERR:CAL_RAW_RANGE")); return; }
    activeRawAtMaxVolumeUL = numericValue;
    PC_SERIAL.print(F("CAL:RAW_MAX=")); PC_SERIAL.println(activeRawAtMaxVolumeUL, 1); return;
  }

  setLastError("CAL_KEY");
  PC_SERIAL.println(F("ERR:CAL_KEY"));
}


bool calibrationValuesAreSafe() {
  // Require a meaningful separation between raw feedback at 0 uL and max uL.
  // If the two values are too close, volume conversion becomes unstable.
  if (activeMaxVolumeUL < 100.0 || activeMaxVolumeUL > 10000.0) return false;
  if (activePrimingVolumeUL < 0.0 || activePrimingVolumeUL > 10000.0) return false;
  if (activeRawAtMinVolumeUL < RAW_FEEDBACK_MIN_PLAUSIBLE || activeRawAtMinVolumeUL > RAW_FEEDBACK_MAX_PLAUSIBLE) return false;
  if (activeRawAtMaxVolumeUL < RAW_FEEDBACK_MIN_PLAUSIBLE || activeRawAtMaxVolumeUL > RAW_FEEDBACK_MAX_PLAUSIBLE) return false;
  if (abs(activeRawAtMaxVolumeUL - activeRawAtMinVolumeUL) < 20.0) return false;
  return true;
}


// ============================================================================
// Nano Every diagnostics, watchdog and EEPROM helpers
// ============================================================================

void captureResetFlags() {
#if defined(RSTCTRL)
  lastResetFlags = RSTCTRL.RSTFR;
  RSTCTRL.RSTFR = lastResetFlags;
#else
  lastResetFlags = 0;
#endif
}


void configureWatchdog() {
  // Watchdog timer.
  // If firmware locks up and does not call serviceWatchdog(), the board resets.
  // After reset, setup() places outputs into a safe state before normal startup.

#if defined(WDTO_8S)
  wdt_enable(WDTO_8S);
#endif
}


void serviceWatchdog() {
  wdt_reset();
}


int freeMemory() {
#if defined(__AVR__)
  extern char __heap_start;
  extern char* __brkval;
  char stackTop;
  if (__brkval == 0) return &stackTop - &__heap_start;
  return &stackTop - __brkval;
#else
  return -1;
#endif
}


uint16_t computeCalibrationCRC(const CalibrationData& data) {
  // CRC protects EEPROM calibration data against corruption or partial writes.
  // If CRC fails at startup, firmware ignores EEPROM values and restores the
  // compiled default calibration.

  const uint8_t* bytes = (const uint8_t*)&data;
  size_t length = sizeof(CalibrationData) - sizeof(data.crc);
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < length; i++) {
    crc ^= bytes[i];
    for (uint8_t bit = 0; bit < 8; bit++) {
      if (crc & 1) crc = (crc >> 1) ^ 0xA001;
      else crc >>= 1;
    }
  }
  return crc;
}


uint16_t computePrimingCalibrationCRC(const PrimingCalibrationData& data) {
  const uint8_t* bytes = (const uint8_t*)&data;
  size_t length = sizeof(PrimingCalibrationData) - sizeof(data.crc);
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < length; i++) {
    crc ^= bytes[i];
    for (uint8_t bit = 0; bit < 8; bit++) {
      if (crc & 1) crc = (crc >> 1) ^ 0xA001;
      else crc >>= 1;
    }
  }
  return crc;
}


void eepromUpdateBlock(int addr, const uint8_t* data, size_t length) {
  for (size_t i = 0; i < length; i++) {
    if (EEPROM.read(addr + i) != data[i]) EEPROM.write(addr + i, data[i]);
  }
}


// ============================================================================
// Utility functions
// ============================================================================

bool isIntegerText(const char* value) {
  if (value == NULL) return false;
  while (*value == ' ' || *value == '\t') value++;
  if (*value == '\0') return false;

  bool digitSeen = false;
  for (const char* p = value; *p != '\0'; p++) {
    if (*p == ' ' || *p == '\t') {
      // Whitespace is allowed only after the complete number.
      while (*p == ' ' || *p == '\t') p++;
      return digitSeen && *p == '\0';
    }
    if (*p < '0' || *p > '9') return false;
    digitSeen = true;
  }
  return digitSeen;
}


bool isFloatText(const char* value) {
  if (value == NULL) return false;
  while (*value == ' ' || *value == '\t') value++;
  if (*value == '\0') return false;

  const char* p = value;
  if (*p == '+' || *p == '-') p++;

  bool decimalSeen = false;
  bool digitSeen = false;
  for (; *p != '\0'; p++) {
    char c = *p;
    if (c == ' ' || c == '\t') {
      // Whitespace is allowed only after the complete number.
      while (*p == ' ' || *p == '\t') p++;
      return digitSeen && *p == '\0';
    }
    if (c == '.') {
      if (decimalSeen) return false;
      decimalSeen = true;
      continue;
    }
    if (c < '0' || c > '9') return false;
    digitSeen = true;
  }
  return digitSeen;
}



void safeCopy(char* dest, size_t destSize, const char* src) {
  if (dest == NULL || destSize == 0) return;
  if (src == NULL) src = "";
  strncpy(dest, src, destSize - 1);
  dest[destSize - 1] = '\0';
}


bool startsWithC(const char* text, const char* prefix) {
  if (text == NULL || prefix == NULL) return false;
  return strncmp(text, prefix, strlen(prefix)) == 0;
}


bool equalsIgnoreCaseC(const char* a, const char* b) {
  if (a == NULL || b == NULL) return false;
  while (*a && *b) {
    char ca = *a;
    char cb = *b;
    if (ca >= 'A' && ca <= 'Z') ca = ca - 'A' + 'a';
    if (cb >= 'A' && cb <= 'Z') cb = cb - 'A' + 'a';
    if (ca != cb) return false;
    a++;
    b++;
  }
  return *a == '\0' && *b == '\0';
}


float clampFloat(float value, float minValue, float maxValue) {
  if (value < minValue) return minValue;
  if (value > maxValue) return maxValue;
  return value;
}


int constrainInt(int value, int minValue, int maxValue) {
  if (value < minValue) return minValue;
  if (value > maxValue) return maxValue;
  return value;
}
