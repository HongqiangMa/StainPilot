# -*- coding: utf-8 -*-
"""
StainPilot Manager v5.0

PyInstaller example:
    pyinstaller --onefile --windowed --icon=stainer_icon.ico StainPilot_v5.py

Design goals in this version:
    - Polished PyQt6 layout with persistent status/run controls and simplified page navigation.
    - Offline protocol design, save, load, and dry-run preview.
    - Persistent emergency stop button and progress bars.
    - Firmware-facing high-level commands only.
    - Accepts all StainPilot firmware versions on Arduino Nano Every, while retaining legacy device identification.

Developed for Hongqiang Ma @ UIUC.
"""

import datetime
import json
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import serial
import serial.tools.list_ports
from PyQt6.QtCore import QPoint, QObject, QThread, QTimer, QDateTime, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QPainter, QPolygon, QTextOption, QValidator
from PyQt6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QListView,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyleOptionComboBox,
    QStyleOptionSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


APP_NAME = "StainPilot"
APP_VERSION = "5.0"
CONFIG_FILENAME = "stainpilot_config.json"
LEGACY_CONFIG_FILENAME = "autostainer_config.json"


def _application_data_dir() -> Path:
    override = os.environ.get("STAINPILOT_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DATA_DIR = _application_data_dir()
CONFIG_PATH = APP_DATA_DIR / CONFIG_FILENAME
LEGACY_CONFIG_PATH = APP_DATA_DIR / LEGACY_CONFIG_FILENAME
LOG_DIR = APP_DATA_DIR / "stainpilot_logs"

# These constants should match the firmware configuration.
AIR_GAP_UL = 100
SECOND_AIR_GAP_UL = 200
MAX_REAGENT_DELIVERY_RUNS = 3
PRIMING_AIR_EXTRA_UL = 300
RETURN_LIQUID_EXTRA_UL = 400
SYSTEM_CLEAN_WASH_UL = 500
SYSTEM_CLEAN_AIR_UL = 200
HOME_VALVE2_CHANNEL = "2-1"
HOME_VALVE1_CHANNEL = "1-1"
SAMPLE_WITHDRAW_RESERVE_UL = 200
CONFIRMATION_TIMEOUT_SEC = 60.0
INCUBATION_COMPLETION_REPLY = "INCUBATION_DONE"
SERIAL_BAUDRATE = 115200
CONNECTION_QUERY_DELAY_MS = 1500
CONNECTION_QUERY_SPACING_MS = 150
CONNECTION_QUERY_RETRY_DELAY_MS = 2500
TEMPERATURE_POLL_CONTROL_ON_MS = 6000
TEMPERATURE_POLL_CONTROL_OFF_MS = 60000
DEVICE_ID_QUERY = "Device?\n"
ACCEPTED_DEVICE_REPLIES = {"StainPilot", "AutoStainer"}


def is_accepted_device_reply(reply: str) -> bool:
    """Return True for legacy identity or any version-qualified StainPilot identity."""
    normalized = str(reply).strip()
    if normalized in ACCEPTED_DEVICE_REPLIES:
        return True
    return normalized.startswith(("StainPilot_", "StainPilot-", "StainPilot "))

# Empirical command-to-confirmation estimates from the two 2026-08-30 tests.
# Includes firmware settling/polling, not just physical motor travel.
ESTIMATE_SYRINGE_CAPACITY_UL = 1000
ESTIMATE_SYRINGE_STROKE_MM = 60.0
ACTUATOR_PULL_UL_PER_SEC = 86.0
ACTUATOR_PUSH_UL_PER_SEC = 88.0
ACTUATOR_PULL_OVERHEAD_SEC = 2.9
ACTUATOR_PUSH_OVERHEAD_SEC = 2.0
VALVE_UNTESTED_STAGE_SECONDS = 4.0

# Set to True after firmware supports optional TEMP acknowledgements reliably.
REQUIRE_OPTIONAL_COMMAND_CONFIRMATION = True


def split_reagent_delivery_volumes(reagent_volume_ul: int, capacity_ul: int) -> List[int]:
    """Return the fewest near-equal aliquots that fit the syringe air gaps."""
    total = int(round(reagent_volume_ul))
    capacity = int(round(capacity_ul))
    if total <= 0:
        return []
    per_run_max = capacity - AIR_GAP_UL - SECOND_AIR_GAP_UL
    if per_run_max <= 0:
        raise ValueError(
            f"Hardware capacity ({capacity} µL) must exceed the combined "
            f"{AIR_GAP_UL + SECOND_AIR_GAP_UL} µL air-gap allowance."
        )
    run_count = int(math.ceil(total / per_run_max))
    maximum_total = per_run_max * MAX_REAGENT_DELIVERY_RUNS
    if run_count > MAX_REAGENT_DELIVERY_RUNS:
        raise ValueError(
            f"Requested reagent volume ({total} µL) exceeds the maximum "
            f"{maximum_total} µL for CAP:{capacity} "
            f"({MAX_REAGENT_DELIVERY_RUNS} runs × {per_run_max} µL)."
        )
    base, extra = divmod(total, run_count)
    return [base + (1 if index < extra else 0) for index in range(run_count)]


def estimate_protocol_fluid_usage_ml(
    sequence: List[Dict[str, Any]],
    capacity_ul: Optional[int],
    washing_buffer_channel_id: Optional[str],
) -> Tuple[float, float]:
    """Return planned Washing Buffer use and conservative waste output in mL."""
    capacity = int(capacity_ul) if capacity_ul and capacity_ul > 0 else ESTIMATE_SYRINGE_CAPACITY_UL
    chamber_withdraw_ul = max(0, capacity - SAMPLE_WITHDRAW_RESERVE_UL)
    washing_buffer_ul = 0
    withdrawal_cycles = 0
    previous_delivery_runs = 1
    for step in sequence:
        reagent_volume_ul = max(0, int(round(float(step.get("reagent_vol", 0)))))
        if reagent_volume_ul <= 0:
            continue
        withdrawal_cycles += previous_delivery_runs
        if washing_buffer_channel_id and str(step.get("reagent_ch_id", "")) == washing_buffer_channel_id:
            washing_buffer_ul += reagent_volume_ul
        try:
            previous_delivery_runs = len(split_reagent_delivery_volumes(reagent_volume_ul, capacity))
        except ValueError:
            previous_delivery_runs = MAX_REAGENT_DELIVERY_RUNS
    waste_ul = withdrawal_cycles * chamber_withdraw_ul
    return washing_buffer_ul / 1000.0, waste_ul / 1000.0

DEFAULT_CHANNEL_NAMES = {
    "1-1": "Sample Chamber", "1-2": "Channel Link", "1-3": "Reagent 1", "1-4": "Imaging Buffer",
    "1-5": "Blocking Buffer", "1-6": "Reagent 2", "1-7": "Antibody 1", "1-8": "Waste",
    "2-1": "Antibody 3", "2-2": "Reagent 4", "2-3": "Air", "2-4": "Reagent 6",
    "2-5": "Reagent 7", "2-6": "Washing Buffer", "2-7": "Reagent 9", "2-8": "Reagent 10",
}


class VisibleComboBox(QComboBox):
    """Combo box with a high-contrast dropdown triangle independent of OS theme."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        arrow_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxArrow,
            self,
        )
        center = arrow_rect.center()
        triangle = QPolygon([
            QPoint(center.x() - 5, center.y() - 2),
            QPoint(center.x() + 5, center.y() - 2),
            QPoint(center.x(), center.y() + 4),
        ])
        painter = QPainter(self)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#f0f0f0") if self.isEnabled() else QColor("#8a8a8a"))
        painter.drawPolygon(triangle)


class _VisibleSpinButtons:
    """Paint explicit +/- symbols over the stylesheet-defined spin buttons."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        painter = QPainter(self)
        painter.setPen(QColor(self.property("spinSymbolColor") or "#f0f0f0")
                       if self.isEnabled() else QColor("#8a8a8a"))
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(14)
        painter.setFont(font)
        for control, symbol in (
            (QStyle.SubControl.SC_SpinBoxUp, "+"),
            (QStyle.SubControl.SC_SpinBoxDown, "-"),
        ):
            button_rect = self.style().subControlRect(
                QStyle.ComplexControl.CC_SpinBox,
                option,
                control,
                self,
            )
            painter.drawText(button_rect, Qt.AlignmentFlag.AlignCenter, symbol)


class VisibleDoubleSpinBox(_VisibleSpinButtons, QDoubleSpinBox):
    pass


class ProtocolTemperatureSpinBox(VisibleDoubleSpinBox):
    """Allow RT to be typed as well as selected with the adjacent button."""

    def validate(self, text, position):
        value = text.replace(self.suffix(), "").strip().upper() if self.suffix() else text.strip().upper()
        if value in ("R", ROOM_TEMPERATURE):
            state = QValidator.State.Acceptable if value == ROOM_TEMPERATURE else QValidator.State.Intermediate
            return state, text, position
        return super().validate(text, position)

    def valueFromText(self, text):
        value = text.replace(self.suffix(), "").strip().upper() if self.suffix() else text.strip().upper()
        if value == ROOM_TEMPERATURE:
            return RT_SPINBOX_VALUE
        return super().valueFromText(text)


class VisibleSpinBox(_VisibleSpinButtons, QSpinBox):
    pass


USER_MANUAL_TEXT = f"""
## {APP_NAME} Manager v{APP_VERSION} - User Manual

* {APP_NAME} is developed by Hongqiang Ma @ UIUC, email: mhq@illinois.edu.

### 1. Overview
{APP_NAME} controls an automated immunofluorescence staining fluidics system using high-level serial commands.

### 2. Recommended workflow
1. Connect to the device from the top bar.
2. Edit persistent channel names in the Channel Settings page.
3. Build or load a protocol in the Protocol Builder page.
4. Use the Control & Calibration page for manual hardware tests, firmware queries, and calibration notes.
5. Use Dry Run to preview all commands.
6. Run the protocol and monitor progress on the Dashboard.

If CAP or PRIM feedback is unavailable during Dry Run, the GUI asks for simulation values. These values are used only for that preview and do not change firmware calibration.

### 3. Safety
The red Emergency Stop button is always visible and sends `STOP` to the firmware before stopping the GUI worker.
Firmware should implement `STOP` or `ABORT` as a hardware-level safe state.
The normal Stop button is graceful: it waits for the active firmware command to reach its target and return confirmation, then sends `STOP` before any later protocol command. Emergency Stop sends `STOP` immediately. Temperature monitoring resumes after either worker stops.
After a numeric-temperature incubation, the GUI exclusively returns temperature toward 22 °C,
then sends TEMP:OFF at a measured 18–26 °C or after at most two minutes.
Temperature is checked once on entering this phase, then every six seconds, as during normal active temperature control.
This is software-only: a PC or serial failure can prevent the shutdown command from reaching the firmware.
No later motion or user checkpoint runs before shutdown is confirmed. RT rows skip this phase.
Time estimates conservatively reserve two minutes per controlled incubation; actual finish can be earlier.

### 4. Firmware commands used by this GUI
- `Device?`
- `FW?`, `HW?`, `STATUS?`
- `CAP?`, `PRIM?`, `LINK?`, `TEMP?`, `MEAS`
- `PING`, `MEM?`, `ERR?`, `WARN?`, `BOOT?`, `RESET_REASON?`
- `RAW?`, `CAL?`
- `CH:<board-channel>`
- `VOL:<microliters>`
- `TEMP:<celsius>`
- `TEMP:OFF`
- `TIME:<seconds>`
- `INCUBATION_DONE` (firmware reply after the programmed incubation finishes)
- `STOP`
- `CLEAR_ERR`, `RESET`

### 5. Navigation
The main pages are Dashboard, Channel Settings, Protocol Builder, Control & Calibration, Logs, and Help / About.

### 6. Special handling and timing estimate
- Each protocol row uses exactly one Sample Ch. Before a liquid-delivery row, chamber withdrawal repeats once for every delivery run used by the preceding liquid row. The first liquid row uses one withdrawal cycle.
- Reagent delivery uses up to three runs. Each run carries at most `CAP - {AIR_GAP_UL + SECOND_AIR_GAP_UL}` µL of reagent; larger requested volumes are divided as evenly as possible before incubation starts. Zero-volume rows do not change the remembered delivery-run count.
- `Pause for User Confirmation` pauses after incubation. Only the Resume button can advance the sequence.
- `Set Start Time` schedules the complete workflow for the current open session only. It is never saved in protocol files or local settings. Loading a protocol, pressing Stop or Emergency Stop, or closing the application permanently cancels it. Click Run beforehand; no protocol command is sent until the chosen time.
- When available, saved protocol CAP and PRIM metadata are compared with live firmware feedback. A mismatch produces a warning without changing either calibration value.
- A normal final row leaves its delivered liquid in the sample chamber, so a final Washing Buffer row keeps the final wash.
- `System Prime` primes every reagent channel using firmware PRIM feedback, excluding Channel Link, the selected Sample Ch, Waste, and Air.
- `System Clean` repeats a fresh `min(CAP - 200 µL, 500 µL)` Washing Buffer load followed by 200 µL Air for each outlet except Washing Buffer, Channel Link, and Air. Put collection containers at every tube end first.
- `Chamber Drain` withdraws the sample chamber to the firmware-reported CAP and discharges it to Waste.
- `Return Home` sends `VOL:0`, then returns valve 2 to `CH:2-1` and valve 1 to `CH:1-1`, waiting for firmware confirmation after every command.
- Estimated finish is refreshed after completed operations and Resume; user pauses have no predictable duration. It includes up to 120 seconds of cooldown per controlled incubation.
- The scheduled-start dialog uses typed Month/Day/Hour/Minute fields with +/− buttons, a displayed year and 24-hour local time. Invalid dates and past times are rejected.
- T16 timing uses the August 30 tests: pull = 2.9 + travel/86 seconds; push = 2 + travel/88 seconds (travel in µL, rounded to seconds). No-travel commands still reserve 2 seconds. Values outside the tested range are extrapolations.
- ST3215 timing tracks both valve positions, uses measured transitions, and reserves 4 seconds per untested motor stage. Valve-2 commands include a separate valve-1 link stage, even if already linked. Estimates never replace firmware completion feedback.

### 7. Backward compatibility
The GUI accepts the legacy `AutoStainer` identity and every StainPilot version-qualified device identity, including replies such as `StainPilot_v4`, `StainPilot_v4.0`, and `StainPilot v5`.
"""


class SerialWorker(QObject):
    """Idle serial reader for messages sent by firmware outside sequence execution."""

    data_received = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, serial_instance: serial.Serial):
        super().__init__()
        self.serial = serial_instance
        self._running = True

    @pyqtSlot()
    def run(self):
        while self.serial and self.serial.is_open and self._running:
            try:
                line_bytes = self.serial.readline()
                if line_bytes:
                    line = line_bytes.decode("utf-8", errors="replace").strip()
                    if line:
                        self.data_received.emit(line)
                else:
                    time.sleep(0.05)
            except serial.SerialException as exc:
                if self._running:
                    self.error_occurred.emit(f"Serial read error: {exc}")
                self._running = False
            except Exception as exc:
                if self._running:
                    self.error_occurred.emit(f"Unexpected serial reader error: {exc}")
                self._running = False
        self.finished.emit()

    def stop(self):
        self._running = False


ROOM_TEMPERATURE = "RT"
RT_SPINBOX_VALUE = -1.0
RT_COOLDOWN_MAX_SECONDS = 120.0
RT_COOLDOWN_ACK_SECONDS = 5.0


def protocol_temperature(value: Any) -> Optional[float]:
    """RT omits the setpoint command; legacy numeric temperatures stay numeric."""
    if isinstance(value, str) and value.strip().upper() == ROOM_TEMPERATURE:
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or not 0 <= numeric <= 100:
        raise ValueError("Temperature must be RT or a numeric value from 0 to 100 °C.")
    return round(numeric, 1)


def protocol_temperature_text(value: Any) -> str:
    numeric = protocol_temperature(value)
    return ROOM_TEMPERATURE if numeric is None else f"{numeric:.1f} °C"


class SequenceWorker(QObject):
    """Runs a StainPilot sequence in a worker thread."""

    step_started = pyqtSignal(int, int, dict)
    step_finished = pyqtSignal(int)
    sub_step_started = pyqtSignal(int, int, str)
    overall_progress = pyqtSignal(int, str)
    step_progress = pyqtSignal(int, str)
    countdown = pyqtSignal(int, str)
    temperature_status = pyqtSignal(str)
    log = pyqtSignal(str)
    sequence_finished = pyqtSignal()
    sequence_stopped = pyqtSignal()
    sequence_error = pyqtSignal(str)
    user_confirmation_requested = pyqtSignal(int, str)
    user_confirmation_resumed = pyqtSignal(int)
    eta_updated = pyqtSignal(int)
    motion_status = pyqtSignal(dict)

    def __init__(
        self,
        serial_port: Optional[serial.Serial],
        sequence_steps: List[Dict[str, Any]],
        dry_run: bool = False,
        hardware_capacity_ul: Optional[int] = None,
        hardware_priming_volume_ul: Optional[int] = None,
        temperature_control_on: Optional[bool] = None,
        initial_volume_ul: Optional[float] = None,
        initial_channels: Optional[Dict[int, int]] = None,
        link_channel_id: Optional[str] = None,
    ):
        super().__init__()
        self.serial_port = serial_port
        self.sequence = sequence_steps
        self.dry_run = dry_run
        self.hardware_capacity_ul = hardware_capacity_ul
        self.hardware_priming_volume_ul = hardware_priming_volume_ul
        self.temperature_control_on = bool(temperature_control_on)
        self._running = True
        self._graceful_stop_requested = False
        self._paused = False
        self._resume_event = threading.Event()
        self.confirmation_timeout = CONFIRMATION_TIMEOUT_SEC
        self.motion_estimate = MotionTimeEstimate(
            initial_volume_ul, initial_channels, link_channel_id, hardware_capacity_ul)
        # The chamber may already contain one prior delivery when a run starts.
        # Each successful liquid row replaces this with its actual delivery count.
        self._chamber_liquid_delivery_runs = 1

    @pyqtSlot()
    def run(self):
        if not self.dry_run and (not self.serial_port or not self.serial_port.is_open):
            self.sequence_error.emit("Serial port is not connected or available.")
            return

        n_steps = len(self.sequence)
        if n_steps == 0:
            self.sequence_error.emit("Sequence is empty.")
            return

        self.overall_progress.emit(0, f"0/{n_steps} steps completed")
        for i, step_data in enumerate(self.sequence):
            if not self._running:
                self.sequence_stopped.emit()
                return
            if self._finish_graceful_stop():
                return

            self.step_started.emit(i, n_steps, step_data)
            self.overall_progress.emit(int(round(100 * i / n_steps)), f"Step {i + 1}/{n_steps}")

            if step_data.get("type") != "stainer_protocol":
                self.sequence_error.emit(f"Unknown step type at step {i + 1}: {step_data.get('type')}")
                return

            success = self._execute_stainer_protocol(step_data, i + 1)
            if not success:
                return
            if self._finish_graceful_stop():
                return

            self.step_finished.emit(i)
            self.overall_progress.emit(int(round(100 * (i + 1) / n_steps)), f"{i + 1}/{n_steps} steps completed")

        if self._running:
            self.step_progress.emit(100, "Sequence completed")
            self.countdown.emit(0, "Finished")
            self.sequence_finished.emit()

    def _execute_stainer_protocol(
        self,
        protocol_params: Dict[str, Any],
        overall_step_num: int,
    ) -> bool:
        sample_ch_id = str(protocol_params["sample_ch_id"])
        reagent_ch_id = protocol_params["reagent_ch_id"]
        waste_ch_id = protocol_params["waste_ch_id"]
        air_ch_id = protocol_params["air_ch_id"]
        reagent_vol = int(round(float(protocol_params["reagent_vol"])))
        incubation_sec = int(round(float(protocol_params["incubation"])))
        temp = protocol_temperature(protocol_params["temperature"])
        pause_for_confirmation = bool(protocol_params.get("pause_for_confirmation", False))

        if reagent_vol > 0 and (self.hardware_capacity_ul is None or self.hardware_capacity_ul <= 0):
            self.sequence_error.emit(
                "Syringe capacity is unknown. Connect to the firmware and wait for a valid CAP:<microliters> response."
            )
            return False

        sample_withdraw_ul = None
        if reagent_vol > 0:
            assert self.hardware_capacity_ul is not None
            sample_withdraw_ul = self.hardware_capacity_ul - SAMPLE_WITHDRAW_RESERVE_UL
            if sample_withdraw_ul <= 0:
                self.sequence_error.emit(
                    f"Hardware capacity ({self.hardware_capacity_ul} µL) must exceed the "
                    f"{SAMPLE_WITHDRAW_RESERVE_UL} µL chamber-withdraw reserve."
                )
                return False

        delivery_volumes = []
        if reagent_vol > 0:
            try:
                delivery_volumes = split_reagent_delivery_volumes(
                    reagent_vol, self.hardware_capacity_ul)
            except ValueError as exc:
                self.sequence_error.emit(str(exc))
                return False

        withdrawal_count = self._chamber_liquid_delivery_runs
        sub_operations = []
        if reagent_vol > 0:
            sub_operations.extend([
                {"desc": "Switch to waste", "cmd": f"CH:{waste_ch_id}\n", "expect": f"CH:{waste_ch_id}"},
                {"desc": "Push to waste", "cmd": "VOL:0\n", "expect": "VOL:0"},
            ])
            for withdrawal_index in range(1, withdrawal_count + 1):
                withdrawal_suffix = (
                    f" (withdrawal {withdrawal_index}/{withdrawal_count})"
                    if withdrawal_count > 1 else ""
                )
                sub_operations.extend([
                    {"desc": f"Switch to sample chamber{withdrawal_suffix}", "cmd": f"CH:{sample_ch_id}\n", "expect": f"CH:{sample_ch_id}"},
                    {
                        "desc": f"Withdraw sample chamber liquid{withdrawal_suffix}",
                        "cmd": f"VOL:{sample_withdraw_ul}\n",
                        "expect": f"VOL:{sample_withdraw_ul}",
                    },
                    {"desc": f"Switch to waste{withdrawal_suffix}", "cmd": f"CH:{waste_ch_id}\n", "expect": f"CH:{waste_ch_id}"},
                    {"desc": f"Push waste{withdrawal_suffix}", "cmd": "VOL:0\n", "expect": "VOL:0"},
                ])
            delivery_count = len(delivery_volumes)
            for delivery_index, delivery_volume in enumerate(delivery_volumes, start=1):
                reagent_pull_volume = AIR_GAP_UL + delivery_volume
                reagent_air_volume = reagent_pull_volume + SECOND_AIR_GAP_UL
                run_suffix = f" (run {delivery_index}/{delivery_count})" if delivery_count > 1 else ""
                sub_operations.extend([
                    {"desc": f"Switch to air{run_suffix}", "cmd": f"CH:{air_ch_id}\n", "expect": f"CH:{air_ch_id}"},
                    {"desc": f"Pull air gap{run_suffix}", "cmd": f"VOL:{AIR_GAP_UL}\n", "expect": f"VOL:{AIR_GAP_UL}"},
                    {"desc": f"Switch to reagent{run_suffix}", "cmd": f"CH:{reagent_ch_id}\n", "expect": f"CH:{reagent_ch_id}"},
                    {"desc": f"Pull {delivery_volume} µL reagent{run_suffix}", "cmd": f"VOL:{reagent_pull_volume}\n", "expect": f"VOL:{reagent_pull_volume}"},
                    {"desc": f"Switch to air{run_suffix}", "cmd": f"CH:{air_ch_id}\n", "expect": f"CH:{air_ch_id}"},
                    {"desc": f"Pull second air gap{run_suffix}", "cmd": f"VOL:{reagent_air_volume}\n", "expect": f"VOL:{reagent_air_volume}"},
                    {"desc": f"Switch to sample chamber{run_suffix}", "cmd": f"CH:{sample_ch_id}\n", "expect": f"CH:{sample_ch_id}"},
                    {"desc": f"Deliver reagent to sample{run_suffix}", "cmd": "VOL:0\n", "expect": "VOL:0"},
                ])

        if temp is not None:
            sub_operations.append({
                "desc": "Set incubation temperature", "cmd": f"TEMP:{temp}\n",
                "expect": f"TEMP:{temp}" if REQUIRE_OPTIONAL_COMMAND_CONFIRMATION else None,
                "optional": True,
            })
        else:
            self.log.emit("    RT: no temperature setpoint sent; existing temperature control is unchanged.")
        sub_operations.extend([
            {
                "desc": "Firmware-controlled incubation",
                "cmd": f"TIME:{incubation_sec}\n",
                "expect": INCUBATION_COMPLETION_REPLY,
                "timeout": incubation_sec + self.confirmation_timeout,
                "countdown_sec": incubation_sec,
            },
        ])

        if temp is not None:
            sub_operations.append({"desc": "Return temperature to RT (18–26 °C, maximum 2 min)",
                                   "cooldown_to_rt": True})

        total_sub = len(sub_operations)
        future_steps = self.sequence[overall_step_num:]
        future_liquid_runs = len(delivery_volumes) if delivery_volumes else self._chamber_liquid_delivery_runs
        self._emit_remaining_estimate(sub_operations, future_steps, future_liquid_runs)
        for sub_i, op in enumerate(sub_operations, start=1):
            if not self._running:
                self.sequence_stopped.emit()
                return False
            if self._finish_graceful_stop():
                return False

            desc = op["desc"]
            self.sub_step_started.emit(sub_i, total_sub, desc)
            self.step_progress.emit(int(round(100 * (sub_i - 1) / max(total_sub, 1))), f"{desc} ({sub_i}/{total_sub})")
            self.log.emit(f"  Sub-step {overall_step_num}.{sub_i}: {desc}")

            if op.get("cooldown_to_rt"):
                if self.dry_run:
                    for preview in ("TEMP:22", "TEMP?",
                                    "wait for measured 18–26 °C, maximum 120 s", "TEMP:OFF"):
                        self.log.emit(f"    DRY RUN: {preview}")
                elif not self._cooldown_to_rt():
                    return False

            cmd = op.get("cmd")
            if cmd:
                if self.dry_run:
                    self.log.emit(f"    DRY RUN: {cmd.strip()}")
                else:
                    success = self._send_cmd_and_wait_confirmation(
                        command=cmd,
                        expected_confirmation=op.get("expect"),
                        timeout=op.get("timeout", self.confirmation_timeout),
                        optional_command=bool(op.get("optional", False)),
                        step_desc=f"{overall_step_num}.{sub_i} ({desc})",
                        countdown_sec=int(op.get("countdown_sec", 0)),
                    )
                    if not success:
                        return False
                self.motion_estimate.add_operation({"cmd": cmd})
                if not self.dry_run and cmd.startswith(("CH:", "VOL:")):
                    self.motion_status.emit({"volume": self.motion_estimate.volume,
                                             "channels": dict(self.motion_estimate.channels)})

            wait_after = int(round(float(op.get("wait_after", 0))))
            if wait_after > 0:
                if self.dry_run:
                    self.log.emit(f"    DRY RUN: wait {wait_after} s")
                    self.countdown.emit(wait_after, f"Dry-run wait preview: {wait_after} s")
                else:
                    if not self._wait_with_countdown(wait_after, desc):
                        return False

            self.step_progress.emit(int(round(100 * sub_i / max(total_sub, 1))), f"{desc} done")
            self._emit_remaining_estimate(sub_operations[sub_i:], future_steps, future_liquid_runs)
            if self._finish_graceful_stop():
                return False

        if delivery_volumes:
            self._chamber_liquid_delivery_runs = len(delivery_volumes)

        if pause_for_confirmation:
            if self.dry_run:
                self.log.emit("    DRY RUN: pause for user confirmation")
            elif not self._wait_for_user_confirmation(overall_step_num):
                return False
            self._emit_remaining_estimate([], future_steps, self._chamber_liquid_delivery_runs)

        return True


    def _emit_remaining_estimate(self, operations, future_steps, chamber_liquid_runs):
        if not self.dry_run:
            self.eta_updated.emit(estimate_pending_operations_seconds(
                operations, future_steps, self.motion_estimate,
                self.hardware_priming_volume_ul,
                initial_chamber_liquid_runs=chamber_liquid_runs))

    def _cooldown_to_rt(self) -> bool:
        """Exclusive software-only cooldown, bounded by a monotonic deadline."""
        deadline = time.monotonic() + RT_COOLDOWN_MAX_SECONDS
        buffer = ""
        failure = None
        valid_measurement_seen = False
        reached_rt = False
        shutdown_confirmed = False

        def send(command):
            if not self.serial_port or not self.serial_port.is_open:
                raise RuntimeError("Serial connection unavailable")
            self.serial_port.write((command + "\n").encode("utf-8"))
            self.log.emit(f"    Sent: {command}")

        def receive():
            nonlocal buffer
            if not self.serial_port or not self.serial_port.is_open:
                raise RuntimeError("Serial connection lost")
            available = self.serial_port.in_waiting
            if available:
                buffer += self.serial_port.read(available).decode("utf-8", errors="replace")
            lines = []
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                self.log.emit(f"    Received: {line}")
                if line.startswith("ERR"):
                    raise RuntimeError(line)
                if line.startswith("TEMP:") and "," in line:
                    self.temperature_status.emit(line)
                lines.append(line)
            return lines

        def wait_for(expected, until):
            while self._running and time.monotonic() < until:
                if any(line in (expected, "OK:" + expected) for line in receive()):
                    return
                time.sleep(0.02)
            if not self._running:
                raise InterruptedError("Stop requested")
            raise TimeoutError(f"No confirmation for {expected}")

        try:
            self.serial_port.reset_input_buffer()
            send("TEMP:22")
            wait_for("TEMP:22.0", min(deadline, time.monotonic() + RT_COOLDOWN_ACK_SECONDS))
            self.temperature_control_on = True
            next_query = time.monotonic()
            while self._running and time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_query:
                    send("TEMP?")
                    # Same six-second tracking cadence as normal active temperature control.
                    next_query = now + self._temperature_poll_seconds()
                for line in receive():
                    # TEMP:22.0 is a setpoint echo, never a sensor measurement.
                    if not line.startswith("TEMP:") or "," not in line:
                        continue
                    fields = dict(part.split("=", 1) for part in line.split(",")[1:] if "=" in part)
                    if fields.get("SENSOR") != "OK":
                        raise RuntimeError("Cooldown temperature sensor unavailable")
                    try:
                        measured = float(line.split(",", 1)[0][5:])
                    except ValueError:
                        continue
                    if not math.isfinite(measured):
                        continue
                    valid_measurement_seen = True
                    if 18.0 <= measured <= 26.0:
                        reached_rt = True
                if reached_rt:
                    break
                remaining = max(0, int(math.ceil(deadline - time.monotonic())))
                self.countdown.emit(remaining, f"Returning to RT: up to {remaining} s remaining")
                time.sleep(0.05)
            if not self._running:
                raise InterruptedError("Stop requested")
            if not reached_rt:
                self.log.emit("    WARNING: RT cooldown reached its 2-minute limit; turning control off.")
                if not valid_measurement_seen:
                    raise RuntimeError("No valid measured temperature during cooldown")
        except Exception as exc:
            failure = str(exc)
        finally:
            # Attempt shutdown even on Stop, sensor error, or serial failure.
            # A disconnected/crashed PC cannot guarantee delivery of TEMP:OFF.
            try:
                send("TEMP:OFF")
                if self._running:
                    wait_for("TEMP:OFF", time.monotonic() + RT_COOLDOWN_ACK_SECONDS)
                    shutdown_confirmed = True
                    self.temperature_control_on = False
                    self.temperature_status.emit("TEMP:OFF")
            except Exception as exc:
                failure = f"{failure + '; ' if failure else ''}shutdown not confirmed: {exc}"
                try:
                    send("STOP")
                except Exception:
                    pass
        if not self._running:
            self.sequence_stopped.emit()
            return False
        if failure or not shutdown_confirmed:
            self.sequence_error.emit(f"RT cooldown failed: {failure or 'shutdown not confirmed'}. Sequence stopped.")
            return False
        self.countdown.emit(0, "RT cooldown complete; temperature control off")
        return True

    def _wait_for_user_confirmation(self, step_number: int) -> bool:
        self._resume_event.clear()
        self._paused = True
        message = f"Step {step_number} complete. Click Resume to continue."
        self.log.emit(f"    Paused for user confirmation after step {step_number}.")
        self.user_confirmation_requested.emit(step_number, message)
        while (self._running and not self._graceful_stop_requested
               and not self._resume_event.wait(0.1)):
            pass
        self._paused = False
        if not self._running:
            self.sequence_stopped.emit()
            return False
        if self._finish_graceful_stop():
            return False
        self.log.emit(f"    User confirmed step {step_number}; sequence resumed.")
        self.user_confirmation_resumed.emit(step_number)
        return True

    def resume(self):
        if self._paused:
            self._resume_event.set()

    def _wait_with_countdown(self, wait_time_sec: int, desc: str) -> bool:
        start = time.time()
        last_emit = -1
        while time.time() - start < wait_time_sec:
            if not self._running:
                self.log.emit("Stop requested during incubation/wait.")
                self.sequence_stopped.emit()
                return False
            remaining = max(0, int(round(wait_time_sec - (time.time() - start))))
            if remaining != last_emit:
                self.countdown.emit(remaining, f"{desc}: {format_seconds(remaining)} remaining")
                last_emit = remaining
            time.sleep(0.1)
        self.countdown.emit(0, f"{desc}: complete")
        return True

    def _temperature_poll_seconds(self) -> float:
        interval_ms = (TEMPERATURE_POLL_CONTROL_ON_MS if self.temperature_control_on
                       else TEMPERATURE_POLL_CONTROL_OFF_MS)
        return interval_ms / 1000.0

    def _send_cmd_and_wait_confirmation(
        self,
        command: str,
        expected_confirmation: Optional[str],
        timeout: float,
        step_desc: str,
        optional_command: bool = False,
        countdown_sec: int = 0,
    ) -> bool:
        if not self._running:
            return False
        try:
            assert self.serial_port is not None
            self.serial_port.reset_input_buffer()
            self.serial_port.reset_output_buffer()
            self.serial_port.write(command.encode("utf-8"))
            if command.startswith("TEMP:"):
                self.temperature_control_on = command.strip() != "TEMP:OFF"
            self.log.emit(f"    Sent: {command.strip()}")

            if expected_confirmation is None:
                # For current legacy firmware compatibility, optional commands may not acknowledge.
                time.sleep(0.2)
                return self._running

            self.log.emit(f"    Waiting for: {expected_confirmation}")
            start_time = time.time()
            buffer = ""
            last_countdown = None
            next_temperature_query = (
                start_time + self._temperature_poll_seconds()
                if expected_confirmation == INCUBATION_COMPLETION_REPLY
                else None
            )
            while time.time() - start_time < timeout:
                if not self._running:
                    self.sequence_stopped.emit()
                    return False

                if countdown_sec > 0:
                    elapsed = time.time() - start_time
                    remaining = max(0, int(round(countdown_sec - elapsed)))
                    if remaining != last_countdown:
                        if remaining > 0:
                            countdown_text = f"Firmware incubation: {format_seconds(remaining)} remaining"
                        else:
                            countdown_text = f"Programmed time elapsed; waiting for {INCUBATION_COMPLETION_REPLY}"
                        self.countdown.emit(remaining, countdown_text)
                        last_countdown = remaining

                bytes_available = self.serial_port.in_waiting
                if bytes_available > 0:
                    data_bytes = self.serial_port.read(bytes_available)
                    buffer += data_bytes.decode("utf-8", errors="replace")
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        received_line = line.strip()
                        if not received_line:
                            continue
                        self.log.emit(f"    Received: {received_line}")
                        if received_line == expected_confirmation or received_line == f"OK:{expected_confirmation}":
                            if expected_confirmation == INCUBATION_COMPLETION_REPLY:
                                self.countdown.emit(0, "Firmware incubation complete")
                            self.log.emit(f"    Confirmation OK for {step_desc}.")
                            return True
                        if expected_confirmation and received_line.startswith("OK:") and expected_confirmation in received_line:
                            if expected_confirmation == INCUBATION_COMPLETION_REPLY:
                                self.countdown.emit(0, "Firmware incubation complete")
                            self.log.emit(f"    Confirmation OK for {step_desc}: {received_line}")
                            return True
                        if received_line.startswith("ERR"):
                            self.sequence_error.emit(f"Firmware error during {step_desc}: {received_line}")
                            return False
                        if received_line.startswith("WARN"):
                            self.log.emit(f"    Warning from firmware: {received_line}")
                            if optional_command:
                                self.log.emit(f"    Optional command warning accepted for {step_desc}.")
                                return True
                        if received_line.startswith("TEMP:"):
                            if "CTRL=ON" in received_line:
                                self.temperature_control_on = True
                            elif "CTRL=OFF" in received_line:
                                self.temperature_control_on = False
                            self.temperature_status.emit(received_line)
                if next_temperature_query is not None and time.time() >= next_temperature_query:
                    self.serial_port.write(b"TEMP?\n" if self.temperature_control_on else b"MEAS\n")
                    next_temperature_query = time.time() + self._temperature_poll_seconds()
                time.sleep(0.05)

            self.sequence_error.emit(f"Timeout waiting for '{expected_confirmation}' during {step_desc}.")
            return False
        except serial.SerialException as exc:
            self.sequence_error.emit(f"Serial error during {step_desc}: {exc}")
            return False
        except Exception as exc:
            self.sequence_error.emit(f"Unexpected error during {step_desc}: {exc}")
            return False

    def stop(self):
        self._running = False
        self._resume_event.set()

    def request_graceful_stop(self):
        """Finish the active operation, then issue firmware STOP before another operation."""
        if self._running:
            self._graceful_stop_requested = True
            self._resume_event.set()

    def _finish_graceful_stop(self) -> bool:
        if not self._graceful_stop_requested or not self._running:
            return False
        self._graceful_stop_requested = False
        if self.dry_run:
            self.log.emit("    DRY RUN: graceful Stop reached the end of the current operation.")
        elif self.serial_port and self.serial_port.is_open:
            try:
                self.serial_port.write(b"STOP\n")
                self.log.emit("    Sent: STOP (after current operation completed)")
            except Exception as exc:
                self._running = False
                self.sequence_error.emit(f"Could not send deferred STOP: {exc}")
                return True
        self._running = False
        self.sequence_stopped.emit()
        return True


class MaintenanceWorker(SequenceWorker):
    """Runs an explicitly constructed maintenance command list with feedback checks."""

    def __init__(self, serial_port: serial.Serial, operations: List[Dict[str, Any]]):
        super().__init__(serial_port, [{"type": "maintenance"}])
        self.operations = operations

    @pyqtSlot()
    def run(self):
        if not self.serial_port or not self.serial_port.is_open:
            self.sequence_error.emit("Serial port is not connected or available.")
            return
        total = len(self.operations)
        self.overall_progress.emit(0, f"0/{total} maintenance commands completed")
        for index, op in enumerate(self.operations, start=1):
            if not self._running:
                self.sequence_stopped.emit()
                return
            if self._finish_graceful_stop():
                return
            desc = str(op["desc"])
            self.sub_step_started.emit(index, total, desc)
            self.step_progress.emit(int(round(100 * (index - 1) / max(total, 1))), desc)
            self.log.emit(f"  Maintenance {index}/{total}: {desc}")
            if not self._send_cmd_and_wait_confirmation(
                command=str(op["cmd"]),
                expected_confirmation=str(op["expect"]),
                timeout=self.confirmation_timeout,
                step_desc=f"maintenance {index}/{total} ({desc})",
            ):
                return
            if self._finish_graceful_stop():
                return
            self.overall_progress.emit(
                int(round(100 * index / max(total, 1))),
                f"{index}/{total} maintenance commands completed",
            )
        self.step_progress.emit(100, "Maintenance completed")
        self.sequence_finished.emit()


def format_seconds(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def current_timestamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")




class MotionTimeEstimate:
    """Prediction-only state; never sends commands or authorizes movement."""

    def __init__(self, volume=None, channels=None, link_channel="1-2", capacity=1000):
        self.volume = volume
        self.channels = dict(channels or {})
        self.link_channel = int(str(link_channel or "1-2").split("-")[-1])
        self.capacity = capacity or ESTIMATE_SYRINGE_CAPACITY_UL

    def copy(self):
        return MotionTimeEstimate(self.volume, self.channels,
                                  f"1-{self.link_channel}", self.capacity)

    @staticmethod
    def volume_seconds(start, target):
        delta = target - start
        if delta == 0:
            return 2.0
        seconds = (ACTUATOR_PULL_OVERHEAD_SEC + delta / ACTUATOR_PULL_UL_PER_SEC
                   if delta > 0 else
                   ACTUATOR_PUSH_OVERHEAD_SEC - delta / ACTUATOR_PUSH_UL_PER_SEC)
        return float(max(2, round(seconds)))

    def add_volume(self, target):
        # Unknown position: reserve the worse of both calibrated endpoints.
        seconds = (max(self.volume_seconds(0, target),
                       self.volume_seconds(self.capacity, target))
                   if self.volume is None else self.volume_seconds(self.volume, target))
        self.volume = target
        return seconds

    def _valve_stage(self, group, target):
        previous = self.channels.get(group)
        measured = ({(1, 8): 3.25, (8, 1): 3.0, (2, 8): 3.0,
                     (8, 2): 3.0, (2, 1): 1.0, (1, 2): 1.0}
                    if group == 1 else
                    {(3, 6): 2.0, (6, 3): 2.0, (3, 7): 2.0, (7, 3): 2.0})
        seconds = (1.0 if previous == target else
                   measured.get((previous, target), VALVE_UNTESTED_STAGE_SECONDS))
        self.channels[group] = target
        return seconds

    def add_channel(self, channel_id):
        group, target = map(int, str(channel_id).split("-"))
        seconds = self._valve_stage(group, target)
        if group == 2:
            seconds += self._valve_stage(1, self.link_channel)
        return seconds

    def add_operation(self, op):
        if op.get("cooldown_to_rt"):
            return RT_COOLDOWN_MAX_SECONDS
        command = str(op.get("cmd", "")).strip()
        if command.startswith("CH:"):
            return self.add_channel(command[3:])
        if command.startswith("VOL:"):
            return self.add_volume(float(command[4:]))
        if command.startswith("TIME:"):
            return max(0, float(command[5:]))
        return 0.2 if command.startswith("TEMP:") else 0.0



def estimate_sequence_duration_seconds(
    sequence: List[Dict[str, Any]],
    capacity_ul: Optional[int] = None,
    priming_volume_ul: Optional[int] = None,
    initial_volume_ul: Optional[float] = None,
    initial_skip_withdrawal: bool = False,
    initial_channels: Optional[Dict[int, int]] = None,
    link_channel_id: Optional[str] = None,
    planning_time: Optional[datetime.datetime] = None,
    _motion: Optional[MotionTimeEstimate] = None,
    initial_chamber_liquid_runs: int = 1,
) -> int:
    """Estimate standard single-chamber motion, incubation, and cooldown."""
    capacity = int(capacity_ul) if capacity_ul and capacity_ul > 0 else ESTIMATE_SYRINGE_CAPACITY_UL
    motion = _motion if _motion is not None else MotionTimeEstimate(
        initial_volume_ul, initial_channels, link_channel_id, capacity)
    chamber_liquid_runs = max(1, min(MAX_REAGENT_DELIVERY_RUNS, int(initial_chamber_liquid_runs)))
    total = 0.0
    for step in sequence:
        reagent_volume = max(0, int(round(float(step.get("reagent_vol", 0)))))
        if reagent_volume > 0:
            try:
                delivery_volumes = split_reagent_delivery_volumes(reagent_volume, capacity)
            except ValueError:
                # Keep the Protocol Builder estimate usable before a matching CAP
                # is available. Run preflight still rejects an impossible volume.
                delivery_volumes = [reagent_volume]
            for command in (f"CH:{step.get('waste_ch_id', '1-1')}", "VOL:0"):
                total += motion.add_operation({"cmd": command})
            for _ in range(chamber_liquid_runs):
                for command in (
                    f"CH:{step.get('sample_ch_id', '1-1')}",
                    f"VOL:{capacity - SAMPLE_WITHDRAW_RESERVE_UL}",
                    f"CH:{step.get('waste_ch_id', '1-1')}", "VOL:0",
                ):
                    total += motion.add_operation({"cmd": command})
            for delivery_volume in delivery_volumes:
                for command in (
                    f"CH:{step.get('air_ch_id', '1-1')}", f"VOL:{AIR_GAP_UL}",
                    f"CH:{step.get('reagent_ch_id', '1-1')}", f"VOL:{AIR_GAP_UL + delivery_volume}",
                    f"CH:{step.get('air_ch_id', '1-1')}",
                    f"VOL:{AIR_GAP_UL + delivery_volume + SECOND_AIR_GAP_UL}",
                    f"CH:{step.get('sample_ch_id', '1-1')}", "VOL:0",
                ):
                    total += motion.add_operation({"cmd": command})
            chamber_liquid_runs = max(1, len(delivery_volumes))
        controlled = protocol_temperature(step.get("temperature", ROOM_TEMPERATURE)) is not None
        total += max(0, float(step.get("incubation", 0)))
        if controlled:
            total += 0.2 + RT_COOLDOWN_MAX_SECONDS
    return max(0, int(round(total)))


def estimate_pending_operations_seconds(operations, future_steps, motion,
                                       priming_volume_ul=None, skip_withdrawal=False,
                                       planning_time=None, initial_chamber_liquid_runs=1):
    """Estimate remaining confirmed commands plus standard future rows."""
    state = motion.copy()
    total = sum(state.add_operation(op) + float(op.get("wait_after", 0)) for op in operations)
    total += estimate_sequence_duration_seconds(
        future_steps, state.capacity, priming_volume_ul, _motion=state,
        initial_chamber_liquid_runs=initial_chamber_liquid_runs)
    return max(0, round(total))

class StainPilotApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} Manager v{APP_VERSION}")
        self.setMinimumSize(1320, 860)
        self.resize(1480, 920)

        self.channel_ids = [f"{b}-{c}" for b in range(1, 3) for c in range(1, 9)]
        self.channel_name_edits: Dict[str, QLineEdit] = {}
        self.sequence: List[Dict[str, Any]] = []
        self._step_statuses: Dict[int, str] = {}
        self._loaded_builder_defaults: Optional[Dict[str, Any]] = None

        self.serial_port: Optional[serial.Serial] = None
        self.serial_thread: Optional[QThread] = None
        self.serial_worker: Optional[SerialWorker] = None
        self.sequence_thread: Optional[QThread] = None
        self.sequence_worker: Optional[SequenceWorker] = None
        self.maintenance_thread: Optional[QThread] = None
        self.maintenance_worker: Optional[MaintenanceWorker] = None
        self.maintenance_name = ""
        self.is_maintenance_running = False
        self.is_sequence_running = False
        self.is_sequence_paused = False
        self._graceful_stop_requested = False
        self._pause_started_at: Optional[datetime.datetime] = None
        self._run_estimated_finish: Optional[datetime.datetime] = None
        self._handling_sequence_end = False
        self.last_hw_status = "Not queried"
        self.last_fw_status = "Unknown"
        self.last_device_status = "Disconnected"
        self.known_motion = MotionTimeEstimate()
        self.device_capacity_ul: Optional[int] = None
        self.device_priming_volume_ul: Optional[int] = None
        self._loaded_protocol_capacity_ul: Optional[int] = None
        self._loaded_protocol_priming_volume_ul: Optional[int] = None
        self._protocol_hardware_mismatch_warned = set()
        self.link_channel_id: Optional[str] = None
        self._link_query_received = False
        self.temperature_control_on: Optional[bool] = None
        self._connection_generation = 0
        self.protocol_start_datetime: Optional[datetime.datetime] = None
        self._waiting_for_scheduled_start = False
        self._scheduled_start_timer = QTimer(self)
        self._scheduled_start_timer.setSingleShot(True)
        self._scheduled_start_timer.timeout.connect(self._release_scheduled_start)
        self._scheduled_countdown_timer = QTimer(self)
        self._scheduled_countdown_timer.timeout.connect(self._update_scheduled_start_countdown)

        self.session_log_path = self._create_session_log_path()

        self._build_ui()
        self._install_combo_popup_views()
        self._apply_stylesheet()
        self._connect_signals()
        self._load_settings()
        self._populate_protocol_combos()
        self._apply_loaded_builder_defaults()
        self.populate_ports()
        self._update_ui_state()
        self.log_message(f"{APP_NAME} Manager v{APP_VERSION} started.")
        self.log_message(f"Session log: {self.session_log_path}")

        self.datetime_timer = QTimer(self)
        self.datetime_timer.timeout.connect(self._update_datetime)
        self.datetime_timer.start(1000)

        self.temperature_poll_timer = QTimer(self)
        self.temperature_poll_timer.timeout.connect(self._poll_temperature)
        self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_OFF_MS)
        self.temperature_poll_timer.start()
        self._update_datetime()

    # ---------------- UI construction ----------------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        self._build_top_bar(root)
        self._build_progress_bar(root)
        self._build_main_pages(root)
        self._build_log_dock()

    def _build_top_bar(self, root: QVBoxLayout):
        top = QFrame()
        top.setObjectName("TopBar")
        layout = QHBoxLayout(top)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        title = QLabel(f"{APP_NAME} Manager v{APP_VERSION}")
        title.setObjectName("TitleLabel")
        layout.addWidget(title)

        self.port_combo = VisibleComboBox()
        self.port_combo.setMinimumWidth(260)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("RefreshButton")
        self.connect_button = QPushButton("Connect")
        self.connect_button.setObjectName("ConnectButton")
        self.connect_button.setCheckable(True)
        layout.addWidget(QLabel("Port:"))
        layout.addWidget(self.port_combo)
        layout.addWidget(self.refresh_button)
        layout.addWidget(self.connect_button)

        self.run_sequence_button = QPushButton("Run")
        self.run_sequence_button.setObjectName("RunButton")
        self.stop_sequence_button = QPushButton("Stop")
        self.stop_sequence_button.setObjectName("StopButton")
        self.stop_sequence_button.setToolTip(
            "Finish the active valve, actuator, incubation, or maintenance operation; then send STOP before the next command."
        )
        self.resume_sequence_button = QPushButton("Resume")
        self.resume_sequence_button.setObjectName("ResumeButton")
        self.resume_sequence_button.setEnabled(False)
        self.emergency_stop_button = QPushButton("EMERGENCY STOP")
        self.emergency_stop_button.setObjectName("EmergencyStopButton")
        self.emergency_stop_button.setToolTip(
            "Send STOP to the firmware immediately and cancel the active workflow or scheduled start."
        )
        layout.addWidget(self.run_sequence_button)
        layout.addWidget(self.stop_sequence_button)
        layout.addWidget(self.resume_sequence_button)
        layout.addWidget(self.emergency_stop_button)

        layout.addStretch(1)
        self.device_label = QLabel("Device: Disconnected")
        self.device_label.setObjectName("StatusPill")
        self.firmware_label = QLabel("Unknown")
        self.firmware_label.setObjectName("StatusPill")
        self.hardware_label = QLabel("Not queried")
        self.hardware_label.setObjectName("StatusPill")
        self.datetime_label = QLabel("Date/Time")
        self.datetime_label.setObjectName("DateTimeLabel")
        layout.addWidget(self.device_label)
        layout.addWidget(self.firmware_label)
        layout.addWidget(self.hardware_label)
        layout.addWidget(self.datetime_label)
        root.addWidget(top)

    def _build_progress_bar(self, root: QVBoxLayout):
        box = QFrame()
        box.setObjectName("ProgressPanel")
        layout = QGridLayout(box)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setHorizontalSpacing(10)
        layout.setVerticalSpacing(5)

        self.overall_progress_label = QLabel("Overall: idle")
        self.step_progress_label = QLabel("Current step: idle")
        self.countdown_label = QLabel("Remaining: --")
        self.dashboard_temperature = QLabel("--")
        temperature_row = QWidget()
        temperature_layout = QHBoxLayout(temperature_row)
        temperature_layout.setContentsMargins(0, 0, 0, 0)
        temperature_layout.addWidget(QLabel("Temperature:"))
        temperature_layout.addWidget(self.dashboard_temperature)
        temperature_layout.addStretch(1)
        self.overall_progress_bar = QProgressBar()
        self.step_progress_bar = QProgressBar()
        self.overall_progress_bar.setValue(0)
        self.step_progress_bar.setValue(0)
        self.overall_progress_bar.setTextVisible(True)
        self.step_progress_bar.setTextVisible(True)

        layout.addWidget(self.overall_progress_label, 0, 0)
        layout.addWidget(self.overall_progress_bar, 0, 1)
        layout.addWidget(self.step_progress_label, 1, 0)
        layout.addWidget(self.step_progress_bar, 1, 1)
        layout.addWidget(self.countdown_label, 0, 2)
        layout.addWidget(temperature_row, 1, 2)
        layout.setColumnStretch(1, 1)
        root.addWidget(box)

    def _build_main_pages(self, root: QVBoxLayout):
        main = QHBoxLayout()
        main.setSpacing(8)
        root.addLayout(main, 1)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        nav = QFrame()
        nav.setObjectName("NavPanel")
        nav_layout = QVBoxLayout(nav)
        nav_layout.setContentsMargins(8, 8, 8, 8)
        nav_layout.setSpacing(6)

        self.pages = QStackedWidget()
        page_specs = [
            ("Dashboard", self._create_dashboard_page),
            ("Channel Settings", self._create_channel_settings_page),
            ("Protocol Builder", self._create_protocol_builder_page),
            ("Control & Calibration", self._create_control_calibration_page),
            ("Logs", self._create_logs_page),
            ("Help / About", self._create_help_page),
        ]
        for idx, (name, factory) in enumerate(page_specs):
            button = QPushButton(name)
            button.setCheckable(True)
            button.setObjectName("NavButton")
            button.clicked.connect(lambda checked=False, i=idx: self.pages.setCurrentIndex(i))
            self.nav_group.addButton(button, idx)
            nav_layout.addWidget(button)
            self.pages.addWidget(factory())
            if idx == 0:
                button.setChecked(True)
        nav_layout.addStretch(1)
        self.contact_label = QLabel("Hongqiang Ma @ UIUC\nmhq@illinois.edu")
        self.contact_label.setObjectName("ContactLabel")
        nav_layout.addWidget(self.contact_label)

        main.addWidget(nav, 0)
        main.addWidget(self.pages, 1)

    def _create_dashboard_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(10)

        status_group = QGroupBox("Run Dashboard")
        grid = QGridLayout(status_group)
        self.dashboard_fw = QLabel("Unknown")
        self.dashboard_hw = QLabel("Not queried")
        self.dashboard_state = QLabel("Idle")
        self.dashboard_current_step = QLabel("No sequence running")
        self.dashboard_est_finish = QLabel("--")
        pairs = [
            ("Firmware", self.dashboard_fw),
            ("Hardware", self.dashboard_hw),
            ("State", self.dashboard_state),
            ("Current step", self.dashboard_current_step),
            ("Estimated finish", self.dashboard_est_finish),
        ]
        for i, (label, widget) in enumerate(pairs):
            grid.addWidget(QLabel(f"{label}:"), i, 0)
            grid.addWidget(widget, i, 1)
        grid.setColumnStretch(1, 1)
        layout.addWidget(status_group)

        summary_group = QGroupBox("Current Sequence Summary")
        summary_layout = QVBoxLayout(summary_group)
        self.sequence_summary_text = QTextEdit()
        self.sequence_summary_text.setReadOnly(True)
        self.sequence_summary_text.setMinimumHeight(180)
        summary_layout.addWidget(self.sequence_summary_text)
        layout.addWidget(summary_group, 1)

        tips = QLabel("Keep this dashboard open during unattended staining runs; the Stop controls stay visible in the top bar.")
        tips.setObjectName("HintLabel")
        layout.addWidget(tips)
        return page

    def _create_protocol_builder_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        channel_hint = QLabel("Channel names are managed in the previous Channel Settings page, so this page can focus on protocol design.")
        channel_hint.setObjectName("HintLabel")
        layout.addWidget(channel_hint)

        # The protocol builder uses a left/right layout:
        #   Left:  a compact vertical form for adding one staining step.
        #   Right: a wide sequence table for reviewing and managing the protocol.
        # This gives the table more horizontal space while keeping all step parameters
        # visible in one vertical list.
        main_area = QHBoxLayout()
        main_area.setSpacing(10)

        builder_group = QGroupBox("Add Staining Step")
        builder_group.setMinimumWidth(330)
        builder_group.setMaximumWidth(430)
        builder = QGridLayout(builder_group)
        builder.setHorizontalSpacing(8)
        builder.setVerticalSpacing(8)
        builder.setColumnStretch(0, 0)
        builder.setColumnStretch(1, 1)

        self.proto_reagent_combo = VisibleComboBox()
        self.proto_sample_combo = VisibleComboBox()
        self.proto_waste_combo = VisibleComboBox()
        self.proto_air_combo = VisibleComboBox()
        self.proto_reagent_vol_spinbox = VisibleDoubleSpinBox()
        # The hardware-specific limit is validated as 3 × (CAP - 300 µL)
        # after CAP feedback is available.
        self.proto_reagent_vol_spinbox.setRange(0, 100000)
        self.proto_reagent_vol_spinbox.setDecimals(0)
        self.proto_reagent_vol_spinbox.setValue(100)
        self.proto_reagent_vol_spinbox.setSuffix(" µL")
        self.proto_reagent_vol_spinbox.setToolTip(
            "Total reagent volume for this row. The software automatically divides it into up to "
            f"{MAX_REAGENT_DELIVERY_RUNS} delivery runs, each no larger than CAP - "
            f"{AIR_GAP_UL + SECOND_AIR_GAP_UL} µL."
        )
        self.proto_incubation_spinbox = VisibleDoubleSpinBox()
        self.proto_incubation_spinbox.setRange(0, 1440)
        self.proto_incubation_spinbox.setDecimals(1)
        self.proto_incubation_spinbox.setValue(10.0)
        self.proto_incubation_spinbox.setSuffix(" min")
        self.proto_shake_spinbox = VisibleDoubleSpinBox()
        self.proto_shake_spinbox.setRange(0, 300)
        self.proto_shake_spinbox.setDecimals(0)
        self.proto_shake_spinbox.setValue(0)
        self.proto_shake_spinbox.setSuffix(" rpm")
        self.proto_shake_spinbox.setVisible(False)
        self.proto_temp_spinbox = ProtocolTemperatureSpinBox()
        self.proto_temp_spinbox.setRange(RT_SPINBOX_VALUE, 100)
        self.proto_temp_spinbox.setDecimals(1)
        self.proto_temp_spinbox.setSpecialValueText(ROOM_TEMPERATURE)
        self.proto_temp_spinbox.setValue(RT_SPINBOX_VALUE)
        self.proto_temp_spinbox.setSuffix(" °C")
        rt_help = (
            "RT = room temperature: no TEMP setpoint command is sent. "
            "Existing firmware temperature control remains unchanged; RT does not turn it off. "
            "Click RT to select room temperature, or enter a numeric °C setpoint."
        )
        self.proto_temp_spinbox.setToolTip(rt_help)
        self.proto_rt_button = QPushButton(ROOM_TEMPERATURE)
        self.proto_rt_button.setFixedWidth(44)
        self.proto_rt_button.setToolTip(rt_help)
        self.proto_rt_button.clicked.connect(lambda: self.proto_temp_spinbox.setValue(RT_SPINBOX_VALUE))
        temperature_field = QWidget()
        temperature_layout = QHBoxLayout(temperature_field)
        temperature_layout.setContentsMargins(0, 0, 0, 0)
        temperature_layout.addWidget(self.proto_temp_spinbox, 1)
        temperature_layout.addWidget(self.proto_rt_button)
        self.proto_pause_confirmation_checkbox = QCheckBox("Pause for User Confirmation")
        pause_help = (
            "Pauses after incubation and any return-to-source handling. The sequence advances only after "
            "the user clicks Resume."
        )
        self.proto_pause_confirmation_checkbox.setToolTip(pause_help)
        self.proto_start_time_button = QPushButton("Set Start Time…")
        self.proto_start_time_button.setToolTip(
            "Choose when the complete protocol should begin. Click Run beforehand; StainPilot will wait until that time.")
        self.add_protocol_button = QPushButton("Add Step to Sequence")
        self.add_protocol_button.setObjectName("AddProtocolButton")
        self.add_protocol_button.setMinimumHeight(38)

        fields = [
            ("Reagent Ch:", self.proto_reagent_combo),
            ("Sample Ch:", self.proto_sample_combo),
            ("Waste Ch:", self.proto_waste_combo),
            ("Air Ch:", self.proto_air_combo),
            ("Reagent Vol:", self.proto_reagent_vol_spinbox),
            ("Incubation:", self.proto_incubation_spinbox),
            ("Temp:", temperature_field),
        ]
        for row, (label_text, widget) in enumerate(fields):
            label = QLabel(label_text)
            label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            builder.addWidget(label, row, 0)
            builder.addWidget(widget, row, 1)

        options_row = len(fields)
        builder.addWidget(self.proto_pause_confirmation_checkbox, options_row, 0, 1, 2)
        builder.addWidget(self.add_protocol_button, options_row + 1, 0, 1, 2)
        builder.addWidget(self.proto_start_time_button, options_row + 2, 0, 1, 2)
        builder.setRowStretch(options_row + 3, 1)
        main_area.addWidget(builder_group, 0)

        sequence_group = QGroupBox("Sequence Table")
        seq_layout = QVBoxLayout(sequence_group)
        self.sequence_table = QTableWidget(0, 7)
        self.sequence_table.setHorizontalHeaderLabels(["Sample", "Reagent", "Volume", "Incubation", "Temp", "Handling", "Status"])
        self.sequence_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.sequence_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.sequence_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        seq_layout.addWidget(self.sequence_table, 1)

        seq_buttons = QHBoxLayout()
        self.remove_selected_step_button = QPushButton("Remove Selected")
        self.renew_selected_step_button = QPushButton("Renew Selected")
        self.renew_selected_step_button.setToolTip(
            "Replace the selected row with the current Add Staining Step settings."
        )
        self.remove_last_step_button = QPushButton("Remove Last")
        self.clear_sequence_button = QPushButton("Clear")
        self.save_sequence_button = QPushButton("Save")
        self.load_sequence_button = QPushButton("Load")
        self.dry_run_button = QPushButton("Dry Run Preview")
        for button in [
            self.renew_selected_step_button,
            self.remove_selected_step_button,
            self.remove_last_step_button,
            self.clear_sequence_button,
            self.save_sequence_button,
            self.load_sequence_button,
        ]:
            seq_buttons.addWidget(button)
        seq_buttons.addStretch(1)
        seq_layout.addLayout(seq_buttons)
        preview_row = QHBoxLayout()
        preview_row.addWidget(self.dry_run_button)
        self.protocol_estimate_label = QLabel(
            "Estimated duration: --\nEstimated finish: --\n"
            "Washing Buffer usage: --\nWaste generated: --"
        )
        self.protocol_estimate_label.setWordWrap(True)
        self.protocol_estimate_label.setToolTip(
            "Planning estimate, refreshed when the protocol changes. Includes machine work, "
            "incubation and cooldown allowances; user-confirmation waits are excluded. "
            "Washing Buffer usage sums the reagent volume of rows assigned to the channel currently named "
            "Washing Buffer. Waste is a conservative estimate of commanded chamber discharge: CAP - 200 µL "
            "for every liquid-transfer row. Before CAP feedback, the estimate uses a 1000 µL syringe."
        )
        preview_row.addWidget(self.protocol_estimate_label, 1)
        seq_layout.addLayout(preview_row)
        main_area.addWidget(sequence_group, 1)

        layout.addLayout(main_area, 1)
        return page

    def _create_channel_settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        info = QLabel(
            "These persistent channel names are saved in the user configuration and reused by the Protocol Builder and "
            "Control & Calibration pages. The channel reported by LINK? is named Channel Link and locked automatically."
        )
        info.setObjectName("HintLabel")
        layout.addWidget(info)

        channel_group = QGroupBox("Channel Names")
        names_layout = QGridLayout(channel_group)
        names_layout.setSpacing(6)
        names_layout.setHorizontalSpacing(12)
        for i, ch_id in enumerate(self.channel_ids):
            edit = QLineEdit(DEFAULT_CHANNEL_NAMES.get(ch_id, f"Channel {ch_id}"))
            self.channel_name_edits[ch_id] = edit
            row = i % 8
            col = (i // 8) * 2
            label = QLabel(f"Ch {ch_id}:")
            label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            names_layout.addWidget(label, row, col)
            names_layout.addWidget(edit, row, col + 1)
        names_layout.setColumnStretch(1, 1)
        names_layout.setColumnStretch(3, 1)
        layout.addWidget(channel_group)

        default_note = QTextEdit()
        default_note.setReadOnly(True)
        default_note.setMaximumHeight(150)
        default_note.setMarkdown(
            """
### Suggested use

Use the exact role names **Sample Chamber**, **Waste**, **Washing Buffer**, and **Air** for maintenance routines. Channel Link is assigned and locked from firmware `LINK?` feedback.

Other channels may use descriptive names such as Imaging Buffer, Blocking Buffer, and antibody/reagent reservoirs.

After editing a name, press Enter or click outside the box; protocol dropdowns will update automatically.
"""
        )
        layout.addWidget(default_note)
        layout.addStretch(1)
        return page

    def _create_manual_control_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        group = QGroupBox("Manual Control")
        grid = QGridLayout(group)
        self.manual_channel_combo = VisibleComboBox()
        self.manual_volume_spinbox = VisibleDoubleSpinBox()
        self.manual_volume_spinbox.setRange(0, 5000)
        self.manual_volume_spinbox.setDecimals(0)
        self.manual_volume_spinbox.setSuffix(" µL")
        self.manual_temp_spinbox = VisibleDoubleSpinBox()
        self.manual_temp_spinbox.setRange(0, 100)
        self.manual_temp_spinbox.setDecimals(1)
        self.manual_temp_spinbox.setSuffix(" °C")
        self.manual_temp_spinbox.setValue(25)
        self.manual_shake_spinbox = VisibleDoubleSpinBox()
        self.manual_shake_spinbox.setRange(0, 300)
        self.manual_shake_spinbox.setDecimals(0)
        self.manual_shake_spinbox.setSuffix(" rpm")
        self.manual_shake_spinbox.setVisible(False)
        self.manual_time_spinbox = VisibleSpinBox()
        self.manual_time_spinbox.setRange(0, 86400)
        self.manual_time_spinbox.setSuffix(" s")

        self.manual_set_channel_button = QPushButton("Send CH")
        self.manual_set_volume_button = QPushButton("Send VOL")
        self.manual_set_temp_button = QPushButton("Send TEMP")
        self.manual_set_shake_button = QPushButton("Send SHAKE")
        self.manual_set_shake_button.setVisible(False)
        self.manual_set_time_button = QPushButton("Send TIME")
        self.manual_status_button = QPushButton("STATUS?")
        self.manual_hw_button = QPushButton("HW?")
        self.manual_fw_button = QPushButton("FW?")
        self.manual_raw_button = QPushButton("RAW?")
        self.manual_stop_button = QPushButton("STOP")
        self.manual_stop_button.setObjectName("EmergencyStopButton")

        rows = [
            ("Valve channel", self.manual_channel_combo, self.manual_set_channel_button),
            ("Syringe volume", self.manual_volume_spinbox, self.manual_set_volume_button),
            ("Temperature", self.manual_temp_spinbox, self.manual_set_temp_button),
            ("Timer", self.manual_time_spinbox, self.manual_set_time_button),
        ]
        for i, (label_text, widget, button) in enumerate(rows):
            grid.addWidget(QLabel(label_text), i, 0)
            grid.addWidget(widget, i, 1)
            grid.addWidget(button, i, 2)
        query_layout = QHBoxLayout()
        for button in [self.manual_status_button, self.manual_hw_button, self.manual_fw_button, self.manual_raw_button, self.manual_stop_button]:
            query_layout.addWidget(button)
        grid.addLayout(query_layout, len(rows), 0, 1, 3)
        self.system_clean_button = QPushButton("System Clean")
        self.system_prime_button = QPushButton("System Prime")
        self.chamber_drain_button = QPushButton("Chamber Drain")
        self.return_home_button = QPushButton("Return Home")
        self.system_clean_button.setToolTip(
            "Clean each eligible tube using the smaller of CAP - 200 µL or 500 µL Washing Buffer, followed by 200 µL Air.")
        self.system_prime_button.setToolTip(
            "Prime every reagent channel using PRIM feedback, excluding Channel Link, Sample Chamber, Waste, and Air.")
        self.chamber_drain_button.setToolTip("Withdraw the sample chamber to CAP and discharge it to Waste at VOL:0.")
        self.return_home_button.setToolTip(
            "Return the actuator to VOL:0, valve 2 to CH:2-1, and valve 1 to CH:1-1.")
        maintenance_layout = QHBoxLayout()
        maintenance_layout.addWidget(self.system_clean_button)
        maintenance_layout.addWidget(self.system_prime_button)
        maintenance_layout.addWidget(self.chamber_drain_button)
        maintenance_layout.addWidget(self.return_home_button)
        grid.addLayout(maintenance_layout, len(rows) + 1, 0, 1, 3)
        maintenance_note = QLabel(
            "Safety note: Before System Clean, place a suitable waste-collection container at the end of every tube. "
            "System Prime uses the firmware PRIM volume on every reagent channel except Channel Link, Sample Chamber, Waste, and Air."
        )
        maintenance_note.setWordWrap(True)
        maintenance_note.setObjectName("HintLabel")
        grid.addWidget(maintenance_note, len(rows) + 2, 0, 1, 3)
        grid.setColumnStretch(1, 1)
        layout.addWidget(group)

        response_group = QGroupBox("Manual Command Response")
        response_layout = QVBoxLayout(response_group)
        self.manual_response_text = QTextEdit()
        self.manual_response_text.setReadOnly(True)
        response_layout.addWidget(self.manual_response_text)
        layout.addWidget(response_group, 1)
        return page

    def _create_control_calibration_page(self) -> QWidget:
        """One main page for manual hardware control, firmware queries, and calibration.

        Manual control and calibration are grouped together because they are both
        device-facing operations used during setup, testing, troubleshooting, and
        maintenance rather than during routine protocol design.
        """
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        info = QLabel(
            "Use this page for direct hardware tests, firmware status queries, and syringe/actuator calibration notes. "
            "Advanced calibration commands should only be used when the device is idle."
        )
        info.setObjectName("HintLabel")
        layout.addWidget(info)

        tabs = QTabWidget()
        tabs.setObjectName("InnerTabs")
        tabs.addTab(self._create_manual_control_page(), "Manual Control")
        tabs.addTab(self._create_hardware_page(), "Device Queries")
        tabs.addTab(self._create_calibration_page(), "Calibration Notes")
        layout.addWidget(tabs, 1)
        return page


    def _create_device_page(self) -> QWidget:
        """Combined page for firmware status, hardware status, and calibration guidance.

        This keeps the main navigation shorter while still giving the device-related
        tools enough space. The sub-tabs are used only inside this page.
        """
        page = QWidget()
        layout = QVBoxLayout(page)
        tabs = QTabWidget()
        tabs.addTab(self._create_hardware_page(), "Status / Queries")
        tabs.addTab(self._create_calibration_page(), "Calibration Notes")
        layout.addWidget(tabs, 1)
        return page

    def _create_hardware_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        quick_group = QGroupBox("Firmware and Hardware Queries")
        query_grid = QGridLayout(quick_group)
        self.query_hw_button = QPushButton("HW?")
        self.query_status_button = QPushButton("STATUS?")
        self.query_fw_button = QPushButton("FW?")
        self.query_ping_button = QPushButton("PING")
        self.query_mem_button = QPushButton("MEM?")
        self.query_err_button = QPushButton("ERR?")
        self.query_warn_button = QPushButton("WARN?")
        self.query_boot_button = QPushButton("BOOT?")
        self.query_reset_reason_button = QPushButton("RESET_REASON?")
        self.query_cap_button = QPushButton("CAP?")
        self.query_prim_button = QPushButton("PRIM?")
        self.query_link_button = QPushButton("LINK?")
        self.query_cal_button = QPushButton("CAL?")
        self.clear_err_button = QPushButton("CLEAR_ERR")
        self.reset_firmware_state_button = QPushButton("RESET")
        query_buttons = [
            self.query_hw_button, self.query_status_button, self.query_fw_button, self.query_ping_button,
            self.query_mem_button, self.query_err_button, self.query_warn_button, self.query_boot_button,
            self.query_reset_reason_button, self.query_cap_button, self.query_prim_button, self.query_link_button, self.query_cal_button,
            self.clear_err_button, self.reset_firmware_state_button,
        ]
        for i, button in enumerate(query_buttons):
            query_grid.addWidget(button, i // 4, i % 4)
        layout.addWidget(quick_group)

        self.hardware_status_text = QTextEdit()
        self.hardware_status_text.setReadOnly(True)
        self.hardware_status_text.setPlaceholderText("Connect the device and click Query HW? to show hardware status.")
        layout.addWidget(self.hardware_status_text, 1)
        return page

    def _create_calibration_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        text = QTextEdit()
        text.setReadOnly(True)
        text.setMarkdown(
            f"""
## Calibration Notes

This page summarizes the calibration workflow supported by the documented Nano Every firmware.

Useful firmware-side calibration and diagnostic commands:

- `RAW?` reads actuator analog feedback.
- `VOL?` reads estimated syringe volume.
- `CH?` reads current valve channel.
- `CAP?` reports active syringe capacity.
- `PRIM?` reports the calibrated reagent-line priming volume.
- `CAL?` reports saved calibration values.
- `CAL:UNLOCK` enables advanced calibration commands.
- `CAL:CAP=5000`, `CAL:PRIM=<volume>`, `CAL:RAW_MIN=<value>`, and `CAL:RAW_MAX=<value>` update calibration values.
- `CAL:SAVE` stores calibration to EEPROM.
- `CAL:LOCK` disables advanced calibration commands again.

Current GUI constants:

- Air gap: **{AIR_GAP_UL} µL**
- Second air gap: **{SECOND_AIR_GAP_UL} µL**
- Final syringe position: **first air gap + reagent volume + second air gap**
- Maximum reagent delivery: **3 × (`CAP?` feedback − {AIR_GAP_UL + SECOND_AIR_GAP_UL} µL)**, divided into up to three near-equal runs
- Sample withdraw volume: **`CAP?` feedback − {SAMPLE_WITHDRAW_RESERVE_UL} µL**
- Priming air-chase position: **`PRIM?` feedback + {PRIMING_AIR_EXTRA_UL} µL**
- Confirmation timeout: **{CONFIRMATION_TIMEOUT_SEC:.0f} s**
"""
        )
        layout.addWidget(text, 1)
        return page

    def _create_logs_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.log_page_info = QLabel(f"Current session log file: {self.session_log_path}")
        self.open_log_folder_button = QPushButton("Show Log Path")
        layout.addWidget(self.log_page_info)
        layout.addWidget(self.open_log_folder_button)
        hint = QTextEdit()
        hint.setReadOnly(True)
        hint.setMarkdown(
            """
## Logs

The persistent log is shown in the bottom dock and is automatically saved to a timestamped text file.

Each run records timestamps, commands, firmware responses, warnings, errors, and sequence progress.
"""
        )
        layout.addWidget(hint, 1)
        return page

    def _create_settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        group = QGroupBox("Run and Compatibility Settings")
        form = QGridLayout(group)
        self.confirm_optional_checkbox = QCheckBox("Require TEMP/TIME firmware confirmation")
        self.confirm_optional_checkbox.setChecked(REQUIRE_OPTIONAL_COMMAND_CONFIRMATION)
        self.confirm_optional_checkbox.setEnabled(False)
        form.addWidget(self.confirm_optional_checkbox, 0, 0, 1, 2)
        form.addWidget(QLabel("Note:"), 1, 0)
        form.addWidget(QLabel("Enable this in code after firmware supports acknowledgements for optional modules."), 1, 1)
        layout.addWidget(group)
        layout.addStretch(1)
        return page

    def _create_help_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        text = QTextEdit()
        text.setReadOnly(True)
        text.setMarkdown(USER_MANUAL_TEXT)
        text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.addWidget(text, 1)
        return page

    def _build_log_dock(self):
        self.log_textedit = QTextEdit()
        self.log_textedit.setReadOnly(True)
        self.log_textedit.setMinimumHeight(140)
        dock = QDockWidget("Live Log", self)
        dock.setWidget(self.log_textedit)
        dock.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        self.log_dock = dock

    def _install_combo_popup_views(self):
        """Use Qt-owned popup views so QComboBox dropdown colors follow the dark stylesheet on Windows."""
        for combo in self.findChildren(QComboBox):
            combo.setView(QListView(combo))

    def _apply_stylesheet(self):
        self.setStyleSheet(
            """
            QMainWindow { background-color: #2b2b2b; }
            QWidget { color: #f0f0f0; font-size: 10.5pt; }
            QFrame#TopBar, QFrame#ProgressPanel, QFrame#NavPanel {
                background-color: #313335; border: 1px solid #555555; border-radius: 8px;
            }
            QLabel#TitleLabel { font-size: 16pt; font-weight: bold; color: #ffffff; }
            QLabel#StatusPill {
                background-color: #414547; border: 1px solid #5f5f5f; border-radius: 10px;
                padding: 5px 9px; color: #d7efff; font-weight: bold;
            }
            QLabel#DateTimeLabel { color: #a6d7ff; font-weight: bold; }
            QLabel#ContactLabel { color: #bdbdbd; font-size: 9pt; }
            QLabel#HintLabel { color: #cfcfcf; font-style: italic; }
            QGroupBox {
                background-color: #3c3f41; border: 1px solid #555555;
                border-radius: 8px; margin-top: 10px; padding: 10px;
                color: #f0f0f0; font-weight: bold;
            }
            QGroupBox::title {
                subcontrol-origin: margin; subcontrol-position: top left;
                padding: 4px 10px; background-color: #555555; color: #ffffff;
                border-radius: 4px; font-weight: bold;
            }
            QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {
                border: 1px solid #5f5f5f; border-radius: 5px; padding: 4px 6px;
                background-color: #4b4f52; min-height: 24px; color: #ffffff;
                selection-background-color: #4a90e2; selection-color: white;
            }
            QDoubleSpinBox, QSpinBox { padding-right: 32px; }
            QDoubleSpinBox::up-button, QSpinBox::up-button {
                subcontrol-origin: border; subcontrol-position: top right;
                width: 28px; background-color: #3c3f41;
                border-left: 1px solid #5f5f5f; border-bottom: 1px solid #5f5f5f;
                border-top-right-radius: 5px;
            }
            QDoubleSpinBox::down-button, QSpinBox::down-button {
                subcontrol-origin: border; subcontrol-position: bottom right;
                width: 28px; background-color: #3c3f41;
                border-left: 1px solid #5f5f5f;
                border-bottom-right-radius: 5px;
            }
            QDoubleSpinBox::up-button:hover, QSpinBox::up-button:hover,
            QDoubleSpinBox::down-button:hover, QSpinBox::down-button:hover {
                background-color: #4a69bd;
            }
            QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus { border-color: #4a90e2; }
            QComboBox::drop-down {
                background-color: #3c3f41; border-left: 1px solid #5f5f5f;
                width: 22px; border-top-right-radius: 5px; border-bottom-right-radius: 5px;
            }
            QComboBox QAbstractItemView {
                background-color: #2b2b2b; color: #f0f0f0;
                selection-background-color: #4a90e2; selection-color: #ffffff;
                border: 1px solid #5f5f5f; outline: 0px;
            }
            QComboBox QAbstractItemView::item {
                min-height: 26px; padding: 4px 8px; background-color: #2b2b2b; color: #f0f0f0;
            }
            QComboBox QAbstractItemView::item:hover {
                background-color: #414547; color: #ffffff;
            }
            QComboBox QAbstractItemView::item:selected {
                background-color: #4a90e2; color: #ffffff;
            }
            QPushButton {
                color: #ffffff; background-color: #555555; border: 1px solid #777777;
                border-radius: 5px; padding: 7px 10px; font-weight: bold; outline: none;
            }
            QPushButton:hover { background-color: #666666; color: #ffffff; }
            QPushButton:pressed { background-color: #444444; color: #ffffff; }
            QPushButton:disabled {
                background-color: #3f3f3f; color: #b8b8b8; border-color: #555555;
            }
            QPushButton#NavButton {
                text-align: left; min-width: 185px; padding: 10px;
                background-color: #3c3f41; color: #f5f5f5; border-color: #555555;
            }
            QPushButton#NavButton:hover { background-color: #4b4f52; color: #ffffff; }
            QPushButton#NavButton:checked { background-color: #4a69bd; border-color: #8aa6ff; color: #ffffff; }
            QPushButton#ConnectButton { background-color: #2f7d32; border-color: #4CAF50; color: #ffffff; }
            QPushButton#ConnectButton:hover { background-color: #43a047; color: #ffffff; }
            QPushButton#ConnectButton:checked { background-color: #a32424; border-color: #ff5252; color: #ffffff; }
            QPushButton#RefreshButton { background-color: #007b83; border-color: #4dd0e1; color: #ffffff; }
            QPushButton#RunButton { background-color: #ffc107; border-color: #ffe082; color: #202020; }
            QPushButton#RunButton:hover { background-color: #ffd54f; color: #111111; }
            QPushButton#RunButton:pressed { background-color: #ffb300; color: #111111; }
            QPushButton#StopButton { background-color: #e86d1f; border-color: #ffb074; color: #111111; }
            QPushButton#StopButton:hover { background-color: #ff8a3d; color: #111111; }
            QPushButton#EmergencyStopButton { background-color: #b00020; border-color: #ff5252; color: #ffffff; }
            QPushButton#EmergencyStopButton:hover { background-color: #d50000; color: #ffffff; }
            QPushButton#AddProtocolButton { background-color: #8e44ad; border-color: #b86ad6; color: #ffffff; }
            QTabWidget::pane {
                border: 1px solid #555555; border-radius: 5px; background-color: #313335; top: -1px;
            }
            QTabBar::tab {
                background-color: #3c3f41; color: #f0f0f0; border: 1px solid #555555;
                border-top-left-radius: 5px; border-top-right-radius: 5px;
                padding: 7px 14px; margin-right: 2px; font-weight: bold;
            }
            QTabBar::tab:selected { background-color: #4a69bd; color: #ffffff; border-color: #8aa6ff; }
            QTabBar::tab:hover { background-color: #4b4f52; color: #ffffff; }
            QTabBar::tab:disabled { background-color: #3f3f3f; color: #b8b8b8; }
            QTextEdit, QTableWidget, QListWidget {
                border: 1px solid #555555; border-radius: 5px; background-color: #2b2b2b;
                color: #e0e0e0; selection-background-color: #4a90e2; selection-color: white;
            }
            QHeaderView::section {
                background-color: #414547; color: white; padding: 5px; border: 1px solid #555555;
            }
            QProgressBar {
                border: 1px solid #555555; border-radius: 5px; text-align: center;
                background-color: #2b2b2b; color: white; min-height: 20px;
            }
            QProgressBar::chunk { background-color: #4a90e2; border-radius: 4px; }
            QMessageBox QLabel { color: black; font-size: 10pt; font-weight: normal; }
            QMessageBox QPushButton {
                color: black; background-color: #cccccc; border: 1px solid #aaaaaa;
                border-radius: 4px; padding: 6px 12px; font-size: 10pt;
                font-weight: bold; min-width: 80px;
            }
            """
        )

    def _connect_signals(self):
        self.refresh_button.clicked.connect(self.populate_ports)
        self.connect_button.toggled.connect(self.toggle_connection)
        self.run_sequence_button.clicked.connect(lambda: self.run_sequence(dry_run=False))
        self.stop_sequence_button.clicked.connect(self.stop_sequence)
        self.resume_sequence_button.clicked.connect(self.resume_sequence)
        self.emergency_stop_button.clicked.connect(self.emergency_stop)

        self.add_protocol_button.clicked.connect(self.add_stainer_protocol_step)
        self.renew_selected_step_button.clicked.connect(self.renew_selected_step)
        self.remove_selected_step_button.clicked.connect(self.remove_selected_step)
        self.remove_last_step_button.clicked.connect(self.remove_last_step)
        self.clear_sequence_button.clicked.connect(self.clear_sequence)
        self.save_sequence_button.clicked.connect(self.save_sequence)
        self.load_sequence_button.clicked.connect(self.load_sequence)
        self.dry_run_button.clicked.connect(lambda: self.run_sequence(dry_run=True))
        self.proto_start_time_button.clicked.connect(self._choose_start_time)

        self.manual_set_channel_button.clicked.connect(lambda: self.send_manual_command(f"CH:{self._combo_channel_id(self.manual_channel_combo)}\n"))
        self.manual_set_volume_button.clicked.connect(lambda: self.send_manual_command(f"VOL:{int(round(self.manual_volume_spinbox.value()))}\n"))
        self.manual_set_temp_button.clicked.connect(self.send_manual_temperature)
        self.manual_set_time_button.clicked.connect(lambda: self.send_manual_command(f"TIME:{self.manual_time_spinbox.value()}\n"))
        self.manual_status_button.clicked.connect(lambda: self.query_device("STATUS?\n", target="manual"))
        self.manual_hw_button.clicked.connect(lambda: self.query_device("HW?\n", target="manual"))
        self.manual_fw_button.clicked.connect(lambda: self.query_device("FW?\n", target="manual"))
        self.manual_raw_button.clicked.connect(lambda: self.query_device("RAW?\n", target="manual"))
        self.manual_stop_button.clicked.connect(self.emergency_stop)
        self.system_clean_button.clicked.connect(self.start_system_clean)
        self.system_prime_button.clicked.connect(self.start_system_prime)
        self.chamber_drain_button.clicked.connect(self.start_chamber_drain)
        self.return_home_button.clicked.connect(self.start_return_home)

        self.query_hw_button.clicked.connect(lambda: self.query_device("HW?\n", target="hardware"))
        self.query_status_button.clicked.connect(lambda: self.query_device("STATUS?\n", target="hardware"))
        self.query_fw_button.clicked.connect(lambda: self.query_device("FW?\n", target="hardware"))
        self.query_ping_button.clicked.connect(lambda: self.query_device("PING\n", target="hardware"))
        self.query_mem_button.clicked.connect(lambda: self.query_device("MEM?\n", target="hardware"))
        self.query_err_button.clicked.connect(lambda: self.query_device("ERR?\n", target="hardware"))
        self.query_warn_button.clicked.connect(lambda: self.query_device("WARN?\n", target="hardware"))
        self.query_boot_button.clicked.connect(lambda: self.query_device("BOOT?\n", target="hardware"))
        self.query_reset_reason_button.clicked.connect(lambda: self.query_device("RESET_REASON?\n", target="hardware"))
        self.query_cap_button.clicked.connect(lambda: self.query_device("CAP?\n", target="hardware"))
        self.query_prim_button.clicked.connect(lambda: self.query_device("PRIM?\n", target="hardware"))
        self.query_link_button.clicked.connect(lambda: self.query_device("LINK?\n", target="hardware"))
        self.query_cal_button.clicked.connect(lambda: self.query_device("CAL?\n", target="hardware"))
        self.clear_err_button.clicked.connect(lambda: self.query_device("CLEAR_ERR\n", target="hardware"))
        self.reset_firmware_state_button.clicked.connect(lambda: self.query_device("RESET\n", target="hardware"))
        self.open_log_folder_button.clicked.connect(lambda: self.show_info(f"Current log path:\n{self.session_log_path}"))

        for edit in self.channel_name_edits.values():
            edit.editingFinished.connect(self._on_channel_names_changed)

    # ---------------- Settings ----------------
    def _create_session_log_path(self) -> str:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        return str(LOG_DIR / f"StainPilot_Run_{stamp}.log")

    def _save_settings(self):
        settings = {
            "app": APP_NAME,
            "version": APP_VERSION,
            "channel_names": {ch_id: edit.text().strip() for ch_id, edit in self.channel_name_edits.items()},
            "sequence_builder_defaults": {
                "sample_ch_text": self.proto_sample_combo.currentText(),
                "reagent_ch_text": self.proto_reagent_combo.currentText(),
                "waste_ch_text": self.proto_waste_combo.currentText(),
                "air_ch_text": self.proto_air_combo.currentText(),
                "reagent_vol": self.proto_reagent_vol_spinbox.value(),
                "incubation_min": self.proto_incubation_spinbox.value(),
                "shake_freq": self.proto_shake_spinbox.value(),
                "temperature": self._builder_temperature_value(),
                "pause_for_confirmation": self.proto_pause_confirmation_checkbox.isChecked(),
            },
        }
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
            with open(temporary_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=4)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary_path, CONFIG_PATH)
        except Exception as exc:
            self.log_message(f"ERROR: could not save settings to {CONFIG_PATH}: {exc}")

    def _load_settings(self):
        path_to_load = None
        launch_dir = Path.cwd().resolve()
        candidates = [CONFIG_PATH, LEGACY_CONFIG_PATH]
        for launch_candidate in (
            launch_dir / CONFIG_FILENAME,
            launch_dir / LEGACY_CONFIG_FILENAME,
        ):
            if launch_candidate not in candidates:
                candidates.append(launch_candidate)
        for candidate in candidates:
            if candidate.exists():
                path_to_load = candidate
                break

        if not path_to_load:
            self.log_message("No configuration file found; using defaults.")
            return

        try:
            with open(path_to_load, "r", encoding="utf-8") as f:
                settings = json.load(f)
            loaded_names = settings.get("channel_names", {})
            if isinstance(loaded_names, dict):
                for ch_id, edit in self.channel_name_edits.items():
                    if ch_id in loaded_names:
                        loaded_name = str(loaded_names[ch_id]).strip()
                        # Migrate the former maintenance role name without changing custom names.
                        edit.setText("Washing Buffer" if loaded_name.casefold() == "wash" else loaded_name)
                self.log_message(f"Loaded channel names from {path_to_load}.")
            defaults = settings.get("sequence_builder_defaults")
            if settings.get("start_workflow_at"):
                self.log_message("Legacy saved workflow start time was ignored; scheduled starts are session-only.")
            if isinstance(defaults, dict):
                self._loaded_builder_defaults = defaults
        except Exception as exc:
            self.log_message(f"ERROR: failed to load settings from {path_to_load}: {exc}")

    def _apply_loaded_builder_defaults(self):
        if not self._loaded_builder_defaults:
            return
        defaults = self._loaded_builder_defaults
        combo_map = {
            "sample_ch_text": self.proto_sample_combo,
            "reagent_ch_text": self.proto_reagent_combo,
            "waste_ch_text": self.proto_waste_combo,
            "air_ch_text": self.proto_air_combo,
        }
        for key, combo in combo_map.items():
            text = defaults.get(key)
            if text is not None:
                idx = combo.findText(str(text))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
        spin_map = {
            "reagent_vol": self.proto_reagent_vol_spinbox,
            "incubation_min": self.proto_incubation_spinbox,
        }
        for key, spin in spin_map.items():
            if key in defaults:
                try:
                    spin.setValue(float(defaults[key]))
                except Exception:
                    pass
        if "temperature" in defaults:
            try:
                temperature = protocol_temperature(defaults["temperature"])
                self.proto_temp_spinbox.setValue(RT_SPINBOX_VALUE if temperature is None else temperature)
            except (ValueError, TypeError):
                self.log_message("Invalid saved builder temperature; keeping RT.")
        self.proto_pause_confirmation_checkbox.setChecked(bool(defaults.get("pause_for_confirmation", False)))
        self._loaded_builder_defaults = None

    # ---------------- Channel / sequence helpers ----------------
    def _on_channel_names_changed(self):
        self._populate_protocol_combos()
        self._refresh_sequence_table()
        self._update_sequence_summary()
        self._save_settings()

    def _populate_protocol_combos(self):
        combos = [
            self.proto_sample_combo,
            self.proto_reagent_combo,
            self.proto_waste_combo,
            self.proto_air_combo,
            self.manual_channel_combo,
        ]
        current_channel_ids = {
            combo: self._combo_channel_id(combo) if combo.currentText() else ""
            for combo in combos
        }
        items = []
        for ch_id in self.channel_ids:
            name = self.channel_name_edits[ch_id].text().strip() or DEFAULT_CHANNEL_NAMES.get(ch_id, f"Channel {ch_id}")
            items.append(f"{ch_id}: {name}")
        for combo in combos:
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(items)
            current_channel_id = current_channel_ids.get(combo, "")
            idx = next(
                (item_index for item_index in range(combo.count())
                 if combo.itemText(item_index).startswith(f"{current_channel_id}:")),
                -1,
            )
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)

    def _apply_link_channel(self, channel_id: str):
        if channel_id not in self.channel_name_edits or not channel_id.startswith("1-"):
            self._link_query_received = False
            self.log_message(f"ERROR: invalid firmware link-channel response: LINK:{channel_id}")
            return

        if self.link_channel_id and self.link_channel_id != channel_id:
            previous_edit = self.channel_name_edits.get(self.link_channel_id)
            if previous_edit is not None:
                previous_edit.setReadOnly(False)
                previous_edit.setToolTip("")

        self.link_channel_id = channel_id
        self._link_query_received = True
        link_edit = self.channel_name_edits[channel_id]
        link_edit.setText("Channel Link")
        link_edit.setReadOnly(True)
        link_edit.setToolTip("This name is locked because the firmware reports this valve-1 channel as the hardware link.")
        self._populate_protocol_combos()
        self._refresh_sequence_table()
        self._update_sequence_summary()
        self._save_settings()
        self.log_message(f"Firmware link channel set to {channel_id}; its channel name is locked as Channel Link.")

    @staticmethod
    def _combo_channel_id(combo: QComboBox) -> str:
        return combo.currentText().split(":", 1)[0].strip()

    def _choose_start_time(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Set Scheduled Workflow Start")
        dialog.setMinimumWidth(520)
        dialog.setStyleSheet(
            "QDialog { background-color: #f4f4f4; }"
            "QDialog QLabel { color: #111111; background: transparent; }"
            "QSpinBox, QSpinBox QLineEdit { color: #111111; background-color: #ffffff; "
            "selection-color: #ffffff; selection-background-color: #2f6fbd; }"
            "QSpinBox { border: 1px solid #b8b8b8; padding: 5px; padding-right: 32px; }"
            "QSpinBox::up-button, QSpinBox::down-button { background-color: #dddddd; }"
        )
        layout = QVBoxLayout(dialog)
        note = QLabel(
            "Choose when the complete workflow should START. Click Run before this time; "
            "StainPilot will remain in Scheduled status without sending protocol commands, then start automatically."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        now = datetime.datetime.now()
        initial = self.protocol_start_datetime or (now + datetime.timedelta(minutes=1))
        layout.addWidget(QLabel(f"Year: {initial.year} · Local time · Hour: 0–23 (24-hour clock)"))
        fields = {}
        field_layout = QGridLayout()
        for column, (name, minimum, maximum, value) in enumerate([
            ("Month", 1, 12, initial.month), ("Day", 1, 31, initial.day),
            ("Hour", 0, 23, initial.hour), ("Minute", 0, 59, initial.minute),
        ]):
            editor = VisibleSpinBox(dialog)
            editor.setRange(minimum, maximum)
            editor.setValue(value)
            editor.setMinimumWidth(100)
            editor.setKeyboardTracking(False)
            field_layout.addWidget(QLabel(name), 0, column)
            field_layout.addWidget(editor, 1, column)
            fields[name] = editor
        layout.addLayout(field_layout)

        def submit():
            for field in fields.values():
                field.interpretText()
            try:
                target = datetime.datetime(initial.year, fields["Month"].value(), fields["Day"].value(),
                                           fields["Hour"].value(), fields["Minute"].value())
            except ValueError:
                QMessageBox.warning(dialog, "Invalid date", "That month/day combination is not valid.")
                return
            if target <= datetime.datetime.now():
                QMessageBox.warning(dialog, "Start time is in the past",
                                    "Enter a start time later than the current local time.")
                return
            self.protocol_start_datetime = target
            dialog.accept()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(submit)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.proto_start_time_button.setText(self.protocol_start_datetime.strftime("Start: %Y-%m-%d %H:%M"))
            self._save_settings()
            self._update_sequence_summary()


    def _builder_temperature_value(self):
        value = self.proto_temp_spinbox.value()
        return ROOM_TEMPERATURE if value == RT_SPINBOX_VALUE else protocol_temperature(value)

    def _build_stainer_protocol_step(self, finish_time_override=None) -> Dict[str, Any]:
        sample_ch = self._combo_channel_id(self.proto_sample_combo)
        reagent_ch = self._combo_channel_id(self.proto_reagent_combo)
        waste_ch = self._combo_channel_id(self.proto_waste_combo)
        air_ch = self._combo_channel_id(self.proto_air_combo)
        channels = {sample_ch, reagent_ch, waste_ch, air_ch}
        if len(channels) < 4:
            raise ValueError("Sample, Reagent, Waste, and Air channels must be distinct.")
        if sample_ch == self.link_channel_id:
            raise ValueError("Sample Chamber cannot use Channel Link.")
        reagent_vol = int(round(self.proto_reagent_vol_spinbox.value()))
        if reagent_vol > 0 and self.device_capacity_ul is not None:
            split_reagent_delivery_volumes(reagent_vol, self.device_capacity_ul)
        incubation_sec = int(round(self.proto_incubation_spinbox.value() * 60))
        return {
                "type": "stainer_protocol",
                "sample_ch_id": sample_ch,
                "reagent_ch_id": reagent_ch,
                "waste_ch_id": waste_ch,
                "air_ch_id": air_ch,
                "reagent_vol": reagent_vol,
                "incubation": incubation_sec,
                "shaking_freq": 0,
                "temperature": self._builder_temperature_value(),
                "pause_for_confirmation": self.proto_pause_confirmation_checkbox.isChecked(),
                "sample_ch_name": self.channel_name_edits[sample_ch].text().strip() or f"Channel {sample_ch}",
                "reagent_ch_name": self.channel_name_edits[reagent_ch].text().strip() or f"Channel {reagent_ch}",
        }

    def add_stainer_protocol_step(self):
        try:
            step = self._build_stainer_protocol_step()
        except Exception as exc:
            self.show_error(f"Invalid protocol settings: {exc}")
            return
        self.sequence.append(step)
        self._refresh_sequence_table()
        self._update_sequence_summary()
        self._update_ui_state()
        self.log_message(f"Added step {len(self.sequence)}: {self._format_step_log(step)}")

    def renew_selected_step(self):
        rows = sorted({idx.row() for idx in self.sequence_table.selectedIndexes()})
        if len(rows) != 1:
            self.show_error("Select exactly one sequence row to renew.")
            return
        row = rows[0]
        if not 0 <= row < len(self.sequence):
            self.show_error("The selected sequence row is invalid.")
            return
        try:
            step = self._build_stainer_protocol_step()
        except Exception as exc:
            self.show_error(f"Invalid protocol settings: {exc}")
            return
        self.sequence[row] = step
        self._refresh_sequence_table()
        self.sequence_table.selectRow(row)
        self._update_sequence_summary()
        self._update_ui_state()
        self.log_message(f"Renewed step {row + 1}: {self._format_step_log(step)}")

    def _format_step_log(self, step: Dict[str, Any]) -> str:
        inc_min = float(step.get("incubation", 0)) / 60.0
        sample_name = step.get("sample_ch_name", f"Ch {step.get('sample_ch_id', '?')}")
        reagent_name = step.get("reagent_ch_name", f"Ch {step.get('reagent_ch_id', '?')}")
        handling_options = []
        if step.get("pause_for_confirmation", False):
            handling_options.append("user checkpoint")
        handling_text = ", ".join(handling_options) if handling_options else "standard handling"
        return (
            f"Sample={sample_name}, Reagent={reagent_name}, Vol={float(step.get('reagent_vol', 0)):.0f} µL, "
            f"Incub={inc_min:.1f} min, Temp={protocol_temperature_text(step.get('temperature', ROOM_TEMPERATURE))}, {handling_text}"
        )

    def _refresh_sequence_table(self):
        # Keep runtime status through display/channel-name refreshes. Replaced or
        # newly loaded step objects start Pending; deleted rows lose their status.
        self._step_statuses = {id(step): self._step_statuses.get(id(step), "Pending")
                               for step in self.sequence}
        self.sequence_table.setRowCount(len(self.sequence))
        for row, step in enumerate(self.sequence):
            inc_min = float(step.get("incubation", 0)) / 60.0
            incubation_text = f"{inc_min:.1f} min"
            sample = step.get("sample_ch_name", step.get("sample_ch_id", ""))
            reagent = step.get("reagent_ch_name", step.get("reagent_ch_id", ""))
            handling = []
            if step.get("pause_for_confirmation", False):
                handling.append("Pause")
            vals = [
                str(sample),
                str(reagent),
                f"{float(step.get('reagent_vol', 0)):.0f} µL",
                incubation_text,
                protocol_temperature_text(step.get("temperature", ROOM_TEMPERATURE)),
                "; ".join(handling) if handling else "Standard",
                self._step_statuses[id(step)],
            ]
            for col, text in enumerate(vals):
                self.sequence_table.setItem(row, col, QTableWidgetItem(text))

    def _update_sequence_summary(self):
        if not self.sequence:
            self.sequence_summary_text.setPlainText("No sequence has been added yet.")
            self.protocol_estimate_label.setText(
                "Estimated duration: --\nEstimated finish: --\n"
                "Washing Buffer usage: --\nWaste generated: --"
            )
            return
        now = datetime.datetime.now()
        planning_time = self.protocol_start_datetime if self.protocol_start_datetime and self.protocol_start_datetime > now else now
        total_sec = int(sum(float(step.get("incubation", 0)) for step in self.sequence))
        estimated_total_sec = estimate_sequence_duration_seconds(
            self.sequence,
            self.device_capacity_ul,
            self.device_priming_volume_ul,
            initial_volume_ul=self.known_motion.volume,
            initial_channels=self.known_motion.channels,
            link_channel_id=self.link_channel_id,
        )
        estimated_machine_sec = max(0, estimated_total_sec - total_sec)
        lines = [
            f"Sequence steps: {len(self.sequence)}",
            f"Estimated incubation time: {format_seconds(total_sec)}",
            f"Estimated machine work and cooldown allowance: {format_seconds(estimated_machine_sec)}",
            f"Estimated total duration: {format_seconds(estimated_total_sec)} (user pauses excluded)",
        ]
        if planning_time > now:
            lines.append(f"Scheduled workflow start: {planning_time:%Y-%m-%d %I:%M %p}")
        estimated_finish = planning_time + datetime.timedelta(seconds=estimated_total_sec)
        washing_buffer_ml, waste_ml = estimate_protocol_fluid_usage_ml(
            self.sequence,
            self.device_capacity_ul,
            self._channel_id_named("Washing Buffer"),
        )
        pause_note = " (user pauses excluded)" if any(step.get("pause_for_confirmation") for step in self.sequence) else ""
        self.protocol_estimate_label.setText(
            f"Estimated duration: {format_seconds(estimated_total_sec)}{pause_note}\n"
            f"Estimated finish: {estimated_finish:%Y-%m-%d %H:%M}\n"
            f"Washing Buffer usage: {washing_buffer_ml:.3f} mL\n"
            f"Waste generated: {waste_ml:.3f} mL"
        )
        lines.append("")
        for i, step in enumerate(self.sequence, start=1):
            lines.append(f"{i}. {self._format_step_log(step)}")
        self.sequence_summary_text.setPlainText("\n".join(lines))

    def remove_selected_step(self):
        rows = sorted({idx.row() for idx in self.sequence_table.selectedIndexes()}, reverse=True)
        if not rows:
            self.show_error("Select a sequence row first.")
            return
        for row in rows:
            if 0 <= row < len(self.sequence):
                removed = self.sequence.pop(row)
                self.log_message(f"Removed step {row + 1}: {self._format_step_log(removed)}")
        self._refresh_sequence_table()
        self._update_sequence_summary()
        self._update_ui_state()

    def remove_last_step(self):
        if not self.sequence:
            self.log_message("Sequence is already empty.")
            return
        removed = self.sequence.pop()
        self.log_message(f"Removed last step: {self._format_step_log(removed)}")
        self._refresh_sequence_table()
        self._update_sequence_summary()
        self._update_ui_state()

    def clear_sequence(self):
        if not self.sequence:
            return
        reply = QMessageBox.question(self, "Clear Sequence", "Clear all sequence steps?")
        if reply == QMessageBox.StandardButton.Yes:
            self.sequence.clear()
            self._refresh_sequence_table()
            self._update_sequence_summary()
            self._update_ui_state()
            self.log_message("Sequence cleared.")

    def save_sequence(self):
        if not self.sequence:
            self.show_error("Sequence is empty. Nothing to save.")
            return
        now = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        default_name = f"StainPilot_sequence_{now}.json"
        file_name, _ = QFileDialog.getSaveFileName(self, "Save Sequence", default_name, "JSON Files (*.json);;All Files (*)")
        if not file_name:
            return
        data = {
            "app": APP_NAME,
            "version": APP_VERSION,
            "created_at": current_timestamp(),
            "link_channel_id_at_save": self.link_channel_id,
            "channel_names": {ch: edit.text().strip() for ch, edit in self.channel_name_edits.items()},
            "constants": {
                "air_gap_ul": AIR_GAP_UL,
                "second_air_gap_ul": SECOND_AIR_GAP_UL,
                "max_reagent_delivery_runs": MAX_REAGENT_DELIVERY_RUNS,
                "sample_withdraw_reserve_ul": SAMPLE_WITHDRAW_RESERVE_UL,
                "hardware_capacity_ul_at_save": self.device_capacity_ul,
                "priming_volume_ul_at_save": self.device_priming_volume_ul,
            },
            "sequence": self.sequence,
        }
        try:
            with open(file_name, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4)
            self.log_message(f"Sequence saved to {file_name}")
        except Exception as exc:
            self.show_error(f"Failed to save sequence: {exc}")

    def load_sequence(self):
        if self.is_sequence_running:
            self.show_error("Cannot load a sequence while running.")
            return
        file_name, _ = QFileDialog.getOpenFileName(self, "Load Sequence", "", "JSON Files (*.json);;All Files (*)")
        if not file_name:
            return
        try:
            with open(file_name, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                loaded_sequence = data  # legacy format
                loaded_names = None
            elif isinstance(data, dict) and isinstance(data.get("sequence"), list):
                loaded_sequence = data["sequence"]
                loaded_names = data.get("channel_names")
                self._warn_if_protocol_link_mismatch(data)
            else:
                raise ValueError("Unsupported sequence file format.")
            self._validate_loaded_sequence(loaded_sequence)
            self._set_loaded_protocol_hardware_metadata(data if isinstance(data, dict) else {})
            if isinstance(loaded_names, dict):
                for ch, name in loaded_names.items():
                    if ch in self.channel_name_edits and ch != self.link_channel_id:
                        self.channel_name_edits[ch].setText(str(name))
                if self.link_channel_id:
                    self._apply_link_channel(self.link_channel_id)
                self._populate_protocol_combos()
            self.sequence = loaded_sequence
            if isinstance(data, dict) and data.get("start_workflow_at"):
                self.log_message("Legacy saved workflow start time was ignored; scheduling is not loaded with protocols.")
            self.protocol_start_datetime = None
            self.proto_start_time_button.setText("Set Start Time…")
            self._refresh_sequence_table()
            self._update_sequence_summary()
            self._update_ui_state()
            self._warn_if_protocol_hardware_mismatch()
            self.log_message(f"Sequence loaded from {file_name}")
        except Exception as exc:
            self.show_error(f"Failed to load sequence: {exc}")

    def _saved_protocol_link_channel(self, data: Dict[str, Any]) -> Optional[str]:
        saved_link = str(data.get("link_channel_id_at_save") or "").strip()
        if saved_link in self.channel_ids:
            return saved_link
        saved_names = data.get("channel_names")
        if isinstance(saved_names, dict):
            for channel_id, channel_name in saved_names.items():
                if (
                    channel_id in self.channel_ids
                    and str(channel_name).strip().casefold() == "channel link"
                ):
                    return channel_id
        return None

    def _warn_if_protocol_link_mismatch(self, data: Dict[str, Any]) -> bool:
        saved_link = self._saved_protocol_link_channel(data)
        current_link = self.link_channel_id
        if not saved_link or not current_link or saved_link == current_link:
            return False
        message = (
            f"This protocol was saved with Channel Link on {saved_link}, but the "
            f"connected firmware reports Channel Link on {current_link}.\n\n"
            "The protocol will load, but verify the physical tubing and channel "
            "assignments before running it."
        )
        QMessageBox.warning(self, "Channel Link Mismatch", message)
        self.log_message(f"WARNING: protocol link channel {saved_link} differs from firmware link channel {current_link}.")
        return True

    @staticmethod
    def _protocol_calibration_value(data: Dict[str, Any], key: str, allow_zero: bool) -> Optional[int]:
        constants = data.get("constants")
        if not isinstance(constants, dict):
            return None
        value = constants.get(key)
        try:
            parsed = int(round(float(value)))
        except (TypeError, ValueError):
            return None
        if parsed < 0 or (parsed == 0 and not allow_zero):
            return None
        return parsed

    def _set_loaded_protocol_hardware_metadata(self, data: Dict[str, Any]):
        self._loaded_protocol_capacity_ul = self._protocol_calibration_value(
            data, "hardware_capacity_ul_at_save", allow_zero=False)
        self._loaded_protocol_priming_volume_ul = self._protocol_calibration_value(
            data, "priming_volume_ul_at_save", allow_zero=True)
        self._protocol_hardware_mismatch_warned.clear()

    def _warn_if_protocol_hardware_mismatch(self) -> bool:
        checks = (
            ("CAP", self._loaded_protocol_capacity_ul, self.device_capacity_ul),
            ("PRIM", self._loaded_protocol_priming_volume_ul, self.device_priming_volume_ul),
        )
        new_mismatches = []
        for name, saved_value, current_value in checks:
            if saved_value is None or current_value is None:
                continue
            if saved_value == current_value:
                self._protocol_hardware_mismatch_warned.discard(name)
            elif name not in self._protocol_hardware_mismatch_warned:
                self._protocol_hardware_mismatch_warned.add(name)
                new_mismatches.append(
                    f"{name}: protocol saved {saved_value} µL; connected firmware reports {current_value} µL."
                )
        if not new_mismatches:
            return False
        message = (
            "The loaded protocol was saved with different firmware calibration values:\n\n"
            + "\n".join(new_mismatches)
            + "\n\nThe protocol will remain loaded, but verify the syringe and priming calibration before running."
        )
        QMessageBox.warning(self, "Protocol Hardware Mismatch", message)
        for mismatch in new_mismatches:
            self.log_message(f"WARNING: {mismatch}")
        return True

    def _validate_loaded_sequence(self, sequence: List[Dict[str, Any]]):
        required = {
            "type", "sample_ch_id", "reagent_ch_id", "waste_ch_id", "air_ch_id",
            "reagent_vol", "incubation", "shaking_freq", "temperature",
        }
        for i, step in enumerate(sequence):
            if not isinstance(step, dict):
                raise ValueError(f"Step {i + 1} is not a dictionary.")
            missing = required - set(step.keys())
            if missing:
                raise ValueError(f"Step {i + 1} is missing keys: {missing}")
            if step.get("type") != "stainer_protocol":
                raise ValueError(f"Step {i + 1} has unsupported type: {step.get('type')}")
            temperature = protocol_temperature(step["temperature"])
            step["temperature"] = ROOM_TEMPERATURE if temperature is None else temperature
            step.setdefault("sample_ch_name", f"Ch {step['sample_ch_id']}")
            # Migrate older multi-chamber rows to their first saved chamber.
            legacy_chambers = step.get("sample_ch_ids")
            if isinstance(legacy_chambers, list) and legacy_chambers:
                step["sample_ch_id"] = str(legacy_chambers[0])
            step.pop("sample_ch_ids", None)
            step.pop("sample_ch_names", None)
            if step["sample_ch_id"] not in self.channel_ids:
                raise ValueError(f"Step {i + 1} has an invalid sample channel.")
            if step["sample_ch_id"] in {step['reagent_ch_id'], step['waste_ch_id'], step['air_ch_id'], self.link_channel_id}:
                raise ValueError(f"Step {i + 1} has overlapping sample and reagent/waste/air/link channels.")
            step.setdefault("reagent_ch_name", f"Ch {step['reagent_ch_id']}")
            step.pop("skip_withdrawal", None)
            step.pop("prime_reagent", None)
            step.pop("return_chamber_liquid", None)
            step.setdefault("pause_for_confirmation", False)
            step.pop("finish_workflow_at", None)

    def _channel_id_named(self, expected_name: str) -> Optional[str]:
        wanted = expected_name.strip().casefold()
        for channel_id, edit in self.channel_name_edits.items():
            if edit.text().strip().casefold() == wanted:
                return channel_id
        return None

    def _build_system_clean_operations(self) -> List[Dict[str, Any]]:
        if self.device_capacity_ul is None or self.device_capacity_ul <= SYSTEM_CLEAN_AIR_UL:
            raise ValueError(
                f"System Clean requires valid CAP feedback greater than {SYSTEM_CLEAN_AIR_UL} µL."
            )
        clean_wash_ul = min(
            SYSTEM_CLEAN_WASH_UL,
            self.device_capacity_ul - SYSTEM_CLEAN_AIR_UL,
        )
        clean_loaded_ul = clean_wash_ul + SYSTEM_CLEAN_AIR_UL
        wash = self._channel_id_named("Washing Buffer")
        air = self._channel_id_named("Air")
        link = self.link_channel_id or self._channel_id_named("Channel Link")
        if not wash or not air or not link:
            raise ValueError("System Clean requires channels named Washing Buffer and Air plus a valid Channel Link.")
        targets = [channel for channel in self.channel_ids if channel not in {wash, air, link}]
        waste = self._channel_id_named("Waste")
        if not waste:
            raise ValueError("System Clean requires a channel named Waste to initialize the syringe safely.")
        operations: List[Dict[str, Any]] = [
            {"desc": "Select waste for syringe initialization", "cmd": f"CH:{waste}\n", "expect": f"CH:{waste}"},
            {"desc": "Initialize syringe at minimum volume", "cmd": "VOL:0\n", "expect": "VOL:0"},
        ]
        for target in targets:
            target_name = self.channel_name_edits[target].text().strip() or target
            operations.extend([
                {"desc": f"Select Washing Buffer for {target_name}", "cmd": f"CH:{wash}\n", "expect": f"CH:{wash}"},
                {"desc": f"Pull {clean_wash_ul} µL Washing Buffer", "cmd": f"VOL:{clean_wash_ul}\n", "expect": f"VOL:{clean_wash_ul}"},
                {"desc": f"Select Air for {target_name}", "cmd": f"CH:{air}\n", "expect": f"CH:{air}"},
                {"desc": f"Pull additional {SYSTEM_CLEAN_AIR_UL} µL Air", "cmd": f"VOL:{clean_loaded_ul}\n", "expect": f"VOL:{clean_loaded_ul}"},
                {"desc": f"Select {target_name}", "cmd": f"CH:{target}\n", "expect": f"CH:{target}"},
                {"desc": f"Flush {target_name}", "cmd": "VOL:0\n", "expect": "VOL:0"},
            ])
        return operations

    def _build_chamber_drain_operations(self) -> List[Dict[str, Any]]:
        sample = self._combo_channel_id(self.proto_sample_combo)
        waste = self._channel_id_named("Waste")
        if not sample or not waste:
            raise ValueError("Chamber Drain requires channels named Sample Chamber and Waste.")
        if self.device_capacity_ul is None or self.device_capacity_ul <= 0:
            raise ValueError("Syringe capacity is unknown. Wait for a valid CAP:<microliters> response.")
        cap = self.device_capacity_ul
        if sample in {waste, self.link_channel_id}:
            raise ValueError("Sample Chamber cannot be Waste or Channel Link.")
        return [
            {"desc": "Select sample chamber", "cmd": f"CH:{sample}\n", "expect": f"CH:{sample}"},
            {"desc": f"Withdraw chamber to CAP:{cap}", "cmd": f"VOL:{cap}\n", "expect": f"VOL:{cap}"},
            {"desc": "Select waste", "cmd": f"CH:{waste}\n", "expect": f"CH:{waste}"},
            {"desc": "Discharge chamber liquid to waste", "cmd": "VOL:0\n", "expect": "VOL:0"},
        ]

    def _build_system_prime_operations(self) -> List[Dict[str, Any]]:
        sample = self._combo_channel_id(self.proto_sample_combo)
        waste = self._channel_id_named("Waste")
        air = self._channel_id_named("Air")
        link = self.link_channel_id or self._channel_id_named("Channel Link")
        if not sample or not waste or not air or not link:
            raise ValueError(
                "System Prime requires the selected Sample Ch, channels named Waste and Air, and a valid Channel Link.")
        if self.device_capacity_ul is None or self.device_capacity_ul <= 0:
            raise ValueError("Syringe capacity is unknown. Wait for CAP feedback.")
        if self.device_priming_volume_ul is None or self.device_priming_volume_ul < 0:
            raise ValueError("Priming volume is unknown. Wait for PRIM feedback.")
        prim = self.device_priming_volume_ul
        air_position = prim + PRIMING_AIR_EXTRA_UL
        if air_position > self.device_capacity_ul:
            raise ValueError(
                f"PRIM:{prim} plus {PRIMING_AIR_EXTRA_UL} µL air exceeds CAP:{self.device_capacity_ul}.")
        targets = [channel for channel in self.channel_ids
                   if channel not in {link, sample, waste, air}]
        operations: List[Dict[str, Any]] = [
            {"desc": "Select waste for syringe initialization", "cmd": f"CH:{waste}\n", "expect": f"CH:{waste}"},
            {"desc": "Initialize syringe at minimum volume", "cmd": "VOL:0\n", "expect": "VOL:0"},
        ]
        for target in targets:
            target_name = self.channel_name_edits[target].text().strip() or target
            operations.extend([
                {"desc": f"Select {target_name}", "cmd": f"CH:{target}\n", "expect": f"CH:{target}"},
                {"desc": f"Pull PRIM:{prim} µL from {target_name}", "cmd": f"VOL:{prim}\n", "expect": f"VOL:{prim}"},
                {"desc": f"Select Air after {target_name}", "cmd": f"CH:{air}\n", "expect": f"CH:{air}"},
                {"desc": f"Pull {PRIMING_AIR_EXTRA_UL} µL air chase", "cmd": f"VOL:{air_position}\n", "expect": f"VOL:{air_position}"},
                {"desc": "Select Waste", "cmd": f"CH:{waste}\n", "expect": f"CH:{waste}"},
                {"desc": f"Discard prime from {target_name}", "cmd": "VOL:0\n", "expect": "VOL:0"},
            ])
        return operations

    def _build_return_home_operations(self) -> List[Dict[str, Any]]:
        """Build the confirmed actuator/valve home sequence requested by the operator."""
        return [
            {"desc": "Return linear actuator to minimum volume", "cmd": "VOL:0\n", "expect": "VOL:0"},
            {"desc": f"Return valve 2 to CH:{HOME_VALVE2_CHANNEL}",
             "cmd": f"CH:{HOME_VALVE2_CHANNEL}\n", "expect": f"CH:{HOME_VALVE2_CHANNEL}"},
            {"desc": f"Return valve 1 to CH:{HOME_VALVE1_CHANNEL}",
             "cmd": f"CH:{HOME_VALVE1_CHANNEL}\n", "expect": f"CH:{HOME_VALVE1_CHANNEL}"},
        ]

    def start_system_clean(self):
        try:
            operations = self._build_system_clean_operations()
        except ValueError as exc:
            self.show_error(str(exc))
            return
        target_count = (len(operations) - 2) // 6
        clean_wash_ul = int(operations[3]["cmd"].strip().split(":", 1)[1])
        message = (
            f"System Clean will flush {target_count} channels. Each channel uses a fresh {clean_wash_ul} µL Washing Buffer "
            f"load followed by {SYSTEM_CLEAN_AIR_UL} µL Air ({target_count * clean_wash_ul} µL Washing Buffer total).\n\n"
            "Place a suitable waste-collection container at the end of EVERY tube before continuing. Start cleaning?"
        )
        if QMessageBox.question(self, "Start System Clean", message) == QMessageBox.StandardButton.Yes:
            self._start_maintenance("System Clean", operations)

    def start_system_prime(self):
        try:
            operations = self._build_system_prime_operations()
        except ValueError as exc:
            self.show_error(str(exc))
            return
        targets = (len(operations) - 2) // 6
        prim = self.device_priming_volume_ul
        message = (
            f"System Prime will prime {targets} reagent channels sequentially using PRIM:{prim} µL "
            f"plus a {PRIMING_AIR_EXTRA_UL} µL air chase for each channel.\n\n"
            "Channel Link, Sample Chamber, Waste, and Air are excluded. Start priming?"
        )
        if QMessageBox.question(self, "Start System Prime", message) == QMessageBox.StandardButton.Yes:
            self._start_maintenance("System Prime", operations)

    def start_chamber_drain(self):
        try:
            operations = self._build_chamber_drain_operations()
        except ValueError as exc:
            self.show_error(str(exc))
            return
        if QMessageBox.question(
            self,
            "Drain Sample Chamber",
            "Withdraw the Sample Chamber to the hardware maximum and discharge it to Waste?",
        ) == QMessageBox.StandardButton.Yes:
            self._start_maintenance("Chamber Drain", operations)

    def start_return_home(self):
        operations = self._build_return_home_operations()
        if QMessageBox.question(
            self,
            "Return System Home",
            "Return the linear actuator to VOL:0, valve 2 to CH:2-1, and valve 1 to CH:1-1?\n\n"
            "Moving the actuator to VOL:0 may expel any liquid currently in the syringe through the current valve route. "
            "Confirm that the connected outlet can safely receive it.",
        ) == QMessageBox.StandardButton.Yes:
            self._start_maintenance("Return Home", operations)

    def _start_maintenance(self, name: str, operations: List[Dict[str, Any]]):
        if self.is_sequence_running or self.is_maintenance_running:
            self.show_error("Another operation is already running.")
            return
        if not self.serial_port or not self.serial_port.is_open:
            self.show_error("Connect to the device before starting maintenance.")
            return
        self._stop_serial_worker()
        self.is_maintenance_running = True
        self._graceful_stop_requested = False
        self.maintenance_name = name
        self.dashboard_state.setText("Running")
        self.dashboard_current_step.setText(name)
        self.log_message(f"Starting {name} with {len(operations)} confirmed commands.")
        self.maintenance_worker = MaintenanceWorker(self.serial_port, operations)
        # Maintenance owns serial feedback separately; do not reuse pre-cleaning positions.
        self.known_motion = MotionTimeEstimate()
        self.maintenance_thread = QThread()
        self.maintenance_worker.moveToThread(self.maintenance_thread)
        self.maintenance_thread.started.connect(self.maintenance_worker.run)
        self.maintenance_worker.sub_step_started.connect(self.on_sequence_substep_started)
        self.maintenance_worker.overall_progress.connect(self.on_overall_progress)
        self.maintenance_worker.step_progress.connect(self.on_step_progress)
        self.maintenance_worker.log.connect(self.log_message)
        self.maintenance_worker.sequence_finished.connect(lambda: self._handle_maintenance_end("finished"))
        self.maintenance_worker.sequence_stopped.connect(lambda: self._handle_maintenance_end("stopped"))
        self.maintenance_worker.sequence_error.connect(self._on_maintenance_error)
        self.maintenance_worker.sequence_finished.connect(self.maintenance_thread.quit)
        self.maintenance_worker.sequence_stopped.connect(self.maintenance_thread.quit)
        self.maintenance_worker.sequence_error.connect(self.maintenance_thread.quit)
        self.maintenance_thread.finished.connect(self._on_maintenance_thread_finished)
        self._update_ui_state()
        self.maintenance_thread.start()

    @pyqtSlot(str)
    def _on_maintenance_error(self, message: str):
        self.log_message(f"{self.maintenance_name} error: {message}")
        self.show_error(f"{self.maintenance_name} Error: {message}")
        self._handle_maintenance_end("error")

    def _handle_maintenance_end(self, reason: str):
        name = self.maintenance_name or "Maintenance"
        self.is_maintenance_running = False
        self._graceful_stop_requested = False
        self.dashboard_state.setText("Finished" if reason == "finished" else "Stopped")
        self.dashboard_current_step.setText("No sequence running")
        self.log_message(f"{name} {reason}.")
        self._update_ui_state()

    @pyqtSlot()
    def _on_maintenance_thread_finished(self):
        self.maintenance_worker = None
        self.maintenance_thread = None
        if self.serial_port and self.serial_port.is_open:
            self.start_serial_worker()
        self._update_ui_state()

    # ---------------- Serial and device commands ----------------
    @pyqtSlot()
    def populate_ports(self):
        current_text = self.port_combo.currentText()
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        self.log_message(f"Scanning ports for {APP_NAME} devices...")
        valid_ports = []
        for port in sorted(serial.tools.list_ports.comports(), key=lambda p: p.device):
            temp_serial = None
            try:
                self.log_message(f"  Checking {port.device}...")
                temp_serial = serial.Serial(port=port.device, baudrate=SERIAL_BAUDRATE, timeout=1.5)
                time.sleep(0.1)
                temp_serial.reset_input_buffer()
                temp_serial.reset_output_buffer()
                temp_serial.write(DEVICE_ID_QUERY.encode("utf-8"))
                response_bytes = temp_serial.readline()
                if response_bytes:
                    response = response_bytes.decode("utf-8", errors="ignore").strip()
                    self.log_message(f"    Device reply: {response}")
                    if is_accepted_device_reply(response):
                        desc = port.description
                        if len(desc) > 60:
                            desc = desc[:57] + "..."
                        valid_ports.append(f"{port.device} - {desc}")
                else:
                    self.log_message("    No response.")
            except Exception as exc:
                self.log_message(f"    Could not query {port.device}: {exc}")
            finally:
                if temp_serial and temp_serial.is_open:
                    temp_serial.close()
        if valid_ports:
            self.port_combo.addItems(valid_ports)
            idx = self.port_combo.findText(current_text)
            self.port_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self.log_message(f"Found {len(valid_ports)} compatible device(s).")
        else:
            self.port_combo.addItem(f"No {APP_NAME} found")
            self.log_message(f"No {APP_NAME} devices found.")
        self.port_combo.blockSignals(False)
        self._update_ui_state()

    @pyqtSlot(bool)
    def toggle_connection(self, checked: bool):
        if checked:
            selected = self.port_combo.currentText()
            if not selected or selected.startswith("No ") or " - " not in selected:
                self.show_error(f"No valid {APP_NAME} port selected.")
                self.connect_button.setChecked(False)
                return
            port_name = selected.split(" - ", 1)[0].strip()
            try:
                self._stop_serial_worker()
                if self.serial_port and self.serial_port.is_open:
                    self.serial_port.close()
                self.serial_port = serial.Serial(port=port_name, baudrate=SERIAL_BAUDRATE, timeout=1)
                self._connection_generation += 1
                connection_generation = self._connection_generation
                self.device_capacity_ul = None
                self.device_priming_volume_ul = None
                self.last_fw_status = "Unknown"
                self.last_hw_status = "Not queried"
                self._link_query_received = False
                self.temperature_control_on = None
                self.dashboard_temperature.setText("Waiting...")
                self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_OFF_MS)
                self.log_message(f"Connected to {port_name}.")
                self.last_device_status = "Connected"
                self.start_serial_worker()
                QTimer.singleShot(
                    CONNECTION_QUERY_DELAY_MS,
                    lambda generation=connection_generation: self._send_initial_device_queries(generation, missing_only=False),
                )
                QTimer.singleShot(
                    CONNECTION_QUERY_DELAY_MS + CONNECTION_QUERY_RETRY_DELAY_MS,
                    lambda generation=connection_generation: self._send_initial_device_queries(generation, missing_only=True),
                )
            except Exception as exc:
                self.show_error(f"Failed to connect to {port_name}: {exc}")
                self.serial_port = None
                self.connect_button.setChecked(False)
            finally:
                self._update_ui_state()
        else:
            self.disconnect_serial()

    def disconnect_serial(self):
        self._connection_generation += 1
        if self.is_maintenance_running or self.is_sequence_running:
            self.emergency_stop()
            if self.maintenance_thread:
                self.maintenance_thread.wait(3000)
            if self.sequence_thread:
                self.sequence_thread.wait(3000)
        self._stop_serial_worker()
        if self.serial_port and self.serial_port.is_open:
            name = self.serial_port.name
            try:
                self.serial_port.close()
                self.log_message(f"Disconnected from {name}.")
            except Exception as exc:
                self.log_message(f"Error closing serial port: {exc}")
        self.serial_port = None
        self.device_capacity_ul = None
        self.device_priming_volume_ul = None
        self._link_query_received = False
        self.temperature_control_on = None
        self.dashboard_temperature.setText("--")
        self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_OFF_MS)
        self.last_device_status = "Disconnected"
        self.known_motion = MotionTimeEstimate()
        if not self.is_sequence_running:
            self.dashboard_state.setText("Idle")
        self._update_ui_state()

    def _send_initial_device_queries(self, generation: int, missing_only: bool):
        if generation != self._connection_generation:
            return
        if not self.serial_port or not self.serial_port.is_open:
            return

        queries = [
            ("FW?\n", not self.last_fw_status.startswith("FW:")),
            ("HW?\n", not self.last_hw_status.startswith("HW:")),
            ("STATUS?\n", not self.last_device_status.startswith("STATUS:")),
            ("CAP?\n", self.device_capacity_ul is None),
            ("PRIM?\n", self.device_priming_volume_ul is None),
            ("LINK?\n", not self._link_query_received),
            ("TEMP?\n", self.temperature_control_on is None),
        ]
        scheduled_index = 0
        for command, is_missing in queries:
            if missing_only and not is_missing:
                continue
            QTimer.singleShot(
                scheduled_index * CONNECTION_QUERY_SPACING_MS,
                lambda cmd=command, expected_generation=generation: self._send_initial_query_if_current(
                    expected_generation, cmd
                ),
            )
            scheduled_index += 1

    def _send_initial_query_if_current(self, generation: int, command: str):
        if generation != self._connection_generation:
            return
        if self.serial_port and self.serial_port.is_open:
            self.query_device(command, target="hardware")

    def _stop_serial_worker(self):
        if self.serial_thread and self.serial_thread.isRunning():
            if self.serial_worker:
                self.serial_worker.stop()
            self.serial_thread.quit()
            self.serial_thread.wait(1000)
        self.serial_thread = None
        self.serial_worker = None

    def start_serial_worker(self):
        if self.serial_port and self.serial_port.is_open and not (self.serial_thread and self.serial_thread.isRunning()):
            self.serial_worker = SerialWorker(self.serial_port)
            self.serial_thread = QThread()
            self.serial_worker.moveToThread(self.serial_thread)
            self.serial_worker.data_received.connect(self.handle_received_data)
            self.serial_worker.error_occurred.connect(self.handle_serial_error)
            self.serial_worker.finished.connect(self.on_serial_worker_finished)
            self.serial_thread.started.connect(self.serial_worker.run)
            self.serial_thread.finished.connect(self.serial_worker.deleteLater)
            self.serial_thread.finished.connect(self.serial_thread.deleteLater)
            self.serial_thread.start()

    @pyqtSlot(str)
    def handle_received_data(self, data: str):
        self.log_message(f"Received: {data}")
        self._append_manual_response(f"Received: {data}")
        self._append_hardware_response(f"Received: {data}")
        self._parse_status_line(data)

    @pyqtSlot(str)
    def handle_serial_error(self, error_message: str):
        if not self.is_sequence_running:
            self.show_error(error_message)
            self.disconnect_serial()

    @pyqtSlot()
    def on_serial_worker_finished(self):
        self.log_message("Idle serial reader stopped.")
        self.serial_thread = None
        self.serial_worker = None

    def send_manual_command(self, command: str):
        if self.is_sequence_running or self.is_maintenance_running:
            self.log_message("Manual command blocked while a sequence or maintenance operation owns the serial port.")
            return
        if not self.serial_port or not self.serial_port.is_open:
            self.show_error("Connect to the device before sending manual commands.")
            return
        self.send_command(command)
        self._append_manual_response(f"Sent: {command.strip()}")

    def send_manual_temperature(self):
        self.temperature_control_on = True
        self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_ON_MS)
        self.send_manual_command(f"TEMP:{self.manual_temp_spinbox.value():.1f}\n")
        QTimer.singleShot(1000, self._poll_temperature)

    def _poll_temperature(self):
        if self.is_sequence_running or self.is_maintenance_running or not self.serial_port or not self.serial_port.is_open:
            return
        command = b"TEMP?\n" if self.temperature_control_on else b"MEAS\n"
        try:
            self.serial_port.write(command)
        except Exception as exc:
            self.log_message(f"ERROR: temperature refresh failed: {exc}")

    def send_command(self, command: str) -> bool:
        if self.is_sequence_running or self.is_maintenance_running:
            self.log_message(f"Command blocked during active operation: {command.strip()}")
            return False
        if not self.serial_port or not self.serial_port.is_open:
            self.log_message(f"ERROR: Cannot send {command.strip()}: not connected.")
            return False
        try:
            if command.startswith("VOL:"):
                self.known_motion.volume = None
            elif command.startswith("CH:1-"):
                self.known_motion.channels.pop(1, None)
            elif command.startswith(("CH:", "RESET", "CAL:", "STOP", "ABORT")):
                self.known_motion = MotionTimeEstimate()
            self.serial_port.write(command.encode("utf-8"))
            self.log_message(f"Sent: {command.strip()}")
            return True
        except Exception as exc:
            self.show_error(f"Serial write error for {command.strip()}: {exc}")
            return False

    def query_device(self, command: str, target: str = "hardware"):
        if not self.serial_port or not self.serial_port.is_open:
            self.show_error("Connect to the device before querying status.")
            return
        if self.send_command(command):
            if target == "manual":
                self._append_manual_response(f"Sent: {command.strip()}")
            else:
                self._append_hardware_response(f"Sent: {command.strip()}")

    def emergency_stop(self):
        self.log_message("Emergency Stop requested.")
        scheduled_was_waiting = self._clear_scheduled_start()
        self.known_motion = MotionTimeEstimate()
        self.is_sequence_paused = False
        self._graceful_stop_requested = False
        self.dashboard_state.setText("Stopped")
        self.temperature_control_on = False
        self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_OFF_MS)
        if self.serial_port and self.serial_port.is_open:
            try:
                self.serial_port.write(b"STOP\n")
                self.log_message("Sent: STOP")
            except Exception as exc:
                self.log_message(f"ERROR: could not send STOP: {exc}")
        worker = self.sequence_worker if self.is_sequence_running else self.maintenance_worker
        if worker is not None:
            worker.stop()
        elif scheduled_was_waiting:
            self.is_sequence_running = False
            self.dashboard_current_step.setText("Scheduled start cancelled")
            self.countdown_label.setText("Remaining: --")
        self._update_ui_state()

    # ---------------- Sequence execution ----------------
    def _request_dry_run_value(
        self,
        value_name: str,
        prompt: str,
        default_value: int,
        minimum: int,
        maximum: int,
    ) -> Optional[int]:
        value, accepted = QInputDialog.getInt(
            self,
            f"Dry Run {value_name}",
            prompt + "\n\nThis simulation value will not be written to the firmware.",
            default_value,
            minimum,
            maximum,
            1,
        )
        if not accepted:
            self.log_message(f"Dry Run cancelled while requesting simulated {value_name}.")
            return None
        self.log_message(f"Dry Run will use simulated {value_name}={value} µL.")
        return value

    def run_sequence(self, dry_run: bool = False, _scheduled_release: bool = False):
        if self.is_sequence_running or self.is_maintenance_running:
            self.show_error("Another operation is already running.")
            return
        if not self.sequence:
            self.show_error("Sequence is empty. Add steps first.")
            return
        if not dry_run and (not self.serial_port or not self.serial_port.is_open):
            self.show_error("Connect to the device before running a sequence, or use Dry Run Preview.")
            return
        requires_liquid_transfer = any(float(step.get("reagent_vol", 0)) > 0 for step in self.sequence)
        run_capacity_ul = self.device_capacity_ul
        run_priming_volume_ul = self.device_priming_volume_ul
        if dry_run and requires_liquid_transfer and (run_capacity_ul is None or run_capacity_ul <= 0):
            run_capacity_ul = self._request_dry_run_value(
                "CAP",
                "Firmware CAP feedback is unavailable. Enter the syringe capacity for this Dry Run (µL):",
                ESTIMATE_SYRINGE_CAPACITY_UL,
                1,
                10000,
            )
            if run_capacity_ul is None:
                return
        if requires_liquid_transfer and (run_capacity_ul is None or run_capacity_ul <= 0):
            self.show_error(
                "Syringe capacity is unknown. Connect to the device and wait for its CAP:<microliters> response before running a liquid-transfer protocol."
            )
            return
        if requires_liquid_transfer:
            for step_index, step in enumerate(self.sequence, start=1):
                try:
                    split_reagent_delivery_volumes(
                        int(round(float(step.get("reagent_vol", 0)))), run_capacity_ul)
                except (TypeError, ValueError) as exc:
                    self.show_error(f"Step {step_index}: {exc}")
                    return
        if not dry_run and not _scheduled_release and self.protocol_start_datetime:
            if self.protocol_start_datetime <= datetime.datetime.now():
                self.show_error("The scheduled workflow start time has already passed. Set a new future start time.")
                return
            self._arm_scheduled_start()
            return
        self._stop_serial_worker()
        self.is_sequence_running = True
        self.is_sequence_paused = False
        self._graceful_stop_requested = False
        self._pause_started_at = None
        self._handling_sequence_end = False
        self._reset_step_statuses()
        self.dashboard_state.setText("Running")
        estimated_duration = estimate_sequence_duration_seconds(
            self.sequence,
            run_capacity_ul,
            run_priming_volume_ul,
            initial_volume_ul=self.known_motion.volume,
            initial_channels=self.known_motion.channels,
            link_channel_id=self.link_channel_id,
            planning_time=datetime.datetime.now(),
        )
        self._run_estimated_finish = (
            datetime.datetime.now() + datetime.timedelta(seconds=estimated_duration)
        )
        self.dashboard_est_finish.setText(self._run_estimated_finish.strftime("%Y-%m-%d %I:%M:%S %p"))
        self.dashboard_est_finish.setToolTip(
            "Updated after completed operations using measured motion timings. Includes up to 2 min RT cooldown per controlled row. User-confirmation waits are unpredictable; untested routes use conservative estimates."
        )
        self._update_ui_state()
        self.log_message(
            ("Starting dry-run preview" if dry_run else "Starting sequence")
            + f" with {len(self.sequence)} steps; estimated duration {format_seconds(estimated_duration)}."
        )

        self.sequence_worker = SequenceWorker(
            self.serial_port,
            self.sequence.copy(),
            dry_run=dry_run,
            hardware_capacity_ul=run_capacity_ul,
            hardware_priming_volume_ul=run_priming_volume_ul,
            temperature_control_on=self.temperature_control_on,
            initial_volume_ul=self.known_motion.volume,
            initial_channels=self.known_motion.channels,
            link_channel_id=self.link_channel_id,
        )
        self.sequence_thread = QThread()
        self.sequence_worker.moveToThread(self.sequence_thread)
        self.sequence_thread.started.connect(self.sequence_worker.run)
        self.sequence_worker.step_started.connect(self.on_sequence_step_started)
        self.sequence_worker.step_finished.connect(self.on_sequence_step_finished)
        self.sequence_worker.sub_step_started.connect(self.on_sequence_substep_started)
        self.sequence_worker.overall_progress.connect(self.on_overall_progress)
        self.sequence_worker.step_progress.connect(self.on_step_progress)
        self.sequence_worker.countdown.connect(self.on_countdown)
        self.sequence_worker.temperature_status.connect(self._parse_temperature_status)
        self.sequence_worker.eta_updated.connect(self.on_eta_updated)
        self.sequence_worker.motion_status.connect(self.on_motion_status)
        self.sequence_worker.user_confirmation_requested.connect(self.on_user_confirmation_requested)
        self.sequence_worker.user_confirmation_resumed.connect(self.on_user_confirmation_resumed)
        self.sequence_worker.log.connect(self.log_message)
        self.sequence_worker.sequence_finished.connect(self.on_sequence_finished)
        self.sequence_worker.sequence_stopped.connect(self.on_sequence_stopped)
        self.sequence_worker.sequence_error.connect(self.on_sequence_error)
        self.sequence_worker.sequence_finished.connect(self.sequence_thread.quit)
        self.sequence_worker.sequence_stopped.connect(self.sequence_thread.quit)
        self.sequence_worker.sequence_error.connect(self.sequence_thread.quit)
        self.sequence_thread.finished.connect(self.on_sequence_thread_finished)
        self.sequence_thread.start()

    def _arm_scheduled_start(self):
        delay_ms = max(1, int((self.protocol_start_datetime - datetime.datetime.now()).total_seconds() * 1000))
        if delay_ms > 2_147_000_000:
            self.show_error("The scheduled start is too far in the future.")
            return
        self._waiting_for_scheduled_start = True
        self.is_sequence_running = True
        self._reset_step_statuses()
        self.dashboard_state.setText("Scheduled")
        self.dashboard_current_step.setText("Waiting for scheduled workflow start")
        self._scheduled_start_timer.start(delay_ms)
        self._scheduled_countdown_timer.start(1000)
        self._update_scheduled_start_countdown()
        self._update_ui_state()
        self.log_message(f"Workflow armed to start at {self.protocol_start_datetime:%Y-%m-%d %I:%M %p}.")

    def _update_scheduled_start_countdown(self):
        if not self._waiting_for_scheduled_start or not self.protocol_start_datetime:
            return
        remaining = max(0, math.ceil((self.protocol_start_datetime - datetime.datetime.now()).total_seconds()))
        self.countdown_label.setText(f"Starts in: {format_seconds(remaining)}")
        self.dashboard_state.setText("Scheduled")

    def _release_scheduled_start(self):
        if not self._waiting_for_scheduled_start:
            return
        self._scheduled_countdown_timer.stop()
        self._waiting_for_scheduled_start = False
        self.is_sequence_running = False
        self.log_message("Scheduled start time reached.")
        self.protocol_start_datetime = None
        self.proto_start_time_button.setText("Set Start Time…")
        self._save_settings()
        self.run_sequence(dry_run=False, _scheduled_release=True)

    def _clear_scheduled_start(self) -> bool:
        was_waiting = self._waiting_for_scheduled_start
        self._scheduled_start_timer.stop()
        self._scheduled_countdown_timer.stop()
        self._waiting_for_scheduled_start = False
        self.protocol_start_datetime = None
        self.proto_start_time_button.setText("Set Start Time…")
        return was_waiting

    def stop_sequence(self):
        if self._clear_scheduled_start():
            self.is_sequence_running = False
            self.dashboard_state.setText("Stopped")
            self.dashboard_current_step.setText("Scheduled start cancelled")
            self.countdown_label.setText("Remaining: --")
            self._update_ui_state()
            self.log_message("Scheduled workflow start cancelled.")
            return
        worker = self.sequence_worker if self.is_sequence_running else self.maintenance_worker
        if worker is None:
            return
        if self._graceful_stop_requested:
            return
        self._graceful_stop_requested = True
        self.log_message("Graceful Stop requested; waiting for the current operation to complete.")
        self.step_progress_label.setText("Stop requested: finishing current operation")
        worker.request_graceful_stop()
        self._update_ui_state()

    def resume_sequence(self):
        if not self.is_sequence_running or not self.is_sequence_paused or not self.sequence_worker:
            return
        self.log_message("Resume requested by user.")
        self.sequence_worker.resume()

    @pyqtSlot(int, str)
    def on_user_confirmation_requested(self, step_number: int, message: str):
        self.is_sequence_paused = True
        self._pause_started_at = datetime.datetime.now()
        self.dashboard_state.setText("Paused")
        self.dashboard_current_step.setText(message)
        self.step_progress_label.setText(message)
        self.dashboard_est_finish.setText("Paused — waiting for Resume")
        self._update_ui_state()

    @pyqtSlot(int)
    def on_eta_updated(self, remaining_seconds: int):
        if not self.is_sequence_running or self.is_sequence_paused:
            return
        self._run_estimated_finish = datetime.datetime.now() + datetime.timedelta(seconds=remaining_seconds)
        self.dashboard_est_finish.setText(self._run_estimated_finish.strftime("%Y-%m-%d %I:%M:%S %p"))

    @pyqtSlot(dict)
    def on_motion_status(self, state: dict):
        self.known_motion = MotionTimeEstimate(state.get("volume"), state.get("channels"),
                                              self.link_channel_id, self.device_capacity_ul)

    @pyqtSlot(int)
    def on_user_confirmation_resumed(self, step_number: int):
        if self._pause_started_at is not None and self._run_estimated_finish is not None:
            self._run_estimated_finish += datetime.datetime.now() - self._pause_started_at
        self._pause_started_at = None
        self.is_sequence_paused = False
        self.dashboard_state.setText("Running")
        if self._run_estimated_finish is not None:
            self.dashboard_est_finish.setText(self._run_estimated_finish.strftime("%Y-%m-%d %I:%M:%S %p"))
        self.log_message(f"Resumed after user confirmation at step {step_number}.")
        self._update_ui_state()

    @pyqtSlot(int, int, dict)
    def on_sequence_step_started(self, index: int, n_steps: int, step: Dict[str, Any]):
        text = f"Step {index + 1}/{n_steps}: {self._format_step_log(step)}"
        if protocol_temperature(step["temperature"]) is not None and not (
            self.sequence_worker and self.sequence_worker.dry_run
        ):
            self.temperature_control_on = True
            self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_ON_MS)
        self.dashboard_current_step.setText(text)
        self.step_progress_label.setText(text)
        self.log_message(f"--- Executing {text} ---")
        if index < self.sequence_table.rowCount():
            self.sequence_table.selectRow(index)
            self._set_step_status(index, "Running")

    def _set_step_status(self, index: int, status: str):
        if 0 <= index < len(self.sequence):
            self._step_statuses[id(self.sequence[index])] = status
            item = self.sequence_table.item(index, 6)
            if item is not None:
                item.setText(status)

    def _reset_step_statuses(self):
        self._step_statuses.clear()
        for index in range(len(self.sequence)):
            self._set_step_status(index, "Pending")

    @pyqtSlot(int)
    def on_sequence_step_finished(self, index: int):
        # Only the worker's successful row-completion event marks a row Finished,
        # after incubation, cooldown, return-to-source and any user checkpoint.
        self._set_step_status(index, "Finished")

    @pyqtSlot(int, int, str)
    def on_sequence_substep_started(self, sub_i: int, total_sub: int, desc: str):
        self.step_progress_label.setText(f"Current: {desc} ({sub_i}/{total_sub})")

    @pyqtSlot(int, str)
    def on_overall_progress(self, value: int, text: str):
        self.overall_progress_bar.setValue(value)
        self.overall_progress_label.setText(f"Overall: {text}")

    @pyqtSlot(int, str)
    def on_step_progress(self, value: int, text: str):
        self.step_progress_bar.setValue(value)
        self.step_progress_label.setText(f"Current step: {text}")

    @pyqtSlot(int, str)
    def on_countdown(self, remaining: int, text: str):
        self.countdown_label.setText(f"Remaining: {format_seconds(remaining)}")
        if not self.is_sequence_paused:
            self.dashboard_state.setText("Running")

    def _handle_sequence_end(self, reason: str):
        if self._handling_sequence_end:
            return
        self._handling_sequence_end = True
        if reason != "finished":
            self.known_motion = MotionTimeEstimate()
        self.is_sequence_running = False
        self.is_sequence_paused = False
        self._graceful_stop_requested = False
        self._pause_started_at = None
        self._run_estimated_finish = None
        self.dashboard_state.setText("Finished" if reason == "finished" else "Stopped")
        self.dashboard_est_finish.setText("--")
        self.dashboard_current_step.setText("No sequence running")
        self.sequence_table.clearSelection()
        for row in range(self.sequence_table.rowCount()):
            item = self.sequence_table.item(row, 6)
            if item and item.text() == "Running":
                self._set_step_status(row, reason.capitalize())
        self._update_ui_state()
        if self.serial_port and self.serial_port.is_open:
            self.start_serial_worker()
        QTimer.singleShot(150, lambda: setattr(self, "_handling_sequence_end", False))

    @pyqtSlot()
    def on_sequence_finished(self):
        self.log_message("Sequence finished.")
        self._handle_sequence_end("finished")

    @pyqtSlot()
    def on_sequence_stopped(self):
        self.log_message("Sequence stopped.")
        self._handle_sequence_end("stopped")

    @pyqtSlot(str)
    def on_sequence_error(self, message: str):
        self.log_message(f"Sequence error: {message}")
        self.show_error(f"Sequence Error: {message}")
        self._handle_sequence_end("error")

    @pyqtSlot()
    def on_sequence_thread_finished(self):
        self.sequence_worker = None
        self.sequence_thread = None
        self.log_message("Sequence worker cleaned up.")
        if not self.is_sequence_running and self.serial_port and self.serial_port.is_open:
            self.start_serial_worker()
        self._update_ui_state()

    # ---------------- Status parsing / display ----------------
    def _parse_status_line(self, line: str):
        if line.startswith("FW"):
            self.last_fw_status = line
            firmware_text = self._strip_response_prefix(line, "FW:")
            self.firmware_label.setText(firmware_text)
            self.dashboard_fw.setText(firmware_text)
        elif line.startswith("HW"):
            self.last_hw_status = line
            self.hardware_label.setText(self._compact_hw_summary(line))
            self.dashboard_hw.setText(self._strip_response_prefix(line, "HW:"))
        elif line.startswith("STATUS"):
            self.last_device_status = line
            fields = dict(part.split("=", 1) for part in line.split(":", 1)[-1].split(",") if "=" in part)
            self.known_motion = MotionTimeEstimate(link_channel=self.link_channel_id, capacity=self.device_capacity_ul)
            if fields.get("MOTION") == "IDLE":
                try:
                    self.known_motion.volume = float(fields["VOL"])
                    if not math.isfinite(self.known_motion.volume):
                        self.known_motion.volume = None
                except (KeyError, ValueError):
                    pass
                for group in (1, 2):
                    try:
                        channel = int(fields[f"CH{group}"])
                        if 1 <= channel <= 8:
                            self.known_motion.channels[group] = channel
                    except (KeyError, ValueError):
                        pass
            self.device_label.setText(f"Device: Connected")
        elif line.startswith(("CH:", "VOL:")):
            try:
                self.known_motion.link_channel = int(str(self.link_channel_id or "1-2").split("-")[-1])
                self.known_motion.add_operation({"cmd": line})
            except (ValueError, TypeError):
                self.known_motion = MotionTimeEstimate()
        elif line.startswith("CAP:"):
            value = line.split(":", 1)[1].strip()
            try:
                capacity_ul = int(round(float(value)))
                if capacity_ul <= 0:
                    raise ValueError("capacity must be positive")
                self.device_capacity_ul = capacity_ul
                self.log_message(f"Hardware syringe capacity set to {capacity_ul} µL from firmware CAP response.")
                self._update_sequence_summary()
                self._warn_if_protocol_hardware_mismatch()
            except (TypeError, ValueError):
                self.device_capacity_ul = None
                self.log_message(f"ERROR: invalid firmware capacity response: {line}")
        elif line.startswith("PRIM:"):
            value = line.split(":", 1)[1].strip()
            try:
                priming_volume_ul = int(round(float(value)))
                if priming_volume_ul < 0:
                    raise ValueError("priming volume must not be negative")
                self.device_priming_volume_ul = priming_volume_ul
                self.log_message(f"Hardware priming volume set to {priming_volume_ul} µL from firmware PRIM response.")
                self._update_sequence_summary()
                self._warn_if_protocol_hardware_mismatch()
            except (TypeError, ValueError):
                self.device_priming_volume_ul = None
                self.log_message(f"ERROR: invalid firmware priming-volume response: {line}")
        elif line.startswith("LINK:"):
            self._apply_link_channel(line.split(":", 1)[1].strip())
        elif line.startswith("TEMP:"):
            self._parse_temperature_status(line)
        elif line in {"STOP:OK", "ABORT:OK"}:
            self.known_motion = MotionTimeEstimate()
            self.dashboard_state.setText("Stopped")
        elif line.startswith("ERR:"):
            self.known_motion = MotionTimeEstimate()
        elif line == "RESET:OK" and not self.is_sequence_running and not self.is_maintenance_running:
            self.known_motion = MotionTimeEstimate()
            self.dashboard_state.setText("Idle")

    @staticmethod
    def _strip_response_prefix(line: str, prefix: str) -> str:
        return line[len(prefix):].strip() if line.startswith(prefix) else line.strip()

    @pyqtSlot(str)
    def _parse_temperature_status(self, line: str):
        if line == "TEMP:OFF":
            self.temperature_control_on = False
            self.temperature_poll_timer.setInterval(TEMPERATURE_POLL_CONTROL_OFF_MS)
            return
        if not line.startswith("TEMP:"):
            return
        fields = line.split(",")
        measured_text = fields[0].split(":", 1)[1].strip()
        status_fields = {}
        for field in fields[1:]:
            if "=" in field:
                key, value = field.split("=", 1)
                status_fields[key.strip().upper()] = value.strip().upper()

        if "CTRL" in status_fields:
            was_unknown = self.temperature_control_on is None
            self.temperature_control_on = status_fields["CTRL"] == "ON"
            self.temperature_poll_timer.setInterval(
                TEMPERATURE_POLL_CONTROL_ON_MS
                if self.temperature_control_on
                else TEMPERATURE_POLL_CONTROL_OFF_MS
            )
            if was_unknown and not self.temperature_control_on:
                QTimer.singleShot(0, self._poll_temperature)

        # A bare TEMP:<number> is a fresh MEAS result while control is off.
        # A TEMP:<target> acknowledgement while control is on is not a sensor
        # reading and is deliberately ignored.
        is_full_status = bool(status_fields)
        if not is_full_status and self.temperature_control_on is not False:
            return
        try:
            measured_c = float(measured_text)
            self.dashboard_temperature.setText(f"{measured_c:.2f} °C")
        except ValueError:
            self.dashboard_temperature.setText("Unavailable")

    @staticmethod
    def _compact_hw_summary(hw_line: str) -> str:
        if "MISSING" in hw_line:
            return "Warnings"
        if "OK" in hw_line:
            return "OK"
        return hw_line[:40] + ("..." if len(hw_line) > 40 else "")

    def _append_manual_response(self, text: str):
        if hasattr(self, "manual_response_text"):
            self.manual_response_text.append(f"[{current_timestamp()}] {text}")

    def _append_hardware_response(self, text: str):
        if hasattr(self, "hardware_status_text"):
            self.hardware_status_text.append(f"[{current_timestamp()}] {text}")

    # ---------------- Utility ----------------
    def _update_ui_state(self):
        connected = self.serial_port is not None and self.serial_port.is_open
        running = self.is_sequence_running or self.is_maintenance_running
        self.device_label.setText("Device: Connected" if connected else "Device: Disconnected")
        firmware_text = self._strip_response_prefix(self.last_fw_status, "FW:")
        hardware_text = self._strip_response_prefix(self.last_hw_status, "HW:")
        self.firmware_label.setText(firmware_text)
        self.dashboard_fw.setText(firmware_text)
        self.hardware_label.setText(self._compact_hw_summary(self.last_hw_status))
        self.dashboard_hw.setText(hardware_text)

        self.port_combo.setEnabled(not connected and not running)
        self.refresh_button.setEnabled(not connected and not running)
        self.connect_button.setText("Disconnect" if connected else "Connect")
        self.connect_button.setChecked(connected)
        self.connect_button.setEnabled(not running)

        self.run_sequence_button.setEnabled(bool(self.sequence) and connected and not running)
        self.stop_sequence_button.setEnabled(running and not self._graceful_stop_requested)
        self.resume_sequence_button.setEnabled(running and self.is_sequence_paused)
        self.emergency_stop_button.setEnabled(connected or running)
        self.dry_run_button.setEnabled(bool(self.sequence) and not running)

        can_edit_sequence = not running
        for widget in [
            self.add_protocol_button,
            self.proto_start_time_button,
            self.renew_selected_step_button,
            self.remove_selected_step_button,
            self.remove_last_step_button,
            self.clear_sequence_button,
            self.save_sequence_button,
            self.load_sequence_button,
        ]:
            widget.setEnabled(can_edit_sequence)
        self.remove_selected_step_button.setEnabled(can_edit_sequence and bool(self.sequence))
        self.renew_selected_step_button.setEnabled(can_edit_sequence and bool(self.sequence))
        self.remove_last_step_button.setEnabled(can_edit_sequence and bool(self.sequence))
        self.clear_sequence_button.setEnabled(can_edit_sequence and bool(self.sequence))
        self.save_sequence_button.setEnabled(can_edit_sequence and bool(self.sequence))

        manual_buttons = [
            self.manual_set_channel_button,
            self.manual_set_volume_button,
            self.manual_set_temp_button,
            self.manual_set_shake_button,
            self.manual_set_time_button,
            self.manual_status_button,
            self.manual_hw_button,
            self.manual_fw_button,
            self.manual_raw_button,
            self.manual_stop_button,
            self.query_hw_button,
            self.query_status_button,
            self.query_fw_button,
            self.query_ping_button,
            self.query_mem_button,
            self.query_err_button,
            self.query_warn_button,
            self.query_boot_button,
            self.query_reset_reason_button,
            self.query_cap_button,
            self.query_prim_button,
            self.query_link_button,
            self.query_cal_button,
            self.clear_err_button,
            self.reset_firmware_state_button,
            self.system_clean_button,
            self.system_prime_button,
            self.chamber_drain_button,
            self.return_home_button,
        ]
        for button in manual_buttons:
            button.setEnabled(connected and not running)
        self.manual_stop_button.setEnabled(connected or running)

        self._update_sequence_summary()

    @pyqtSlot()
    def _update_datetime(self):
        self.datetime_label.setText(QDateTime.currentDateTime().toString("yyyy-MM-dd hh:mm:ss ap"))
        # Clock-relative planning estimates must stay current even without edits.
        minute = datetime.datetime.now().replace(second=0, microsecond=0)
        if (hasattr(self, "protocol_estimate_label") and not self.is_sequence_running
                and getattr(self, "_last_planning_minute", None) != minute):
            self._last_planning_minute = minute
            self._update_sequence_summary()

    def log_message(self, message: str):
        line = f"[{current_timestamp()}] {message}"
        if hasattr(self, "log_textedit"):
            self.log_textedit.append(line)
            cursor = self.log_textedit.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            self.log_textedit.setTextCursor(cursor)
            self.log_textedit.ensureCursorVisible()
        try:
            with open(self.session_log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def show_error(self, message: str):
        self.log_message(f"ERROR: {message}")
        QMessageBox.critical(self, "Error", message)

    def show_info(self, message: str):
        QMessageBox.information(self, "Information", message)

    def closeEvent(self, event):
        self.log_message("Closing application...")
        if self._clear_scheduled_start():
            self.is_sequence_running = False
            self.log_message("Scheduled workflow start cancelled because the application is closing.")
        self._save_settings()
        if hasattr(self, "datetime_timer") and self.datetime_timer.isActive():
            self.datetime_timer.stop()
        if hasattr(self, "temperature_poll_timer") and self.temperature_poll_timer.isActive():
            self.temperature_poll_timer.stop()
        self.disconnect_serial()
        QApplication.processEvents()
        time.sleep(0.1)
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = StainPilotApp()
    window.show()
    window.showMaximized()
    sys.exit(app.exec())
