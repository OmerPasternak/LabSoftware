"""
PyQt6 Graphical User Interface for pco.edge 5.5 sCMOS Camera Control and Scan Sequencer.
Implements top-left Go/Stop controls, horizontal widescreen layout with side control panel,
bright, directly editable color-scale limits beside the image,
and hardware-constrained ROI controls.
"""

import sys
import os
import shutil
import subprocess
import threading
from time import perf_counter
from collections.abc import Callable
from pathlib import Path
from typing import Optional
from datetime import datetime, timezone
import numpy as np

from PyQt6 import sip
from PyQt6.QtCore import Qt, QPointF, QEvent, QProcess, QProcessEnvironment, QSettings, QTimer
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGroupBox, QLabel, QLineEdit, QDoubleSpinBox, QSpinBox,
    QAbstractSpinBox, QPushButton, QFileDialog, QTextEdit, QMessageBox,
    QGridLayout, QFrame, QSizePolicy, QComboBox, QCheckBox, QPlainTextEdit
)

import matplotlib
matplotlib.use("QtAgg")
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
import matplotlib.patches as mpatches

from hhg_control.camera.drivers.base_camera import BaseCamera, ReadoutMode, TriggerMode
from hhg_control.camera.drivers.camera_defaults import DEFAULT_CAMERA_SERIAL, describe_camera_configuration
from hhg_control.camera.drivers.not_connected import NotConnectedCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager, new_measurement_folder
from hhg_control.project_paths import project_root
from hhg_control.safe_io import filesystem_path
from hhg_control.tc_motor.drivers.base import MotorSafetyError
from hhg_control.scan.scan_metadata import (
    SCAN_METADATA_FIELDS,
    SIDECAR_NAME,
    scan_metadata_attrs,
    write_scan_metadata_sidecar,
)
from .workers import (
    CameraConnectTask,
    CameraDisconnectTask,
    CameraModeTask,
    CameraExposureTask,
    CameraTriggerTask,
    CameraRoiTask,
    LiveStreamTask,
    PreviewTask,
    ScanSequenceTask,
    StorageDirectoryTask,
)
from .diagnostics import build_diagnostics_window
from .exposure_box import ExposureBox
from .labview_colors import LABVIEW_COLORMAP
from .motor_axis import (
    MOTOR_APPROACH_MM,
    MOTOR_DRIFT_TOLERANCE_MM,
    MOTOR_MOVE_TIMEOUT_S,
    MotorCallTask,
    create_scan_motor,
)

IMAGE_AXIS_RECT = (0.12, 0.08, 0.83, 0.86)
COLOR_AXIS_RECT = (0.95, 0.08, 0.05, 0.86)
# Color limits (ADU) when the window opens; the minimum is the LabVIEW panel's.
COLOR_SCALE_START_LOW = 90
COLOR_SCALE_START_HIGH = 65535
MOVE_FAILED_NOTE = " — move failed; see log"

# How often the shown TC motor position is read while nothing else uses the motor.
MOTOR_POSITION_REFRESH_MS = 500
# A shown position older than this is not saved as the motor's current one.
MOTOR_POSITION_STALE_S = 5.0

# Agent-editable acquisition backlog limit; intentionally absent from the GUI.
APPLICATION_WRITER_QUEUE_GIB = 16.0
APPLICATION_WRITER_MEMORY_RESERVE_GIB = 16.0


class CameraFigureCanvas(FigureCanvasQTAgg):
    """Paint coordinate numbers as native Qt text over the fast Agg image canvas."""

    def __init__(self, figure: Figure) -> None:
        super().__init__(figure)
        self.coordinate_axis = None

    def _draw_idle(self) -> None:
        """Discard a queued Matplotlib draw after Qt destroys this canvas."""
        if sip.isdeleted(self):
            self._draw_pending = False
            return
        super()._draw_idle()

    def draw(self) -> None:
        """Finish pending Agg work safely if the window closes mid-redraw."""
        if sip.isdeleted(self):
            return
        try:
            super().draw()
        except RuntimeError:
            if not sip.isdeleted(self):
                raise

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        axis = self.coordinate_axis
        if axis is None or not hasattr(self, "renderer"):
            return

        # Agg rasterizes plot text at the canvas resolution. Qt draws these
        # labels at the screen's actual pixel density (including HiDPI screens).
        ratio = self.device_pixel_ratio
        bounds = axis.bbox
        left = bounds.x0 / ratio
        right = bounds.x1 / ratio
        top = self.height() - bounds.y1 / ratio
        bottom = self.height() - bounds.y0 / ratio
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.setPen(QColor("#263542"))
            font = painter.font()
            font.setPointSizeF(9)
            painter.setFont(font)
            metrics = painter.fontMetrics()

            x_formatter = axis.xaxis.get_major_formatter()
            for value in axis.get_xticks():
                x = axis.transData.transform((value, axis.get_ylim()[0]))[0] / ratio
                if left - 0.5 <= x <= right + 0.5:
                    label = x_formatter(value)
                    painter.drawText(
                        QPointF(x - metrics.horizontalAdvance(label) / 2, bottom + 5 + metrics.ascent()),
                        label,
                    )

            y_formatter = axis.yaxis.get_major_formatter()
            for value in axis.get_yticks():
                y = self.height() - axis.transData.transform((axis.get_xlim()[0], value))[1] / ratio
                if top - 0.5 <= y <= bottom + 0.5:
                    label = y_formatter(value)
                    painter.drawText(
                        QPointF(left - 7 - metrics.horizontalAdvance(label), y + metrics.ascent() / 2),
                        label,
                    )
        finally:
            painter.end()


class ColorScaleControls(QFrame):
    """Center editable ADU limits beside the corresponding gradient endpoints."""

    def resizeEvent(self, event) -> None:
        """Reposition the limit fields whenever the image row changes height."""
        # Keep each limit three quarters of a text height inside the gradient.
        if self.layout() is not None and hasattr(self, "high_spin"):
            inset = round(0.75 * self.high_spin.fontMetrics().height())
            top_fraction = 1 - COLOR_AXIS_RECT[1] - COLOR_AXIS_RECT[3]
            bottom_fraction = COLOR_AXIS_RECT[1]
            top = max(0, round(self.height() * top_fraction + inset - self.high_spin.height() / 2))
            bottom = max(0, round(self.height() * bottom_fraction + inset - self.low_spin.height() / 2))
            self.layout().setContentsMargins(2, top, 2, bottom)
            middle = round(self.height() * (1 - COLOR_AXIS_RECT[1] - COLOR_AXIS_RECT[3] / 2))
            self.middle_label.setGeometry(1, middle - 10, self.width() - 2, 20)
        super().resizeEvent(event)


class CameraMainWindow(QMainWindow):
    """Primary Application Window for HHG Laboratory Camera Control."""

    def __init__(self, metadata_settings: Optional[QSettings] = None) -> None:
        """``metadata_settings`` remembers the Scan metadata fields between
        sessions; only ``main()`` passes one, so tests never touch the lab's
        remembered values."""
        super().__init__()
        self.setWindowTitle("HHG Attosecond Lab - pco.edge 5.5 Camera Controller & Sequencer")
        # 670 px tall: room for the Scan metadata group under the image and for
        # the TC Motor group (the control column needs about 655 px).
        self.resize(1254, 670)
        self._metadata_settings = metadata_settings

        # Instrumentation layer
        self.camera: BaseCamera = NotConnectedCamera()
        default_storage = Path.cwd() / "data"
        default_storage.mkdir(parents=True, exist_ok=True)
        self.scan_manager = CameraScanManager(
            camera=self.camera,
            storage_dir=default_storage,
            writer_queue_byte_budget=int(APPLICATION_WRITER_QUEUE_GIB * 2**30),
            writer_memory_reserve_bytes=int(APPLICATION_WRITER_MEMORY_RESERVE_GIB * 2**30),
        )

        self._physical_serial = DEFAULT_CAMERA_SERIAL
        self._configuration_display_preserved = False
        self._command_input_locked = False
        self._go_visual_active = None
        self._mode_change_pending = False
        self._mode_change_succeeded = False
        self._roi_change_succeeded = False
        self._hardware_state_unknown = False
        self._stop_disconnect_pending = False
        self._stop_disconnect_timer = QTimer(self)
        self._stop_disconnect_timer.setInterval(25)
        self._stop_disconnect_timer.timeout.connect(self._finish_stop_disconnect)
        self._close_disconnect_done = False
        self.active_exposure_task = None
        self._exposure_change_pending = False
        self._resume_live_after_exposure = False
        self._exposure_change_succeeded = False
        self._measure_after_exposure = False  # Take Measurement waits for the typed exposure

        # Worker tasks
        self.active_scan_task: Optional[ScanSequenceTask] = None
        self.active_preview_task: Optional[PreviewTask] = None
        self.active_live_task: Optional[LiveStreamTask] = None
        self.active_connect_task: Optional[CameraConnectTask] = None
        self.active_disconnect_task: Optional[CameraDisconnectTask] = None
        self.active_mode_task: Optional[CameraModeTask] = None
        self.active_trigger_task: Optional[CameraTriggerTask] = None
        self.active_roi_task: Optional[CameraRoiTask] = None
        # TC motor; all motor I/O runs in MotorCallTask or the scan worker.
        self.motor = None
        self._motor_position_mm: Optional[float] = None
        self._motor_position_read_utc: Optional[str] = None
        self._motor_position_read_at = 0.0  # perf_counter() of the same reading
        self.active_motor_task: Optional[MotorCallTask] = None
        # Keeps the shown position live. The gate gives the motor one user at a time:
        # a position read gives way to moves and motor scans, which wait for it to end.
        self._motor_gate = threading.Lock()
        self._motor_poll_task: Optional[MotorCallTask] = None
        self._motor_poll_failed = False
        self._run_moves_motor = False  # whether the current (or paused) measurement moves the motor
        self._measure_when_motor_ready = False  # Take Measurement was clicked while it was connecting
        self._motor_poll_timer = QTimer(self)
        self._motor_poll_timer.setInterval(MOTOR_POSITION_REFRESH_MS)
        self._motor_poll_timer.timeout.connect(self._poll_motor_position)
        self._motor_poll_timer.start()
        self._pending_motor_disconnect = False
        self._pending_motor_connect = False
        self._reread_after_failed_move = False
        # TEMPORARY scan bring-up tests (scan_phase_tests.py).
        self._measurement_dir: Optional[Path] = None
        self._phase_dialog = None

        # State tracking
        self._is_live_active: bool = False
        self._is_rendering: bool = False
        self._is_updating_range: bool = False
        self._scan_range_edited: bool = False  # Start or End set by the operator, not by GO
        self._is_updating_roi: bool = False
        self._paused_step: Optional[int] = None
        self._paused_run_id: Optional[str] = None
        self._current_run_id: Optional[str] = None
        self._scan_active_elapsed_s: float = 0.0
        self._scan_segment_started_at: Optional[float] = None
        self._current_executing_step: int = 0
        self._frame_count: int = 0
        self._closing: bool = False
        self._fundamental_analysis_window = None
        self._after_live_stopped: Optional[Callable[[], None]] = None
        self._after_connect: Optional[Callable[[], None]] = None
        self.active_storage_task = None
        self._scan_preflight_failed = False
        self._stop_generation = 0
        self._run_fingerprint = None
        self._resume_live_after_mode: bool = False
        self._resume_live_after_trigger: bool = False
        self._trigger_change_succeeded: bool = False
        self._trigger_change_pending: bool = False
        self._resume_live_after_scan: bool = False
        self._scan_completed_successfully: bool = False

        # Matplotlib display caches
        self._image_artist = None
        self._colorbar = None
        self._plot_background = None
        self._roi_patch = None           # always None; only the in-progress drag is painted
        self._roi_drag_patch = None
        self._roi_drag_start: Optional[tuple[float, float]] = None
        self._roi_change_pending = False
        self._resume_live_after_roi = False
        self._roi_change_full_sensor = False
        self._camera_session = False  # a camera was connected and not disconnected since
        self._mode_requested_before_connect = False
        # Shutter mode to show while disconnected: the one the camera was left in,
        # remembered between sessions. None = not known until the camera is read.
        self._known_readout_mode = self._remembered_readout_mode()
        self._mode_shown_before_connect: Optional[ReadoutMode] = None
        self._exposure_limited_at_connect: Optional[tuple[float, float]] = None
        self._after_connect_records = False
        self._disconnect_pending = False
        self._clim_low: int = COLOR_SCALE_START_LOW     # current lower color limit (ADU)
        self._clim_high: int = COLOR_SCALE_START_HIGH   # current upper color limit (ADU)
        self._current_displayed_roi: Optional[tuple[int, int, int, int]] = None
        self._is_dragging_roi: bool = False
        self._preview_edit_until = 0.0
        self._numeric_editors = set()
        self._mode_first_frame_pending = False
        self._mode_switch_started_at = None
        self._analysis_processes: list[QProcess] = []
        self.delay_diagnostic = None
        self._view_roi = None
        self._scan_final_frame = None
        self._scan_requested_roi = None
        self._scan_preview_timer = QTimer(self)
        self._scan_preview_timer.setInterval(100)
        self._scan_preview_timer.timeout.connect(self._poll_measurement_preview)

        self._build_ui()
        self._restore_scan_metadata()
        self._show_readout_mode(self._known_readout_mode)
        if self._known_readout_mode is not None:
            self._show_exposure_range(self._known_readout_mode)
        # No button has the keyboard at start: a stray Space must not press GO.
        self.centralWidget().setFocus()
        # Block competing edits without greying out the entire settings area.
        inputs = (self.spn_exposure, self.cmb_readout_mode, self.chk_external_trigger,
                  self.btn_disconnect, self.spn_roi_x0, self.spn_roi_x1,
                  self.spn_roi_y0, self.spn_roi_y1, self.btn_go,
                  self.btn_take_measurement, self.btn_apply_roi,
                  self.btn_full_sensor, self.btn_draw_roi)
        self._command_inputs = set(inputs)
        for control in inputs:
            self._command_inputs.update(control.findChildren(QWidget))
        for control in self._command_inputs:
            control.installEventFilter(self)
        # Numeric editors and their line edits receive separate Qt input events.
        # Keep preview painting out of a burst of typing without stopping SDK reads.
        self._numeric_editors = set(self.findChildren(QAbstractSpinBox))
        for control in tuple(self._numeric_editors):
            self._numeric_editors.update(control.findChildren(QLineEdit))
        for control in self._numeric_editors:
            control.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        """Ignore conflicting user edits during a command, preserving widget appearance."""
        if (self._command_input_locked and watched in self._command_inputs
                and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                                     QEvent.Type.MouseButtonDblClick, QEvent.Type.Wheel,
                                     QEvent.Type.KeyPress, QEvent.Type.KeyRelease,
                                     QEvent.Type.Shortcut, QEvent.Type.ShortcutOverride,
                                     QEvent.Type.ContextMenu, QEvent.Type.InputMethod,
                                     QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate,
                                     QEvent.Type.TouchEnd)):
            event.accept()
            return True
        if (watched in self._numeric_editors
                and event.type() in (QEvent.Type.KeyPress, QEvent.Type.InputMethod,
                                     QEvent.Type.MouseButtonPress, QEvent.Type.Wheel)):
            self._preview_edit_until = perf_counter() + 0.3
        return super().eventFilter(watched, event)

    def _build_ui(self) -> None:
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        # Root layout: Horizontal side-by-side (Image on Left, Controls on Right)
        root_layout = QHBoxLayout(central_widget)
        root_layout.setContentsMargins(6, 6, 6, 6)
        root_layout.setSpacing(8)

        # =========================================================================
        # Left Pane: Top bar + Canvas + Intensity metrics
        # =========================================================================
        left_pane = QVBoxLayout()
        left_pane.setSpacing(4)

        # Top bar: GO / STOP / Status
        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)

        self.btn_go = QPushButton("GO")
        self._set_go_button_style(active=False)
        self.btn_go.setToolTip("Connect and start continuous live camera view.")
        self.btn_go.clicked.connect(self._on_go_clicked)
        top_bar.addWidget(self.btn_go)

        # A style without a selector also restyles the widget's tooltip (white or
        # clipped text in an empty-looking box), so every style on a widget with a
        # tooltip names its widget type. Labels need ".QLabel": tooltips are QLabels.
        self.btn_stop = QPushButton("STOP")
        self.btn_stop.setStyleSheet(
            "QPushButton { background-color: #dc3545; border: 2px solid #dc3545; color: white; "
            "font-weight: bold; font-size: 12px; padding: 4px 14px; border-radius: 4px; }"
        )
        self.btn_stop.setToolTip("Stop acquisition; disconnect the camera if its state is unknown.")
        self.btn_stop.clicked.connect(self._on_stop_clicked)
        top_bar.addWidget(self.btn_stop)

        self.btn_disconnect = QPushButton("Disconnect")
        self.btn_disconnect.setEnabled(False)
        self.btn_disconnect.setToolTip(
            "Release the camera and the TC motor without closing the window, for example to use "
            "LabVIEW, CamWare or the TC motor window. STOP live view or a measurement first."
        )
        self.btn_disconnect.clicked.connect(self._on_disconnect_clicked)
        top_bar.addWidget(self.btn_disconnect)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setFrameShadow(QFrame.Shadow.Sunken)
        top_bar.addWidget(sep)

        self.lbl_system_status = QLabel("Status: Idle / Ready")
        self.lbl_system_status.setMinimumWidth(0)
        self.lbl_system_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_system_status.setWordWrap(True)
        self.lbl_system_status.setStyleSheet(
            "font-weight: bold; font-size: 11px; color: #198754; padding-left: 2px;"
        )
        top_bar.addWidget(self.lbl_system_status)

        left_pane.addLayout(top_bar)

        # Keep the image and its color bar in one canvas. The bar occupies the
        # right edge, immediately before the editable limit controls.
        self.figure = Figure(figsize=(3.5, 3), dpi=120)
        image_row = QHBoxLayout()
        image_row.setContentsMargins(0, 0, 0, 0)
        image_row.setSpacing(0)

        self.canvas = CameraFigureCanvas(self.figure)
        self.canvas.setFixedSize(550, 450)
        self.axis = self.figure.add_axes(IMAGE_AXIS_RECT)
        self.canvas.coordinate_axis = self.axis
        self._show_empty_picture()
        self.canvas.mpl_connect("button_press_event", self._on_canvas_button_press)
        self.canvas.mpl_connect("button_release_event", self._on_canvas_button_release)
        self.canvas.mpl_connect("motion_notify_event", self._on_canvas_motion)
        self.canvas.mpl_connect("draw_event", self._on_canvas_draw)
        image_row.addWidget(self.canvas)

        # The numbers themselves are editable and align with the bar endpoints.
        self.grp_color_scale = ColorScaleControls()
        self.grp_color_scale.setObjectName("colorScaleControls")
        self.grp_color_scale.setFixedSize(86, 450)
        self.grp_color_scale.setStyleSheet("""
            QFrame#colorScaleControls {
                background-color: #ffffff;
                border: none;
            }
            QSpinBox {
                font-size: 11px;
                font-weight: bold;
                color: #213547;
                padding: 2px 3px;
                background: #f8fbff;
                border: 1px solid #b8cad9;
                border-radius: 3px;
            }
            QPushButton {
                font-size: 10px;
                color: #28445a;
                padding: 2px;
                background-color: #eef4f8;
                border: 1px solid #c6d5df;
                border-radius: 3px;
            }
            QPushButton:hover {
                background-color: #dcecf7;
            }
        """)
        lay_scale = QVBoxLayout(self.grp_color_scale)
        lay_scale.setContentsMargins(2, 25, 2, 32)
        lay_scale.setSpacing(5)

        self.spn_clim_high = QSpinBox()
        self.spn_clim_high.setRange(1, 65535)
        self.spn_clim_high.setValue(COLOR_SCALE_START_HIGH)
        self.spn_clim_high.setFixedSize(80, 26)
        self.spn_clim_high.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.spn_clim_high.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spn_clim_high.setToolTip("Color scale maximum (ADU). Click this number to edit it.")
        self.spn_clim_high.setKeyboardTracking(False)
        self.spn_clim_high.valueChanged.connect(self._on_clim_changed)
        self.spn_clim_high.editingFinished.connect(self._on_clim_changed)
        lay_scale.addWidget(self.spn_clim_high)

        self.spn_clim_low = QSpinBox()
        self.spn_clim_low.setRange(0, 65534)
        self.spn_clim_low.setValue(COLOR_SCALE_START_LOW)
        self.spn_clim_low.setFixedSize(80, 26)
        self.spn_clim_low.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.spn_clim_low.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.spn_clim_low.setToolTip("Color scale minimum (ADU). Click this number to edit it.")
        self.spn_clim_low.setKeyboardTracking(False)
        self.spn_clim_low.valueChanged.connect(self._on_clim_changed)
        self.spn_clim_low.editingFinished.connect(self._on_clim_changed)
        self.grp_color_scale.high_spin = self.spn_clim_high
        self.grp_color_scale.low_spin = self.spn_clim_low
        # Read-only value at the middle of the bar, as on the LabVIEW panel.
        self.lbl_clim_middle = QLabel(self.grp_color_scale)
        self.lbl_clim_middle.setStyleSheet(".QLabel { font-size: 11px; font-weight: bold; color: #213547; }")
        self.lbl_clim_middle.setToolTip("Middle of the color scale (ADU).")
        self.grp_color_scale.middle_label = self.lbl_clim_middle
        self._show_clim_middle()


        self.btn_auto_clim = QPushButton("Auto")
        self.btn_auto_clim.setFixedWidth(80)
        self.btn_auto_clim.setToolTip("Auto-scale color limits to current frame min/max")
        self.btn_auto_clim.clicked.connect(self._on_clim_auto_clicked)
        lay_scale.addWidget(self.btn_auto_clim)

        self.btn_set_clim = QPushButton("Set")
        self.btn_set_clim.setFixedWidth(80)
        self.btn_set_clim.setToolTip("Apply the edited color limits")
        self.btn_set_clim.clicked.connect(self._on_clim_apply_clicked)
        lay_scale.addWidget(self.btn_set_clim)
        lay_scale.addStretch(1)
        lay_scale.addWidget(self.spn_clim_low)
        image_row.addWidget(self.grp_color_scale)
        left_pane.addLayout(image_row)
        left_pane.setAlignment(image_row, Qt.AlignmentFlag.AlignLeft)
        self.grp_color_scale.hide()

        # Intensity metrics strip below canvas
        self.lbl_intensity_metrics = QLabel(
            "Pixel Intensity Metrics | Minimum: -- ADU | Maximum: -- ADU | Mean: -- ADU"
        )
        self.lbl_intensity_metrics.setFixedWidth(636)
        self.lbl_intensity_metrics.setWordWrap(True)
        self.lbl_intensity_metrics.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.lbl_intensity_metrics.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_intensity_metrics.setStyleSheet(
            "font-size: 11px; font-weight: bold; padding: 3px 6px; background: #f8f9fa; "
            "border: 1px solid #dee2e6; border-radius: 3px; color: #212529;"
        )
        # Reserve both lines so changing numbers/warnings cannot relayout the window.
        self.lbl_intensity_metrics.setFixedHeight(max(36, 2 * self.lbl_intensity_metrics.fontMetrics().lineSpacing() + 8))
        left_pane.addWidget(self.lbl_intensity_metrics)
        left_pane.addWidget(self._build_scan_metadata_group())
        left_pane.addStretch(1)
        root_layout.addLayout(left_pane, stretch=2)

        # =========================================================================
        # Right Pane: Vertical control panel (Compact, clean spacing)
        # =========================================================================
        self.control_panel = QWidget()
        self.control_panel.setFixedWidth(582)
        right_pane = QVBoxLayout(self.control_panel)
        right_pane.setSpacing(6)
        right_pane.setContentsMargins(0, 0, 0, 0)

        # --- Group 1: Camera & Acquisition ROI -----------------------------
        grp_camera = QGroupBox("Camera & Acquisition ROI")
        lay_cam = QGridLayout(grp_camera)
        lay_cam.setSpacing(4)
        lay_cam.setContentsMargins(6, 8, 12, 6)

        self.lbl_exposure = QLabel("Exposure (ms, 0.5–2,000):")
        lay_cam.addWidget(self.lbl_exposure, 0, 0)
        self.spn_exposure = ExposureBox()
        self.spn_exposure.setMinimumWidth(84)
        self.spn_exposure.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_exposure.setRange(0.5, 2000.0)
        self.spn_exposure.setValue(10.0)
        self.spn_exposure.setDecimals(2)
        self.spn_exposure.setKeyboardTracking(False)
        self.spn_exposure.valueChanged.connect(self._on_exposure_changed)
        lay_cam.addWidget(self.spn_exposure, 0, 1)

        self.chk_external_trigger = QCheckBox("External trigger")
        self.chk_external_trigger.setEnabled(False)
        self.chk_external_trigger.setToolTip(
            "One fixed-duration exposure starts on each accepted external pulse. "
            "Connect the camera trigger input; pulses above the camera's maximum "
            "frame rate may be missed. Live view waits for pulses when enabled."
        )
        self.chk_external_trigger.toggled.connect(self._on_external_trigger_toggled)
        lay_cam.addWidget(self.chk_external_trigger, 0, 2, 1, 2)

        lay_cam.addWidget(QLabel("Frames/step:"), 1, 0)
        self.spn_frames = QSpinBox()
        # Leave room for all seven digits at the maximum 9,999,999 setting.
        self.spn_frames.setMinimumWidth(112)
        self.spn_frames.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_frames.setRange(1, 9_999_999)
        self.spn_frames.setValue(5)
        self.spn_frames.setToolTip(
            "1–9,999,999 frames per scan step; storage space is checked before acquisition."
        )
        lay_cam.addWidget(self.spn_frames, 1, 1)

        # Readout mode selector
        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(4)
        mode_label = QLabel("Mode")
        mode_label.setStyleSheet("font-size: 11px;")
        mode_label.setFixedWidth(44)
        mode_row.addWidget(mode_label)
        self.cmb_readout_mode = QComboBox()
        self.cmb_readout_mode.setFixedWidth(200)
        self.cmb_readout_mode.setStyleSheet("QComboBox, QComboBox QAbstractItemView { font-size: 11px; }")
        self.cmb_readout_mode.addItem("Rolling Shutter", userData=ReadoutMode.ROLLING_SHUTTER)
        self.cmb_readout_mode.addItem("Global Shutter", userData=ReadoutMode.GLOBAL_SHUTTER)
        self.cmb_readout_mode.setCurrentIndex(0)
        self.cmb_readout_mode.setToolTip(
            "Rolling Shutter: rows exposed sequentially.\n\n"
            "Global Shutter: all rows start and stop exposure together.\n"
            "Switching triggers camera reboot (~5 s).\n\n"
            "The camera keeps this mode when the program closes, so LabVIEW and\n"
            "CamWare will also find it in this mode."
        )
        self.cmb_readout_mode.currentIndexChanged.connect(self._on_readout_mode_changed)
        self.cmb_readout_mode.activated.connect(self._on_readout_mode_picked)
        mode_row.addWidget(self.cmb_readout_mode)
        mode_row.addStretch(1)
        lay_cam.addLayout(mode_row, 1, 2, 1, 2)

        # ROI spinboxes — value changes immediately redraw ROI rectangle
        lay_cam.addWidget(QLabel("X:"), 2, 0)
        self.spn_roi_x0 = QSpinBox()
        self.spn_roi_x0.setMinimumWidth(60)
        self.spn_roi_x0.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_roi_x0.setRange(0, 2496)
        self.spn_roi_x0.setSingleStep(4)
        self.spn_roi_x0.setValue(0)
        self.spn_roi_x0.setKeyboardTracking(False)
        self.spn_roi_x0.setToolTip("ROI X Start (0–2496, 4-px steps)")
        self.spn_roi_x0.valueChanged.connect(self._on_roi_x0_changed)
        lay_cam.addWidget(self.spn_roi_x0, 2, 1)

        self.spn_roi_x1 = QSpinBox()
        self.spn_roi_x1.setMinimumWidth(60)
        self.spn_roi_x1.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_roi_x1.setRange(64, 2560)
        self.spn_roi_x1.setSingleStep(4)
        self.spn_roi_x1.setValue(2560)
        self.spn_roi_x1.setKeyboardTracking(False)
        self.spn_roi_x1.setToolTip("ROI X End (64–2560, 4-px steps)")
        self.spn_roi_x1.valueChanged.connect(self._on_roi_x1_changed)
        lay_cam.addWidget(self.spn_roi_x1, 2, 2, 1, 2)

        self.lbl_roi_y_axis = QLabel("Y:")
        lay_cam.addWidget(self.lbl_roi_y_axis, 3, 0)
        self.spn_roi_y0 = QSpinBox()
        self.spn_roi_y0.setMinimumWidth(60)
        self.spn_roi_y0.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_roi_y0.setRange(0, 2160)
        self.spn_roi_y0.setValue(0)
        self.spn_roi_y0.setKeyboardTracking(False)
        self.spn_roi_y0.setToolTip("ROI Y start in sensor pixels.")
        self.spn_roi_y0.valueChanged.connect(self._on_roi_y0_changed)
        lay_cam.addWidget(self.spn_roi_y0, 3, 1)

        self.spn_roi_y1 = QSpinBox()
        self.spn_roi_y1.setMinimumWidth(60)
        self.spn_roi_y1.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_roi_y1.setRange(0, 2160)
        self.spn_roi_y1.setValue(2160)
        self.spn_roi_y1.setKeyboardTracking(False)
        self.spn_roi_y1.setToolTip("ROI Y end in sensor pixels (exclusive).")
        self.spn_roi_y1.valueChanged.connect(self._on_roi_y1_changed)
        lay_cam.addWidget(self.spn_roi_y1, 3, 2, 1, 2)

        self.lbl_roi_hint = QLabel()
        self.lbl_roi_hint.setWordWrap(True)
        self.lbl_roi_hint.setStyleSheet("font-size: 9px; color: #6c757d; font-style: italic;")
        lay_cam.addWidget(self.lbl_roi_hint, 4, 0, 1, 4)
        self._update_roi_constraint_ui()

        roi_btn_row = QHBoxLayout()
        roi_btn_row.setSpacing(4)
        self.btn_apply_roi = QPushButton("Show ROI")
        self.btn_apply_roi.setMinimumWidth(70)
        self.btn_apply_roi.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.btn_apply_roi.setStyleSheet("QPushButton { padding: 5px; font-weight: bold; }")
        self.btn_apply_roi.setToolTip("Zoom the display to X/Y. Measurement uses X/Y automatically.")
        self.btn_apply_roi.clicked.connect(self._apply_roi)
        roi_btn_row.addWidget(self.btn_apply_roi)

        self.btn_full_sensor = QPushButton("Full Sensor")
        self.btn_full_sensor.setMinimumWidth(80)
        self.btn_full_sensor.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.btn_full_sensor.setStyleSheet("QPushButton { padding: 5px; }")
        self.btn_full_sensor.clicked.connect(self._reset_full_sensor)
        roi_btn_row.addWidget(self.btn_full_sensor)

        self.btn_draw_roi = QPushButton("Draw ROI")
        self.btn_draw_roi.setMinimumWidth(70)
        self.btn_draw_roi.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.btn_draw_roi.setCheckable(True)
        self.btn_draw_roi.setStyleSheet("QPushButton { padding: 5px; }")
        self.btn_draw_roi.setToolTip("Drag a rectangle on the image to select ROI.")
        self.btn_draw_roi.toggled.connect(self._toggle_draw_roi)
        roi_btn_row.addWidget(self.btn_draw_roi)

        lay_cam.addLayout(roi_btn_row, 5, 0, 1, 4)
        right_pane.addWidget(grp_camera)

        # --- Group 1b: TC motor position and manual moves ------------------
        # The motor connects together with the camera (GO).
        grp_motor = QGroupBox("TC Motor")
        lay_motor = QGridLayout(grp_motor)
        lay_motor.setSpacing(4)
        lay_motor.setContentsMargins(6, 8, 6, 6)

        self.lbl_motor_status = QLabel("—")
        self.lbl_motor_status.setStyleSheet(
            ".QLabel { font-size: 18px; font-weight: bold; padding: 0px 6px;"
            " background: white; border: 1px solid #c8c8c8; border-radius: 3px; }"
        )
        self.lbl_motor_status.setToolTip("TC motor position (mm), read back from the controller.")
        self.lbl_motor_status.setFixedWidth(140)
        lbl_position = QLabel("Current TCS position")
        lbl_position.setStyleSheet("font-weight: bold;")
        lay_motor.addWidget(lbl_position, 0, 0)
        lay_motor.addWidget(self.lbl_motor_status, 1, 0)
        self.lbl_motor_state = QLabel("Connects with the camera (GO)")
        self.lbl_motor_state.setStyleSheet("font-size: 11px; color: #6c757d;")
        lay_motor.addWidget(self.lbl_motor_state, 0, 1, 1, 3)
        self.btn_motor_connect = QPushButton("Reconnect motor")
        self.btn_motor_connect.setToolTip(
            "The TC motor connects automatically with the camera. Use this "
            "only to retry after a failed motor connection. Connecting never moves it."
        )
        self.btn_motor_connect.clicked.connect(self._reconnect_motor)
        lay_motor.addWidget(self.btn_motor_connect, 0, 4, 1, 3, alignment=Qt.AlignmentFlag.AlignRight)

        self.spn_motor_target = QDoubleSpinBox()
        self.spn_motor_target.setDecimals(4)
        self.spn_motor_target.setRange(-999.0, 999.0)  # out of range: a message, see _move_motor
        self.spn_motor_target.setKeyboardTracking(False)
        self.spn_motor_target.setMinimumWidth(100)
        self.spn_motor_target.setToolTip("Absolute target in mm, between 0 and 40.")
        lay_motor.addWidget(self.spn_motor_target, 1, 1)
        self.btn_motor_move = QPushButton("GoTo")
        self.btn_motor_move.setToolTip("Move the TC motor to the target; arrival is confirmed by readback.")
        self.btn_motor_move.clicked.connect(lambda: self._move_motor(target_mm=self.spn_motor_target.value()))
        lay_motor.addWidget(self.btn_motor_move, 1, 2)

        lay_motor.addWidget(QLabel("Step:"), 1, 3, alignment=Qt.AlignmentFlag.AlignRight)
        self.spn_motor_step = QDoubleSpinBox()
        self.spn_motor_step.setDecimals(4)
        self.spn_motor_step.setRange(0.0001, 1.0)
        self.spn_motor_step.setValue(0.0100)
        self.spn_motor_step.setSingleStep(0.001)
        self.spn_motor_step.setKeyboardTracking(False)
        self.spn_motor_step.setMinimumWidth(90)
        # No arrows in the box: the only up/down pair is the one that moves the motor.
        self.spn_motor_step.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.spn_motor_step.setToolTip("Step size for the ▲ and ▼ buttons (mm). Type a value.")
        lay_motor.addWidget(self.spn_motor_step, 1, 4)
        self.btn_motor_plus = QPushButton("▲")
        self.btn_motor_plus.setFixedWidth(34)
        self.btn_motor_plus.setToolTip("Move the motor one step toward larger mm.")
        self.btn_motor_plus.clicked.connect(lambda: self._move_motor(delta_mm=self.spn_motor_step.value()))
        lay_motor.addWidget(self.btn_motor_plus, 1, 5)
        self.btn_motor_minus = QPushButton("▼")
        self.btn_motor_minus.setFixedWidth(34)
        self.btn_motor_minus.setToolTip("Move the motor one step toward smaller mm.")
        self.btn_motor_minus.clicked.connect(lambda: self._move_motor(delta_mm=-self.spn_motor_step.value()))
        lay_motor.addWidget(self.btn_motor_minus, 1, 6)
        lay_motor.setColumnStretch(3, 1)
        self._motor_move_controls = (self.spn_motor_target, self.btn_motor_move, self.spn_motor_step,
                                     self.btn_motor_minus, self.btn_motor_plus)
        right_pane.addWidget(grp_motor)

        # --- Group 2: Experiment Parameters --------------------------------
        grp_exp = QGroupBox("Experiment Parameters")
        lay_exp = QGridLayout(grp_exp)
        lay_exp.setSpacing(4)
        lay_exp.setContentsMargins(6, 8, 6, 6)

        # Six equal columns: Start | End share the first row, Step size | Number of steps | Tests the second.
        lay_exp.addWidget(QLabel("Start:"), 0, 0, 1, 3)
        self.spn_start_val = QDoubleSpinBox()
        self.spn_start_val.setMinimumWidth(95)
        self.spn_start_val.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_start_val.setRange(-1e6, 1e6)
        self.spn_start_val.setDecimals(4)
        self.spn_start_val.setValue(0.0)
        self.spn_start_val.setToolTip(
            "First position in mm. GO sets it to where the TC motor is, unless you already changed Start or End.")
        self.spn_start_val.valueChanged.connect(self._on_start_val_changed)
        lay_exp.addWidget(self.spn_start_val, 1, 0, 1, 3)

        lay_exp.addWidget(QLabel("End:"), 0, 3, 1, 3)
        self.spn_end_val = QDoubleSpinBox()
        self.spn_end_val.setMinimumWidth(95)
        self.spn_end_val.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_end_val.setRange(-1e6, 1e6)
        self.spn_end_val.setDecimals(4)
        self.spn_end_val.setValue(0.4500)
        self.spn_end_val.valueChanged.connect(self._on_end_val_changed)
        lay_exp.addWidget(self.spn_end_val, 1, 3, 1, 3)

        lay_exp.addWidget(QLabel("Step size:"), 2, 0, 1, 2)
        self.spn_step_size = QDoubleSpinBox()
        self.spn_step_size.setMinimumWidth(95)
        self.spn_step_size.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_step_size.setRange(-1e6, 1e6)
        self.spn_step_size.setDecimals(4)
        self.spn_step_size.setValue(0.0500)
        self.spn_step_size.valueChanged.connect(self._on_step_size_changed)
        lay_exp.addWidget(self.spn_step_size, 3, 0, 1, 2)

        lay_exp.addWidget(QLabel("Number of steps:"), 2, 2, 1, 2)
        self.spn_num_steps = QSpinBox()
        self.spn_num_steps.setMinimumWidth(70)
        self.spn_num_steps.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.spn_num_steps.setRange(1, 100000)
        self.spn_num_steps.setValue(10)
        self.spn_num_steps.valueChanged.connect(self._on_num_steps_changed)
        lay_exp.addWidget(self.spn_num_steps, 3, 2, 1, 2)

        # TEMPORARY: scan bring-up tests; remove with scan_phase_tests.py.
        self.btn_scan_tests = QPushButton("Tests")
        self.btn_scan_tests.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.btn_scan_tests.setToolTip("Temporary scan tests: ROI speed, benchmark, motor settle and saved-data checks.")
        self.btn_scan_tests.clicked.connect(self._open_scan_phase_tests)
        lay_exp.addWidget(self.btn_scan_tests, 3, 4, 1, 2)

        self.lbl_scan_progress = QLabel()  # filled by _show_scan_progress
        self.lbl_scan_progress.setStyleSheet(
            "font-weight: bold; font-size: 12px; color: #0d6efd;"
        )
        self.lbl_scan_progress.setWordWrap(True)
        lay_exp.addWidget(self.lbl_scan_progress, 4, 0, 1, 6)
        for column in range(6):
            lay_exp.setColumnStretch(column, 1)

        scan_btn_row = QHBoxLayout()
        scan_btn_row.setSpacing(4)
        self.btn_take_measurement = QPushButton("Take Measurement")
        self.btn_take_measurement.setStyleSheet(
            "QPushButton { font-weight: bold; font-size: 12px; background-color: #0d6efd; color: white; padding: 6px; }"
        )
        self.btn_take_measurement.setToolTip(
            "Start the scan. The TC motor moves to Start at once, from wherever it is, and then to "
            "each step in mm. Arrival is confirmed, it settles for the lab-wide settle time and the "
            "position is read back before and after every step's recording.\n"
            "To record at one position only, use 1 step."
        )
        # Pressing the button must not leave an exposure box that is being edited:
        # that starts the change and locks the input before the click is complete.
        # _on_take_measurement_clicked leaves the box instead.
        self.btn_take_measurement.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.btn_take_measurement.clicked.connect(self._on_take_measurement_clicked)
        scan_btn_row.addWidget(self.btn_take_measurement, stretch=3)

        self.btn_cut_measurement = QPushButton("Cut")
        self.btn_cut_measurement.setStyleSheet(
            "QPushButton { font-weight: bold; font-size: 11px; background-color: #6c757d; color: white; padding: 6px; }"
        )
        # Keep its place empty when hidden: otherwise Take Measurement widens into it, and
        # the second click of a double-click on Cut would start the motor.
        cut_policy = self.btn_cut_measurement.sizePolicy()
        cut_policy.setRetainSizeWhenHidden(True)
        self.btn_cut_measurement.setSizePolicy(cut_policy)
        self.btn_cut_measurement.setVisible(False)
        self.btn_cut_measurement.clicked.connect(self._cut_measurement)
        scan_btn_row.addWidget(self.btn_cut_measurement, stretch=1)

        lay_exp.addLayout(scan_btn_row, 5, 0, 1, 6)
        right_pane.addWidget(grp_exp)

        # --- Group 3: Data Storage & Log (Compact log window) -------------
        grp_storage = QGroupBox("Storage & Log")
        lay_storage = QVBoxLayout(grp_storage)
        lay_storage.setSpacing(4)
        lay_storage.setContentsMargins(6, 8, 6, 6)

        store_grid = QGridLayout()
        store_grid.setSpacing(4)

        store_grid.addWidget(QLabel("Folder:"), 0, 0)
        self.txt_storage_dir = QLineEdit(str(self.scan_manager.storage_dir))
        self.txt_storage_dir.editingFinished.connect(self._on_storage_dir_edited)
        store_grid.addWidget(self.txt_storage_dir, 0, 1)

        self.btn_browse = QPushButton("Browse")
        self.btn_browse.clicked.connect(self._browse_directory)

        self.btn_open_folder = QPushButton("Open")
        self.btn_open_folder.clicked.connect(self._open_storage_folder)

        self.btn_fundamental_analysis = QPushButton("Fundamental Analysis")
        self.btn_fundamental_analysis.setToolTip("Open the dedicated data-analysis window.")
        self.btn_fundamental_analysis.clicked.connect(self._open_fundamental_analysis)

        folder_buttons = QHBoxLayout()
        folder_buttons.setSpacing(4)
        folder_buttons.addWidget(self.btn_browse)
        folder_buttons.addWidget(self.btn_open_folder)
        folder_buttons.addStretch(1)
        folder_buttons.addWidget(self.btn_fundamental_analysis)
        self.diagnostics_window = build_diagnostics_window(self)
        self.btn_diagnostics = QPushButton("Diagnostics…")
        self.btn_diagnostics.clicked.connect(self._show_diagnostics)
        folder_buttons.addWidget(self.btn_diagnostics)
        store_grid.addLayout(folder_buttons, 1, 0, 1, 2)

        store_grid.addWidget(QLabel("Header:"), 2, 0)
        self.txt_file_header = QLineEdit("HHG Scan")
        store_grid.addWidget(self.txt_file_header, 2, 1)

        store_grid.addWidget(QLabel("Param:"), 3, 0)
        self.txt_scan_param = QLineEdit("Delay Stage (mm)")
        self.txt_scan_param.textChanged.connect(lambda _: self._update_progress_display())
        store_grid.addWidget(self.txt_scan_param, 3, 1)

        lay_storage.addLayout(store_grid)

        # Greatly reduced height for activity log so it doesn't take over vertical space
        self.txt_activity_log = QTextEdit()
        self.txt_activity_log.document().setMaximumBlockCount(2000)
        self.txt_activity_log.setReadOnly(True)
        self.txt_activity_log.setStyleSheet("font-family: Consolas, monospace; font-size: 10px;")
        self.txt_activity_log.setFixedHeight(60)
        lay_storage.addWidget(self.txt_activity_log)

        right_pane.addWidget(grp_storage)
        right_pane.addStretch(1)

        root_layout.addWidget(self.control_panel)

        self._update_progress_display()
        self._refresh_motor_controls()

    def _build_scan_metadata_group(self) -> QGroupBox:
        """Build the LabVIEW "Scan metadata" box: free text saved with every measurement.

        Same field names and order as the LabVIEW front panel. When a
        measurement starts, each value is written as a ``meta_*`` root
        attribute in every step file and once in the folder's
        ``scan_metadata.txt``. The fields are locked while a scan runs.
        """
        group = QGroupBox("Scan metadata")
        group.setFixedWidth(636)
        # Each label is a small tag joined to the left of its box, drawn in the
        # same colours as the Pixel Intensity Metrics bar above it. The boxes get
        # the same fine outline instead of the native style's dark underline.
        group.setStyleSheet(
            "QLabel#scanMetadataTag { background: #f8f9fa; color: #212529; font-weight: bold;"
            " border: 1px solid #dee2e6; border-right: none;"
            " border-top-left-radius: 3px; border-bottom-left-radius: 3px; padding: 0 6px; }"
            "QLineEdit, QPlainTextEdit { background: #ffffff; border: 1px solid #dee2e6; }"
            "QLineEdit { border-top-right-radius: 3px; border-bottom-right-radius: 3px; padding: 1px 3px; }"
            "QPlainTextEdit { border-radius: 3px; }"
            "QLineEdit:focus, QPlainTextEdit:focus { border-color: #86b7fe; }"
            "QLineEdit:disabled, QPlainTextEdit:disabled { background: #f1f3f5; color: #6c757d; }"
        )
        grid = QGridLayout(group)
        # No spacing, so each tag touches its box; columns 2 and 5 are the gaps.
        grid.setHorizontalSpacing(0)
        grid.setVerticalSpacing(2)
        grid.setContentsMargins(6, 8, 6, 6)

        self.scan_metadata_inputs: dict[str, QLineEdit | QPlainTextEdit] = {}
        single_line = [field for field in SCAN_METADATA_FIELDS if not field.multiline]
        rows = (len(single_line) + 1) // 2
        # Two tag/box columns (LabVIEW order runs down the first, then the
        # second); Comments fills the last column. Grid columns:
        # 0 tag, 1 box, 2 gap, 3 tag, 4 box, 5 gap, 6 Comments.
        for index, field in enumerate(single_line):
            row, column = index % rows, (index // rows) * 3
            edit = QLineEdit()
            edit.setToolTip(f"Saved as {field.attribute} in every step file and in {SIDECAR_NAME}.")
            label = QLabel(field.label)
            label.setObjectName("scanMetadataTag")
            label.setBuddy(edit)
            grid.addWidget(label, row, column)
            grid.addWidget(edit, row, column + 1)
            self.scan_metadata_inputs[field.key] = edit
        for field in SCAN_METADATA_FIELDS:
            if not field.multiline:
                continue
            box = QPlainTextEdit()
            box.setTabChangesFocus(True)
            # The grid rows set its height, not the editor's large default size.
            box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
            box.setToolTip(f"Saved as {field.attribute} in every step file and in {SIDECAR_NAME}.")
            grid.addWidget(QLabel(field.label), 0, 6)
            grid.addWidget(box, 1, 6, rows - 1, 1)
            self.scan_metadata_inputs[field.key] = box
        grid.setColumnMinimumWidth(2, 10)
        grid.setColumnMinimumWidth(5, 10)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(4, 3)
        grid.setColumnStretch(6, 4)
        return group

    def _scan_metadata_values(self) -> dict[str, str]:
        """Current Scan metadata text, keyed like ``SCAN_METADATA_FIELDS``."""
        return {
            key: widget.toPlainText() if isinstance(widget, QPlainTextEdit) else widget.text()
            for key, widget in self.scan_metadata_inputs.items()
        }

    def _restore_scan_metadata(self) -> None:
        """Fill the Scan metadata fields with the values of the last measurement."""
        if self._metadata_settings is None:
            return
        for key, widget in self.scan_metadata_inputs.items():
            value = str(self._metadata_settings.value(f"scan_metadata/{key}", "") or "")
            if isinstance(widget, QPlainTextEdit):
                widget.setPlainText(value)
            else:
                widget.setText(value)

    def _remember_scan_metadata(self, values: dict[str, str]) -> None:
        """Remember the values a measurement started with, for the next session."""
        if self._metadata_settings is None:
            return
        for key, value in values.items():
            self._metadata_settings.setValue(f"scan_metadata/{key}", value)
        self._metadata_settings.sync()

    def _remembered_readout_mode(self) -> Optional[ReadoutMode]:
        """Return the shutter mode the camera was left in last session, if known."""
        if self._metadata_settings is None:
            return None
        name = str(self._metadata_settings.value("camera/last_readout_mode", "") or "")
        return ReadoutMode.__members__.get(name)

    def _remember_readout_mode(self, mode: ReadoutMode) -> None:
        """Keep the camera's shutter mode for display while disconnected.

        Only for display: the next connection still reads the camera and never
        switches its mode because of this value.
        """
        self._known_readout_mode = mode
        if self._metadata_settings is None:
            return
        self._metadata_settings.setValue("camera/last_readout_mode", mode.name)
        self._metadata_settings.sync()

    def _show_diagnostics(self) -> None:
        """Show and raise the reusable diagnostics window without blocking live acquisition."""
        self.diagnostics_window.show()
        self.diagnostics_window.raise_()
        self.diagnostics_window.activateWindow()

    # =========================================================================
    # TC motor
    # =========================================================================
    def _scan_running(self) -> bool:
        return self.active_scan_task is not None and self.active_scan_task.isRunning()

    def _disk_test_running(self) -> bool:
        """True while the Tests dialog's disk speed or stress test writes to the data drive."""
        dialog = self._phase_dialog
        tabs = getattr(dialog, "saving_tests", None) if dialog is not None else None
        return bool(tabs is not None and tabs.is_busy())

    def _refresh_motor_controls(self) -> None:
        """Retry only when the camera is connected but the motor is not; moves only when idle."""
        idle = self.active_motor_task is None and self.active_scan_task is None
        self.btn_motor_connect.setEnabled(idle and self.motor is None and self.camera.is_connected)
        # Param does not apply to a motor scan; editing it would drop a paused one.
        self.txt_scan_param.setReadOnly(
            self._run_moves_motor and (self._paused_step is not None or self.active_scan_task is not None))
        # A paused (resumable) scan also blocks manual moves, as it blocks the tests.
        can_move = idle and self.motor is not None and self._paused_step is None
        for control in self._motor_move_controls:
            control.setEnabled(can_move)

    def _show_motor_status(self, status=None, note: str = "") -> None:
        """Show the position (mm) in the TC Motor group and the controller state next to it."""
        if self.motor is None:
            self.lbl_motor_status.setText("—")
            self.lbl_motor_state.setText(f"Not connected{note}")
            return
        state = ""
        if status is not None and status.position_mm is not None:
            self._keep_motor_position(status.position_mm)
            state = str(status.state)
        if self._motor_position_mm is not None:
            # Shown without a unit by lab choice; the value is in mm.
            self.lbl_motor_status.setText(f"{self._motor_position_mm:.4f}")
        else:
            self.lbl_motor_status.setText("—")
        if state or note:
            self.lbl_motor_state.setText(f"{state or 'Connected'}{note}")

    def _move_motor(self, *, target_mm: Optional[float] = None, delta_mm: Optional[float] = None) -> None:
        """Move the TC motor to ``target_mm`` or by ``delta_mm`` (mm) in a worker thread.

        The sequencer validates the target against the motor's limits (lab
        profile, between 0 and 40 mm), confirms arrival by two agreeing READY readbacks and
        holds the lab-wide settle time; the position updates live while it moves.
        A STOP latched by an earlier failed or aborted move is acknowledged here,
        as a scan start does, because this runs only from an explicit click; the
        sequencer refuses that while the motor still reports motion.
        """
        if self.motor is None or self.active_scan_task is not None or self._paused_step is not None:
            return
        motor = self.motor
        target = target_mm
        if delta_mm is not None and self._motor_position_mm is not None:
            target = self._motor_position_mm + delta_mm
        problem = motor.limits.target_problem(target) if target is not None else None
        if problem:
            self._append_log(f"[MOTOR] Not moved: {problem}.")
            QMessageBox.warning(self, "TC motor", problem)
            return
        if delta_mm is None:
            label, describe = "Move motor", f"to {target_mm:.4f} mm"
        else:
            label, describe = "Step motor", f"by {delta_mm:+.4f} mm"

        def move(report):
            if motor.communication_uncertain:
                raise RuntimeError("TC motor communication is uncertain; reconnect it before moving.")
            acknowledged = motor.stop_requested
            if acknowledged:
                motor.acknowledge_stop()
            if delta_mm is None:
                status = motor.move_to(target_mm, timeout_s=MOTOR_MOVE_TIMEOUT_S, on_status=report)
            else:
                status = motor.move_relative(delta_mm, timeout_s=MOTOR_MOVE_TIMEOUT_S, on_status=report)
            return status, acknowledged

        def arrived(result) -> None:
            status, acknowledged = result
            if acknowledged:
                self._append_log("[MOTOR] An earlier latched STOP was acknowledged by this manual move.")
            self._show_motor_status(status)
            self._append_log(f"[MOTOR] Moved {describe}; now at {self._motor_position_mm:.4f} mm.")

        if self._start_motor_task(move, label, arrived, on_progress=self._show_motor_status):
            self.lbl_motor_state.setText("Moving…")
            self._append_log(f"[MOTOR] Moving {describe}...")

    def _start_motor_task(self, call, label: str, on_success, on_progress=None) -> bool:
        if self.active_motor_task is not None or self._scan_running():
            self._append_log(f"[MOTOR] Busy; {label} not started.")
            return False

        def exclusive(*args):
            with self._motor_gate:
                return call(*args)

        task = MotorCallTask(exclusive, label, with_progress=on_progress is not None)
        if on_progress is not None:
            task.progress.connect(on_progress)
        task.succeeded.connect(on_success)
        task.failed.connect(lambda error, label=label: self._on_motor_task_failed(label, error))
        task.finished.connect(self._on_motor_task_finished)
        self.active_motor_task = task
        self._refresh_motor_controls()
        task.start()
        return True

    def _on_motor_task_failed(self, label: str, error: str) -> None:
        self._append_log(f"[MOTOR ERROR] {label}: {error}")
        if self._closing or label.startswith("Disconnect"):
            # Never retry a release forever; closing the program releases the port.
            self.motor = None
        if label.startswith("Connect"):
            note = " (connection failed; see log)"
        elif label in ("Move motor", "Step motor"):
            note = MOVE_FAILED_NOTE
            # The stage may have stopped short of the target: read it back once the task is free.
            self._reread_after_failed_move = True
        else:
            note = ""
        self._show_motor_status(note=note)

    def _on_motor_task_finished(self) -> None:
        task, self.active_motor_task = self.active_motor_task, None
        self._motor_poll_failed = False
        if task is not None:
            task.deleteLater()
        self._refresh_motor_controls()
        connect_again, self._pending_motor_connect = self._pending_motor_connect, False
        if self._closing:
            self.close()
        elif self._pending_motor_disconnect:
            self._reread_after_failed_move = False
            self._pending_motor_disconnect = False
            self._disconnect_motor()
        elif self._reread_after_failed_move:
            self._reread_after_failed_move = False
            self._read_motor_position(note=MOVE_FAILED_NOTE)
        elif connect_again and self.motor is None:
            self._connect_motor()
        if self._measure_when_motor_ready and self.active_motor_task is None:
            QTimer.singleShot(0, self._start_waiting_measurement)

    def _start_waiting_measurement(self) -> None:
        """Start the measurement that was waiting for the motor (never stop one)."""
        if self._measure_when_motor_ready and self._scan_running():
            # E.g. an ROI speed test was started meanwhile. The motor must not start
            # moving when that ends, long after the click.
            self._measure_when_motor_ready = False
            self._append_log("[SCAN] The measurement waiting for the TC motor was dropped: another recording "
                             "is running. Click again when it ends.")
            return
        if (not self._measure_when_motor_ready or self.active_motor_task is not None or self._closing
                or not self.camera.is_connected or self.active_scan_task is not None):
            return
        if (self._configuration_busy() or self.active_preview_task is not None
                or QApplication.activeModalWidget() is not None):
            # A camera setting is being applied, or another question is open.
            QTimer.singleShot(100, self._start_waiting_measurement)
            return
        self._measure_when_motor_ready = False
        self._toggle_measurement_scan()

    def _connect_motor(self) -> None:
        """Connect the TC motor (called whenever the camera connects).

        COM21 with the lab safety profile, in a worker. A failure is logged; the
        camera stays usable and TC motor scans are refused until 'Reconnect
        motor' succeeds.
        """
        if self.motor is not None or self.active_motor_task is not None:
            # Camera reconnected during a motor command: keep the motor, or connect
            # it again if that command was its release (_on_motor_task_finished).
            self._pending_motor_disconnect = False
            self._pending_motor_connect = self.active_motor_task is not None
            return

        def connect():
            sequencer = create_scan_motor()
            return sequencer, sequencer.snapshot()

        self._append_log("[MOTOR] Connecting the physical TC motor on COM21 with the lab profile (no motion)...")
        self.lbl_motor_state.setText("Connecting…")
        self._start_motor_task(connect, "Connect motor",
                               lambda result: self._on_motor_connected(*result))

    def _reconnect_motor(self) -> None:
        if self._camera_session:
            self._connect_motor()

    def _disconnect_motor(self) -> None:
        """Release the motor (confirmed standstill) in a worker."""
        self._pending_motor_connect = False
        self._measure_when_motor_ready = False
        if self.active_motor_task is not None:
            # A manual move, a connection or another motor call is running: release once it ends.
            self._pending_motor_disconnect = True
            self._append_log("[MOTOR] Disconnect waits for the current motor command to finish.")
            return
        if self.motor is None:
            return
        self._start_motor_task(self.motor.disconnect, "Disconnect motor", self._on_motor_disconnected)

    def _on_motor_connected(self, sequencer, status) -> None:
        self.motor = sequencer
        limits = sequencer.limits
        self._append_log(
            f"[MOTOR] Connected (physical); motion allowed within "
            f"{limits.range_text()}; at {status.position_mm:.4f} mm."
        )
        self.spn_motor_target.setValue(status.position_mm)
        self._open_start_at_motor(status.position_mm)
        self._show_motor_status(status)
        self._refresh_motor_controls()

    def _on_motor_disconnected(self, uncertain) -> None:
        self.motor, self._motor_position_mm, self._motor_position_read_utc = None, None, None
        note = " Release could not be fully verified; check the stage." if uncertain else ""
        self._append_log(f"[MOTOR] Disconnected.{note}")
        self._show_motor_status()
        self._refresh_motor_controls()

    def _keep_motor_position(self, position_mm: float) -> None:
        """Remember a position (mm) the motor just reported, and when."""
        self._motor_position_mm = float(position_mm)
        self._motor_position_read_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self._motor_position_read_at = perf_counter()

    def _standing_motor(self) -> dict:
        """Where the TC motor stands (mm), for a measurement that does not move it.

        Uses the last reading of the shown position, refreshed every
        ``MOTOR_POSITION_REFRESH_MS`` until the measurement starts, so asking
        the motor again would only cost time. A position that no longer
        updates (``MOTOR_POSITION_STALE_S``) is not passed off as the current one.
        """
        if self.motor is None:
            return {"position_mm": None, "note": "TC motor not connected"}
        if self._motor_position_mm is None:
            return {"position_mm": None, "note": "the TC motor has not reported a position"}
        old = perf_counter() - self._motor_position_read_at > MOTOR_POSITION_STALE_S
        problem = ("was busy" if self.active_motor_task is not None else
                   "stopped answering" if self._motor_poll_failed or self.motor.communication_uncertain or old else "")
        if problem:
            return {"position_mm": None, "read_utc": self._motor_position_read_utc,
                    "note": f"the TC motor {problem}; last known position {self._motor_position_mm:.5f} mm"}
        return {"position_mm": self._motor_position_mm, "read_utc": self._motor_position_read_utc}

    def _read_motor_position(self, note: str = "") -> None:
        if self.motor is None:
            return
        self._start_motor_task(self.motor.snapshot, "Read motor position",
                               lambda status: self._show_motor_status(status, note))

    def _poll_motor_position(self) -> None:
        """Refresh the shown position (mm) while nothing else uses the motor.

        Runs when idle, in live view and in a measurement that does not move the
        motor. A motor scan, benchmark or long scan owns the motor and reports
        its own readings. It never commands a move; as with every status read,
        the driver stops the stage if it finds it moving unexpectedly.
        """
        scan = self.active_scan_task
        if (self.motor is None or self._closing or self.active_motor_task is not None
                or self._motor_poll_task is not None or self._motor_poll_failed
                or (scan is not None and (type(scan) is not ScanSequenceTask or scan.motor is not None))
                or self.motor.communication_uncertain):
            return
        motor = self.motor

        def read():
            if not self._motor_gate.acquire(blocking=False):
                return None
            try:
                return motor.snapshot()
            finally:
                self._motor_gate.release()

        def shown(status) -> None:
            if status is None or self.motor is not motor or self.active_motor_task is not None:
                return
            if status.position_mm is None or status.error_code or not (status.is_ready or status.is_moving):
                # A latched fault comes back as a status, not as an exception.
                failed(f"{status.state} (state {status.state_code}, error {status.error_code:#x}). "
                       "Press Disconnect, then GO, to reconnect the motor.")
                return
            self._keep_motor_position(status.position_mm)
            self.lbl_motor_status.setText(f"{self._motor_position_mm:.4f}")
            if MOVE_FAILED_NOTE not in self.lbl_motor_state.text():  # that note must stay readable
                self.lbl_motor_state.setText(str(status.state))

        def failed(error: str) -> None:
            if self.motor is motor:
                self._motor_poll_failed = True  # until the next motor command
                self._append_log(f"[MOTOR ERROR] Position no longer updates: {error}")
                if MOVE_FAILED_NOTE not in self.lbl_motor_state.text():
                    self._show_motor_status(note=" (position not updating; see log)")

        task = MotorCallTask(read, "Refresh motor position")
        task.succeeded.connect(shown)
        task.failed.connect(failed)
        task.finished.connect(self._on_motor_poll_finished)
        self._motor_poll_task = task
        task.start()

    def _on_motor_poll_finished(self) -> None:
        task, self._motor_poll_task = self._motor_poll_task, None
        if task is not None:
            task.deleteLater()

    def _on_motor_step_recorded(self, step_idx: int, meta: dict) -> None:
        """Log both readbacks for every recorded step and flag drift."""
        before = meta.get("motor_position_before_acquisition_mm", float("nan"))
        after = meta.get("motor_position_after_acquisition_mm", float("nan"))
        drift_um = meta.get("motor_drift_during_acquisition_mm", float("nan")) * 1000
        flag = "  ** DRIFT FLAGGED **" if meta.get("motor_drift_exceeded") else ""
        recoveries = meta.get("motor_reply_recoveries_during_step", -1)
        retries = f", {recoveries} serial re-asks" if recoveries and recoveries > 0 else ""
        self._append_log(
            f"[MOTOR] Step {step_idx + 1}: {before:.5f} -> {after:.5f} mm (drift {drift_um:+.2f} µm), "
            f"move+settle {meta.get('motor_move_confirm_settle_s', float('nan')):.3f} s{retries}{flag}"
        )
        if after == after:  # not NaN
            self._keep_motor_position(after)
            self._show_motor_status()

    def _launch_analysis_script(
        self, script_name: str, input_path: Path, extra_args: Optional[list[str]] = None
    ) -> None:
        """Run a GUI analysis script asynchronously, leaving the acquisition UI responsive."""
        script_path = project_root() / "scripts" / script_name
        if not script_path.is_file():
            QMessageBox.warning(self, "Analysis Tool Missing", f"Could not find analysis script:\n{script_path}")
            return

        process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONPATH", str(project_root() / "src") + os.pathsep + environment.value("PYTHONPATH"))
        process.setProcessEnvironment(environment)
        process.setProgram(sys.executable)
        process.setArguments([str(script_path), str(input_path), *(extra_args or [])])
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.readyReadStandardOutput.connect(
            lambda proc=process: self._read_analysis_output(proc)
        )
        process.finished.connect(
            lambda exit_code, _status, proc=process, name=script_name:
                self._on_analysis_finished(proc, name, exit_code)
        )
        process.errorOccurred.connect(
            lambda error, proc=process, name=script_name:
                self._on_analysis_process_error(proc, name, error)
        )
        self._analysis_processes.append(process)
        self._append_log(f"[ANALYSIS] Starting {script_name} for {input_path}.")
        process.start()

    def _read_analysis_output(self, process: QProcess) -> None:
        """Forward child-process output into the existing activity log."""
        output = bytes(process.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
        if output:
            for line in output.splitlines():
                self._append_log(f"[ANALYSIS] {line}")

    def _on_analysis_finished(self, process: QProcess, script_name: str, exit_code: int) -> None:
        """Record the completion status and release the process wrapper."""
        self._read_analysis_output(process)
        status = "completed" if exit_code == 0 else f"failed (exit code {exit_code})"
        self._append_log(f"[ANALYSIS] {script_name} {status}.")
        if process in self._analysis_processes:
            self._analysis_processes.remove(process)
        process.deleteLater()

    def _on_analysis_process_error(self, process: QProcess, script_name: str, error) -> None:
        """Report failed script startup or an unexpected child-process error."""
        self._append_log(f"[ANALYSIS ERROR] {script_name}: {process.errorString()} ({error}).")
        if error == QProcess.ProcessError.FailedToStart:
            if process in self._analysis_processes:
                self._analysis_processes.remove(process)
            process.deleteLater()

    # =========================================================================
    # TEMPORARY scan tests: ROI speed, benchmark, motor settle and
    # saved-data checks (remove with scan_phase_tests.py)
    # =========================================================================
    def _open_scan_phase_tests(self) -> None:
        from .scan_phase_tests import ScanPhaseTestsDialog

        if self._phase_dialog is None:
            self._phase_dialog = ScanPhaseTestsDialog(self)
        self._phase_dialog.show()
        self._phase_dialog.raise_()

    def _benchmark_busy_reason(self) -> str | None:
        """Why a camera + motor benchmark cannot start now, or None when it can."""
        if self._scan_running() or self._paused_step is not None:
            return "Finish or cut the current measurement first."
        if self._disk_test_running():
            return "Wait for the disk test in the Tests dialog to finish (or stop it): it competes for the data drive."
        if not self.camera.is_connected:
            return "Press GO first: the camera and the TC motor connect together."
        if self.motor is None or self._motor_position_mm is None:
            return "The TC motor is not connected. Use 'Reconnect motor' and try again."
        if (self._configuration_busy() or self.active_preview_task is not None or self._hardware_state_unknown
                or self._roi_change_pending or self.active_motor_task is not None):
            return "Wait for the current camera or motor command to finish."
        return None

    def start_benchmark(self, step_sizes_mm, exposures_s, frames_per_step, steps_per_run, trigger_modes) -> bool:
        """Validate, confirm and start the scan benchmark from the motor's current position."""
        from hhg_control.scan.benchmark import BenchmarkConfig

        def refuse(message: str) -> bool:
            self._append_log(f"[BENCHMARK BLOCKED] {message}")
            QMessageBox.information(self, "Benchmark", message)
            return False

        busy = self._benchmark_busy_reason()
        if busy is not None:
            return refuse(busy)
        try:
            config = BenchmarkConfig(
                start_mm=round(self._motor_position_mm, 4), step_sizes_mm=tuple(step_sizes_mm),
                exposures_s=tuple(exposures_s), frames_per_step=tuple(frames_per_step),
                steps_per_run=steps_per_run, trigger_modes=tuple(trigger_modes),
                approach_mm=MOTOR_APPROACH_MM, drift_tolerance_mm=MOTOR_DRIFT_TOLERANCE_MM,
                move_timeout_s=MOTOR_MOVE_TIMEOUT_S,
            )
        except ValueError as exc:
            return refuse(str(exc))
        limits = self.motor.limits
        low, high = config.extent_mm()
        if low < limits.min_position_mm or high > limits.max_position_mm:
            return refuse(f"The benchmark would visit {low:.4f}–{high:.4f} mm, outside the motor limits "
                          f"{limits.range_text()}. Move the stage first.")
        roi = self._entered_roi()
        root = Path(self.txt_storage_dir.text().strip()).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        need = int((roi[2] - roi[0]) * (roi[3] - roi[1]) * 2 * config.total_frames * 1.1) + 100_000_000
        free = shutil.disk_usage(root).free
        if need > free:
            return refuse(f"The benchmark needs about {need / 1024**3:.1f} GiB; only {free / 1024**3:.1f} GiB "
                          "is free. Use fewer frames, steps or values, a smaller ROI, or another drive.")
        triggered = any(mode == TriggerMode.EXTERNAL_EXPOSURE_START for mode in config.trigger_modes)
        answer = QMessageBox.question(
            self, "Run the scan benchmark?",
            f"{len(config.runs)} runs × {config.steps_per_run} steps = {config.total_steps} steps, "
            f"{config.total_frames:,} frames, about {need / 1024**3:.1f} GiB.\n\n"
            "The TC motor will move "
            f"within {low:.4f}–{high:.4f} mm, starting each run from {config.start_mm:.4f} mm."
            + ("\n\nTriggered runs need the external trigger running." if triggered else "")
            + "\n\nStop at any time with STOP. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._append_log("[BENCHMARK] Cancelled before any motion.")
            return False
        if self._is_live_active:
            self._resume_live_after_scan = True
            self._stop_live(after_stop=lambda: self._launch_benchmark(config, root))
        else:
            self._launch_benchmark(config, root)
        return True

    def start_long_scan(self, step_mm: float, recording_fps: float | None = None) -> bool:
        """Validate, confirm and start the "Long scan" benchmark preset (40 steps x 5000 frames).

        Free-running at the exposure in the camera panel (ms) and the entered
        ROI, from the motor's current position in steps of ``step_mm`` (mm).
        Setpoints must lie inside the connected motor's reviewed limits, and
        the folder's drive needs at least 1.2 x the estimated data size free.
        ``recording_fps`` (from an earlier benchmark) only refines the time estimate.
        """
        from hhg_control.scan.benchmark import (LONG_SCAN_DISK_FACTOR, estimate_benchmark, free_space_check,
                                                long_scan_config)

        def refuse(message: str) -> bool:
            self._append_log(f"[LONG SCAN BLOCKED] {message}")
            QMessageBox.information(self, "Long scan", message)
            return False

        busy = self._benchmark_busy_reason()
        if busy is not None:
            return refuse(busy)
        try:
            config = long_scan_config(
                round(self._motor_position_mm, 4), float(step_mm), self.spn_exposure.value() / 1000.0,
                approach_mm=MOTOR_APPROACH_MM, drift_tolerance_mm=MOTOR_DRIFT_TOLERANCE_MM,
                move_timeout_s=MOTOR_MOVE_TIMEOUT_S,
            )
        except ValueError as exc:
            return refuse(str(exc))
        limits = self.motor.limits
        low, high = config.extent_mm()
        if low < limits.min_position_mm or high > limits.max_position_mm:
            return refuse(f"The long scan would visit {low:.4f}–{high:.4f} mm, outside the motor limits "
                          f"{limits.range_text()}. Move the stage or pick a "
                          "smaller step.")
        roi = self._entered_roi()
        root = Path(self.txt_storage_dir.text().strip()).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        estimate = estimate_benchmark(config, roi, recording_fps)
        ok, free = free_space_check(root, estimate["total_bytes"], LONG_SCAN_DISK_FACTOR)
        size = (f"{estimate['total_frames']:,} frames at {roi[2] - roi[0]} x {roi[3] - roi[1]} px = "
                f"{estimate['total_GB']:.1f} GB")
        if not ok:
            return refuse(f"The long scan writes {size}. It needs {LONG_SCAN_DISK_FACTOR:g} x that "
                          f"({LONG_SCAN_DISK_FACTOR * estimate['total_GB']:.1f} GB) free, but only "
                          f"{free / 1e9:.1f} GB is free on {root.anchor or root}. Use a smaller ROI or another drive.")
        minutes = estimate["duration_s"] / 60
        duration = f"{'at least ' if estimate['duration_is_lower_bound'] else 'about '}{minutes:.1f} min"
        answer = QMessageBox.question(
            self, "Run the long scan?",
            f"{config.steps_per_run} steps × {config.runs[0]['frames']:,} frames, free-running, "
            f"{self.spn_exposure.value():g} ms exposure.\n\n{size} ({free / 1e9:.1f} GB free). "
            f"Expected duration {duration}.\n\n"
            "The TC motor will move "
            f"within {low:.4f}–{high:.4f} mm, starting from {config.start_mm:.4f} mm.\n\n"
            "Every step file is kept. Stop at any time with STOP. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._append_log("[LONG SCAN] Cancelled before any motion.")
            return False
        if self._is_live_active:
            self._resume_live_after_scan = True
            self._stop_live(after_stop=lambda: self._launch_benchmark(config, root))
        else:
            self._launch_benchmark(config, root)
        return True

    def _launch_benchmark(self, config, root: Path) -> None:
        from .workers import BenchmarkTask

        if self._closing:
            return
        folder = new_measurement_folder(root, self.txt_file_header.text().strip() or "Benchmark")
        self._configure_writer_memory()
        self._scan_completed_successfully = False
        self._set_ui_scanning_state(is_scanning=True)
        self._append_log(f"[BENCHMARK] {len(config.runs)} runs, {config.total_frames:,} frames -> {folder}")
        task = BenchmarkTask(self.scan_manager, self.motor, config, folder,
                             expected_roi=self._entered_roi(), motor_source="physical",
                             motor_gate=self._motor_gate)
        task.motor_status.connect(self._show_motor_status)
        task.step_started.connect(self._on_scan_step_started)
        task.step_completed.connect(self._on_scan_step_completed)
        task.motor_step_recorded.connect(self._on_motor_step_recorded)
        task.error_occurred.connect(self._on_scan_error)
        task.run_done.connect(self._on_benchmark_run_done)
        task.benchmark_done.connect(self._on_benchmark_done)
        task.finished.connect(self._on_scan_task_finished)
        self.active_scan_task = task
        self._scan_segment_started_at = perf_counter()
        self._scan_requested_roi = self._entered_roi()
        self._scan_final_frame = None
        self._scan_preview_timer.start(100)
        task.start()

    def start_roi_speed_test(self, heights, frames) -> bool:
        """Free-running frame rate per ROI height (camera only, no frames saved); refuses if busy."""
        from .workers import RoiSpeedTask

        def refuse(message: str) -> bool:
            self._append_log(f"[ROI SPEED BLOCKED] {message}")
            QMessageBox.information(self, "ROI speed test", message)
            return False

        if self._scan_running() or self._paused_step is not None:
            return refuse("Finish or cut the current measurement first.")
        if not self.camera.is_connected:
            return refuse("Press GO first to connect the camera.")
        if (self._configuration_busy() or self.active_preview_task is not None or self._hardware_state_unknown
                or self._roi_change_pending):
            return refuse("Wait for the current camera command to finish.")
        if not heights or any(h < 1 for h in heights):
            return refuse("Enter positive ROI heights in rows.")

        def launch() -> None:
            if self._closing:
                return
            self._scan_completed_successfully = False
            self._set_ui_scanning_state(is_scanning=True)
            self._append_log(f"[ROI SPEED] Heights {', '.join(str(h) for h in heights)} rows, "
                             f"{frames} frames each, free-running; no frames are saved.")
            task = RoiSpeedTask(self.scan_manager, heights, frames)
            task.error_occurred.connect(self._on_scan_error)
            task.row_done.connect(self._on_roi_speed_row)
            task.speed_done.connect(self._on_roi_speed_done)
            task.finished.connect(self._on_scan_task_finished)
            self.active_scan_task = task
            self._scan_segment_started_at = perf_counter()
            self._scan_final_frame = None
            task.start()

        if self._is_live_active:
            self._resume_live_after_scan = True
            self._stop_live(after_stop=launch)
        else:
            launch()
        return True

    def _on_roi_speed_row(self, row: dict) -> None:
        self._append_log(f"[ROI SPEED] {row['rows']} rows: {row['measured_fps']:.0f} fps "
                         f"({row['frame_time_ms']:.2f} ms; datasheet {row['datasheet_fps']:.0f} fps)")
        if self._phase_dialog is not None:
            self._phase_dialog.add_roi_row(row)

    def _on_roi_speed_done(self, result: dict) -> None:
        from hhg_control.scan.roi_speed import format_roi_speed

        self._finish_scan_segment()
        self._scan_active_elapsed_s = 0.0
        self._scan_completed_successfully = result.get("state") == "complete"
        text = format_roi_speed(result)
        self._append_log(f"[ROI SPEED] {text}")
        self.lbl_system_status.setText(f"Status: ROI speed test {result.get('state')}")
        if self._phase_dialog is not None:
            self._phase_dialog.roi_speed_finished(text)

    def start_settle_test(self, step_sizes_mm, tolerance_mm, repeats, window_s, *, stop_check, progress):
        """Run the settle-time search as a motor task; return the task, or None if refused.

        The camera is not used. Scans and the benchmark are refused while it
        runs (they require an idle motor).
        """
        from hhg_control.scan.settle_test import SettleTestConfig, measure_settle_time, save_settle_report

        def refuse(message: str):
            self._append_log(f"[SETTLE TEST BLOCKED] {message}")
            QMessageBox.information(self, "Settle test", message)
            return None

        if self._scan_running() or self.active_motor_task is not None:
            return refuse("Wait for the current measurement or motor command to finish.")
        if self.motor is None or self._motor_position_mm is None:
            return refuse("The TC motor is not connected. Press GO (or 'Reconnect motor') first.")
        try:
            config = SettleTestConfig(start_mm=round(self._motor_position_mm, 4),
                                      step_sizes_mm=tuple(step_sizes_mm), repeats=repeats,
                                      window_s=window_s, tolerance_mm=tolerance_mm,
                                      move_timeout_s=MOTOR_MOVE_TIMEOUT_S)
        except ValueError as exc:
            return refuse(str(exc))
        low, high = config.extent_mm()
        limits = self.motor.limits
        if low < limits.min_position_mm or high > limits.max_position_mm:
            return refuse(f"The test would move within {low:.4f}–{high:.4f} mm, outside the motor limits.")
        minutes = config.moves * (window_s + 0.5) / 60
        answer = QMessageBox.question(
            self, "Run the settle-time test?",
            "The TC motor will make "
            f"{config.moves} moves within {low:.4f}–{high:.4f} mm (about {minutes:.1f} min). "
            "The camera is not used.\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return None
        motor = self.motor
        folder = Path(self.txt_storage_dir.text().strip()).expanduser() / "settle_time_tests"

        def run():
            result = measure_settle_time(motor, config, abort_check=stop_check, progress=progress)
            return result, save_settle_report(result, folder)

        self._append_log(f"[SETTLE TEST] {config.moves} moves from {config.start_mm:.4f} mm, "
                         f"tolerance {tolerance_mm * 1000:g} µm.")
        if not self._start_motor_task(run, "Settle test", self._on_settle_done):
            return None
        task = self.active_motor_task
        task.finished.connect(self._read_motor_position)
        return task

    def _on_settle_done(self, outcome) -> None:
        from hhg_control.scan.settle_test import format_settle_result

        result, path = outcome
        text = f"{format_settle_result(result)}\nReport: {path}"
        self._append_log(f"[SETTLE TEST] {text}")
        if self._phase_dialog is not None:
            self._phase_dialog.show_settle_result(text)

    def _on_benchmark_run_done(self, index: int, total: int, row: dict) -> None:
        self._append_log(
            f"[BENCHMARK] Run {index + 1}/{total} ({row['trigger']}, {row['step_um']:g} µm, "
            f"{row['exposure_ms']:g} ms, {row['frames_per_step']} f): {row['status']}; "
            f"average {row['average_fps']:.1f} fps, efficiency {row['efficiency_pct']:.0f}%"
        )
        if self._phase_dialog is not None:
            self._phase_dialog.add_benchmark_row(row)

    def _on_benchmark_done(self, result: dict) -> None:
        self._finish_scan_segment()
        self._scan_active_elapsed_s = 0.0
        self._scan_completed_successfully = result.get("state") == "complete"
        note = f"; restoring camera settings failed: {result['restore_error']}" if "restore_error" in result else ""
        self._append_log(f"[BENCHMARK] {result.get('state')}: results in {result.get('folder')}{note}")
        self.lbl_system_status.setText(f"Status: Benchmark {result.get('state')}")
        if self._phase_dialog is not None:
            self._phase_dialog.benchmark_finished(result)

    def _open_fundamental_analysis(self) -> None:
        """Show the separate analysis window without coupling it to acquisition state."""
        from hhg_control.hhg_analysis.window import main
        main()

    def _set_go_button_style(self, active: bool) -> None:
        if self._go_visual_active == active:
            return
        self._go_visual_active = active
        if active:
            self.btn_go.setText("RUNNING")
            self.btn_go.setToolTip("Live view is running. Use STOP to end it.")
            self.btn_go.setStyleSheet(
                "QPushButton { border: 2px solid #28a745; background-color: #28a745; color: white; "
                "font-weight: bold; font-size: 13px; padding: 6px 20px; border-radius: 4px; }"
            )
        else:
            self.btn_go.setText("GO")
            self.btn_go.setToolTip("Connect the camera and start live view.")
            self.btn_go.setStyleSheet(
                "QPushButton { border: 2px solid #28a745; background-color: transparent; color: #28a745; "
                "font-weight: bold; font-size: 13px; padding: 6px 20px; border-radius: 4px; }"
            )

    def _cached_roi(self) -> tuple[int, int, int, int]:
        """Return the last verified pixel bounds without a GUI-thread SDK call."""
        info = self.camera.get_sensor_info()
        return getattr(self.camera, "_roi", (0, 0, info.get("width", 2560), info.get("height", 2160)))

    def _configuration_busy(self) -> bool:
        """Check worker ownership without waiting for a hardware lock."""
        return bool((self.delay_diagnostic and self.delay_diagnostic.active)
                    or self.active_mode_task or self.active_trigger_task or self.active_roi_task
                    or self.active_exposure_task or self.active_connect_task or self.active_disconnect_task
                    or self._roi_change_pending or self._trigger_change_pending or self._exposure_change_pending
                    or self._mode_change_pending
                    or (self._stop_disconnect_pending and (
                        self._hardware_state_unknown or getattr(self.camera, "state_unknown", False))))

    def _configuration_controls(self, busy: bool) -> None:
        """Block competing input without flashing disabled widget styles; STOP stays usable."""
        self._command_input_locked = busy
        if busy and self._is_live_active:
            # A temporary SDK pause must not flash GO/Stopping/Running labels.
            self._configuration_display_preserved = True
        if not busy and self._configuration_display_preserved:
            resume = any((self._resume_live_after_roi and self._roi_change_succeeded,
                          self._resume_live_after_mode and self._mode_change_succeeded,
                          self._resume_live_after_trigger and self._trigger_change_succeeded,
                          self._resume_live_after_exposure and self._exposure_change_succeeded))
            if not resume and not self._is_live_active:
                self._configuration_display_preserved = False
                self._set_go_button_style(active=False)
                if not self._hardware_state_unknown:
                    self.lbl_system_status.setText("Status: Live Paused")
        for control in (self.btn_go, self.btn_take_measurement,
                        self.btn_apply_roi, self.btn_full_sensor, self.btn_draw_roi):
            control.setEnabled(not self._hardware_state_unknown)
        self.spn_exposure.setEnabled(not self._hardware_state_unknown)
        self.cmb_readout_mode.setEnabled(not self._hardware_state_unknown)
        self.chk_external_trigger.setEnabled(self.camera.is_connected and not self._hardware_state_unknown)
        self._refresh_disconnect_button()

    def _refresh_disconnect_button(self) -> None:
        """Allow Disconnect only for a connected, idle camera in a known state."""
        self.btn_disconnect.setEnabled(
            self.camera.is_connected and not self._is_live_active and not self._configuration_display_preserved
            and not self._hardware_state_unknown and not self._roi_change_pending
            and not self._disconnect_pending and self.active_live_task is None and self.active_mode_task is None
            and self.active_disconnect_task is None and not self._scan_running()
            and not self.delay_diagnostic.active)

    def _on_go_clicked(self) -> None:
        """Connect if disconnected, then start continuous live camera view."""
        if self._is_live_active or self._configuration_busy() or self._hardware_state_unknown:
            return
        if (self.active_live_task is not None or self.active_disconnect_task is not None
                or self.active_trigger_task is not None):
            return

        if not self.camera.is_connected:
            self._connect_camera(after_connect=self._start_live)
            return
        self._start_live()

    def _start_live(self) -> None:
        if self._configuration_busy() or self._hardware_state_unknown:
            return
        if not self.camera.is_connected:
            return
        if self.active_live_task is not None or self._disconnect_pending or self.active_trigger_task is not None:
            return
        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            self._append_log("[LIVE] Cannot start live stream while an experiment scan is running.")
            return

        self._is_live_active = True
        self._set_go_button_style(active=True)
        self._refresh_disconnect_button()
        if not self._configuration_display_preserved:
            self.lbl_system_status.setText(
                "Status: Shutter configured; showing previous frame until a new frame arrives..."
                if self._mode_first_frame_pending else "Status: Live View Active (Streaming)")
            self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #198754; padding-left: 8px;")

        self.active_live_task = LiveStreamTask(scan_manager=self.scan_manager, target_fps=20.0)
        self.active_live_task.frame_ready.connect(self._on_live_frame_ready)
        self.active_live_task.error_occurred.connect(self._on_preview_error)
        self.active_live_task.finished.connect(self._on_live_task_finished)
        self.active_live_task.start()
        self._configuration_display_preserved = False

    def _stop_live(self, after_stop: Optional[Callable[[], None]] = None) -> None:
        """Request live stop and continue only after the worker confirms completion."""
        self._is_live_active = False
        if after_stop is not None:
            self._after_live_stopped = after_stop
        if not self._configuration_display_preserved:
            self._set_go_button_style(active=False)
            self.lbl_system_status.setText("Status: Stopping live acquisition...")
            self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #6c757d; padding-left: 8px;")

        if self.active_live_task is not None:
            self.active_live_task.stop()
        else:
            self._on_live_task_finished()

    def _on_live_task_finished(self) -> None:
        task = self.active_live_task
        self.active_live_task = None
        if task is not None:
            task.deleteLater()
        callback = self._after_live_stopped
        self._after_live_stopped = None
        if self.delay_diagnostic.active and self._hardware_state_unknown:
            self.delay_diagnostic.stop()
            return
        if self._closing:
            self.close()
        elif callback is not None:
            callback()
        else:
            self.lbl_system_status.setText("Status: Live Paused")
            self._refresh_disconnect_button()

    def _on_stop_clicked(self) -> None:
        """Stop acquisition and disconnect an unknown camera after workers exit."""
        self._append_log("[STOP] Stop button pressed.")
        self._measure_when_motor_ready = False
        self._stop_generation += 1
        if self.delay_diagnostic.active:
            self.delay_diagnostic.stop()
            return
        if self.active_disconnect_task is not None:
            return
        self._stop_disconnect_pending = True
        self._stop_disconnect_timer.start()
        # STOP ends the live view, not a typed exposure: the box already shows it, so
        # the camera still gets it once the live view has stopped. An unknown camera
        # gets no commands; it is disconnected below.
        apply_exposure = (self._after_live_stopped if self._exposure_change_pending
                          and self.active_live_task is not None and not self._hardware_state_unknown
                          and not getattr(self.camera, "state_unknown", False) else None)
        shutter_canceled = self._mode_change_pending
        self._after_live_stopped = None
        self._measure_after_exposure = False
        if self._configuration_display_preserved:
            self._configuration_display_preserved = False
            self._set_go_button_style(active=False)
            self.lbl_system_status.setText("Status: Live Paused")
        self._resume_live_after_roi = False
        self._resume_live_after_exposure = False
        self._resume_live_after_mode = False
        self._resume_live_after_trigger = False
        self._roi_change_pending = False
        self._exposure_change_pending = apply_exposure is not None
        self._mode_change_pending = False
        if shutter_canceled:
            self._show_actual_readout_mode()
        if self._trigger_change_pending:
            self._trigger_change_pending = False
            self._after_live_stopped = None
            self.chk_external_trigger.setEnabled(self.camera.is_connected)
            self.chk_external_trigger.blockSignals(True)
            self.chk_external_trigger.setChecked(not self.chk_external_trigger.isChecked())
            self.chk_external_trigger.blockSignals(False)
        if self._resume_live_after_scan:
            self._resume_live_after_scan = False
            self._after_live_stopped = None
        self._after_connect = None
        if self._is_live_active or self.active_live_task is not None:
            def apply_exposure_when_stopped():
                self.lbl_system_status.setText("Status: Live Paused")
                apply_exposure()

            self._stop_live(after_stop=apply_exposure_when_stopped if apply_exposure is not None else None)

        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            self.lbl_system_status.setText("Status: Aborting scan at next safe frame batch...")
            self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #d97706; padding-left: 8px;")
            self.btn_take_measurement.setText("Stopping...")
            self.btn_take_measurement.setEnabled(False)
            self.active_scan_task.request_abort()

        self._finish_stop_disconnect()

    def _finish_stop_disconnect(self) -> None:
        """Wait without blocking Qt, preserving scan cleanup before fault disconnect."""
        if self._closing or not self._stop_disconnect_pending:
            self._stop_disconnect_pending = False
            self._stop_disconnect_timer.stop()
            return
        # Wait for finished handlers too: they release references and may discover
        # a failed stop. Never close an SDK handle under an active read or writer.
        if any(task is not None for task in (
            self.active_live_task, self.active_scan_task, self.active_preview_task,
            self.active_connect_task, self.active_mode_task, self.active_trigger_task,
            self.active_roi_task, self.active_exposure_task, self.active_disconnect_task,
        )):
            return
        self._stop_disconnect_pending = False
        self._stop_disconnect_timer.stop()
        if self._hardware_state_unknown or getattr(self.camera, "state_unknown", False):
            self._hardware_state_unknown = True
            self._append_log("[STOP] Disconnecting camera after unknown-state error.")
            self._begin_camera_disconnect()
        elif self._command_input_locked and not self._configuration_busy():
            # STOP canceled a setting change before its worker started, so no
            # finished handler will unlock the window.
            self._configuration_controls(False)

    def _connect_camera(self, after_connect: Optional[Callable[[], None]] = None, *,
                        records_data: bool = False) -> None:
        """Connect the pco.edge in a worker thread; the TC motor follows once it is connected.

        ``after_connect`` runs once connected. With ``records_data`` it saves
        frames, so it is dropped (and the operator told) if the camera's shutter
        mode or exposure turns out to differ from what the window showed.
        """
        if self.active_disconnect_task is not None or self._disconnect_pending:
            return
        if self.active_connect_task is not None and self.active_connect_task.isRunning():
            return
        self._after_connect = after_connect
        self._after_connect_records = records_data
        self.lbl_system_status.setText("Status: Connecting to camera...")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #d97706; padding-left: 8px;")
        desired_mode = self.cmb_readout_mode.currentData() if self._mode_requested_before_connect else None
        self._mode_shown_before_connect = self._known_readout_mode
        self._exposure_limited_at_connect = None
        trigger = TriggerMode.EXTERNAL_EXPOSURE_START if self.chk_external_trigger.isChecked() else TriggerMode.AUTO_SEQUENCE
        self.active_connect_task = CameraConnectTask(
            self.spn_exposure.value() / 1000.0, serial=self._physical_serial,
            mode=desired_mode, trigger=trigger)
        self._configuration_controls(True)
        self.active_connect_task.exposure_limited.connect(self._on_connect_exposure_limited)
        self.active_connect_task.connected.connect(self._on_camera_connected)
        self.active_connect_task.error_occurred.connect(self._on_camera_connection_error)
        self.active_connect_task.finished.connect(self._on_camera_connection_finished)
        self.active_connect_task.start()

    def _on_camera_connected(self, camera: BaseCamera, connection_time: float) -> None:
        self._hardware_state_unknown = False
        self.camera = camera
        self.scan_manager.camera = self.camera
        self._update_roi_constraint_ui()
        self._camera_session = True
        self._configure_writer_memory()
        self._append_log(f"[CAMERA SETTINGS] Serial {camera.get_sensor_info().get('serial_number')}; exposure {camera._exposure_time_s} s; mode {camera._readout_mode.name}; trigger {camera._trigger_mode.value}.")
        self._log_required_camera_settings(camera)
        self._sync_trigger_checkbox()
        self.chk_external_trigger.setEnabled(True)
        info = self.camera.get_sensor_info()
        model_name = info.get("model", "pco.edge 5.5")
        self._append_log(f"[CONNECT] Connected to physical {model_name} on USB 3.0 in {connection_time:.2f} s.")
        self.lbl_system_status.setText(f"Status: Connected ({model_name} USB 3.0)")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #198754; padding-left: 8px;")
        # The TC motor connects together with the camera.
        self._connect_motor()
        actual_mode = self.camera._readout_mode
        desired_mode = self.cmb_readout_mode.currentData()
        requested = self._mode_requested_before_connect
        self._mode_requested_before_connect = False
        if requested and desired_mode is not None and actual_mode != desired_mode:
            callback = self._after_connect
            self._after_connect = None
            self._start_mode_change(desired_mode, resume_live=False, after_mode=callback)
        else:
            self._show_readout_mode(actual_mode)
            self._set_exposure_mode_limit(actual_mode)
            self._remember_readout_mode(actual_mode)
            self._report_connect_differences(actual_mode, mode_was_requested=requested)

    def _on_connect_exposure_limited(self, requested_s: float, applied_s: float) -> None:
        """Note (seconds) that the shutter mode could not take the requested exposure."""
        self._exposure_limited_at_connect = (requested_s, applied_s)

    def _report_connect_differences(self, actual_mode: ReadoutMode, *, mode_was_requested: bool) -> None:
        """Say when the connected camera differs from what the window showed.

        A recording started by the same click is then not run: it would use a
        shutter mode or exposure the operator has not seen. Live view continues.
        """
        limited, self._exposure_limited_at_connect = self._exposure_limited_at_connect, None
        shown = self._mode_shown_before_connect
        name = self._readout_mode_label(actual_mode)
        differences = []
        if not mode_was_requested and shown is None:
            differences.append(f"The camera is in {name}.")
        elif not mode_was_requested and actual_mode != shown:
            differences.append(f"The camera is in {name}, not {self._readout_mode_label(shown)} as shown before "
                               "connecting (another program may have changed it).")
        if limited is not None:
            differences.append(f"Exposure was lowered from {limited[0] * 1000:g} ms to {limited[1] * 1000:g} ms, "
                               f"the longest {name} allows.")
        if not differences:
            return
        message = " ".join(differences)
        self._append_log(f"[CONNECT] {message}")
        if self._after_connect is not None and self._after_connect_records:
            self._after_connect = None
            if self._closing:
                return
            if self._paused_step is not None:
                message += (f" The measurement is paused at Step {self._paused_step + 1}; with different "
                            "settings it starts again from Step 1.")
            self._append_log("[CONNECT] Recording not started: check the settings, then start it again.")
            QMessageBox.information(self, "Recording Not Started",
                                    f"{message}\n\nCheck the settings, then start the recording again.")

    def _on_camera_connection_error(self, error: str) -> None:
        if "state unknown" in error.lower():
            self._hardware_state_unknown = True
        self._append_log(f"[CONNECT ERROR] Physical pco.edge: {error}")
        self.lbl_system_status.setText("Status: Physical pco.edge connection failed")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #dc3545; padding-left: 8px;")
        QMessageBox.warning(
            self,
            "Camera Connection Failed",
            f"Could not connect to the pco.edge camera:\n\n{error}",
        )
        self._after_connect = None

    def _on_camera_connection_finished(self) -> None:
        task = self.active_connect_task
        self.active_connect_task = None
        if task is not None:
            task.deleteLater()
        self._configuration_controls(False)
        if self._closing:
            self.close()
            return
        if not self.camera.is_connected:
            return
        callback = self._after_connect
        self._after_connect = None
        if callback is not None and self.active_mode_task is None:
            callback()
        self._refresh_disconnect_button()

    def _on_disconnect_clicked(self) -> None:
        """Release an idle camera and the TC motor; GO connects them again."""
        if (not self.camera.is_connected or self._is_live_active or self.active_live_task is not None
                or self._configuration_busy() or self._scan_running()):
            return
        self._disconnect_pending = True
        self._refresh_disconnect_button()
        if self.active_preview_task is not None and self.active_preview_task.isRunning():
            self.lbl_system_status.setText("Status: Waiting for preview before disconnecting...")
        else:
            self._begin_camera_disconnect()

    def _begin_camera_disconnect(self) -> None:
        """Close the camera in a worker, with no live or preview read active."""
        self.lbl_system_status.setText("Status: Disconnecting camera...")
        self.active_disconnect_task = CameraDisconnectTask(self.camera, self.scan_manager)
        self._configuration_controls(True)
        self.active_disconnect_task.disconnected.connect(self._on_camera_disconnected)
        self.active_disconnect_task.error_occurred.connect(self._on_camera_disconnect_error)
        self.active_disconnect_task.finished.connect(self._on_camera_disconnect_finished)
        self.active_disconnect_task.start()

    def _on_camera_disconnected(self) -> None:
        """Clear the old image and settings, so nothing on screen looks live, and release the motor."""
        self._hardware_state_unknown = False
        self._camera_session = False
        self.chk_external_trigger.setEnabled(False)
        self.chk_external_trigger.blockSignals(True)
        self.chk_external_trigger.setChecked(False)
        self.chk_external_trigger.blockSignals(False)
        self.camera = NotConnectedCamera()
        self.scan_manager.camera = self.camera
        self._show_actual_readout_mode()
        if self._known_readout_mode is not None:
            self._show_exposure_range(self._known_readout_mode)
        self._update_roi_constraint_ui()
        self.figure.clear()
        self.axis = self.figure.add_axes(IMAGE_AXIS_RECT)
        self.canvas.coordinate_axis = self.axis
        self._show_empty_picture()
        self._image_artist = None
        self._colorbar = None
        self.grp_color_scale.hide()
        self._roi_patch = None
        self._roi_drag_patch = None
        self._roi_drag_start = None
        self._plot_background = None
        self._current_displayed_roi = None
        self._last_frame = None
        self.lbl_intensity_metrics.setText(
            "Pixel Intensity Metrics | Minimum: -- ADU | Maximum: -- ADU | Mean: -- ADU"
        )
        self.canvas.draw_idle()
        self._disconnect_motor()
        self._append_log("[CAMERA] Camera disconnected. Press GO to connect it again.")
        self.lbl_system_status.setText("Status: Disconnected / Ready")

    def _on_camera_disconnect_error(self, error: str) -> None:
        """Keep the camera when it cannot be safely closed."""
        self._hardware_state_unknown = True
        self.lbl_system_status.setText("Status: Camera state unknown / disconnect failed")
        self._append_log(f"[CAMERA DISCONNECT ERROR] {error}")
        QMessageBox.warning(self, "Camera Disconnect Failed", error)

    def _on_camera_disconnect_finished(self) -> None:
        """Unlock the controls after the disconnect worker has exited."""
        task = self.active_disconnect_task
        self.active_disconnect_task = None
        if task is not None:
            task.deleteLater()
        self._disconnect_pending = False
        if self._closing:
            self._close_disconnect_done = True
            self.close()
            return
        self._configuration_controls(False)

    def _on_readout_mode_changed(self, index: int) -> None:
        """Handle switching between rolling and global shutter modes."""
        mode = self.cmb_readout_mode.itemData(index)
        if mode is None:
            return
        # The selector stays enabled (never greyed out); a change is simply
        # refused and the box snaps back to the camera's actual mode while a
        # measurement owns the camera. A shutter switch reboots the camera.
        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            self._refuse_readout_mode_change(
                "Cannot change the shutter mode while a measurement or test is running. "
                "Stop it first.")
            return
        if self._paused_step is not None:
            self._refuse_readout_mode_change(
                f"Cannot change the shutter mode while a measurement is paused at Step "
                f"{self._paused_step + 1}: its remaining steps must use the same mode. "
                "Continue it, or click 'Cut Measurement' first.")
            return
        if self._configuration_busy() or self.active_preview_task is not None:
            self._append_log("[READOUT MODE] Wait for the current camera setting change to finish.")
            self._show_actual_readout_mode()
            return

        if not self.camera.is_connected:
            self._mode_requested_before_connect = True
            self._show_exposure_range(mode)
            return

        if hasattr(self.camera, "get_readout_mode") and self.camera._readout_mode == mode:
            return

        self._mode_switch_started_at = perf_counter()
        was_live = self._is_live_active
        if was_live:
            self._mode_change_pending = True
            self._configuration_controls(True)
            self._stop_live(after_stop=lambda generation=self._stop_generation: self._start_mode_change(mode, resume_live=generation == self._stop_generation))
            return
        self._start_mode_change(mode, resume_live=False)

    def _on_readout_mode_picked(self, _index: int) -> None:
        """Picking the mode already shown is a request too: apply it at the next connect."""
        if not self.camera.is_connected and self._paused_step is None:
            self._mode_requested_before_connect = True

    def _log_required_camera_settings(self, camera) -> None:
        """Log the lab-pinned camera settings read back at connect.

        ``connect()`` has already applied and verified them (it refuses to
        connect otherwise); this only shows the operator what every file will
        record. Read-only, called while the camera is idle.
        """
        try:
            attrs = describe_camera_configuration(camera.get_camera_configuration())
        except NotImplementedError:
            return
        except Exception as exc:
            self._append_log(f"[CAMERA SETTINGS] Could not read the camera configuration: {exc}")
            return
        rate = attrs["camera_pixel_rate_hz"]
        rate_text = f"{rate / 1e6:.1f} MHz" if rate == rate else "unknown"  # NaN = unreported
        self._append_log(
            f"[CAMERA SETTINGS] Timestamp {attrs['camera_timestamp_mode']} "
            f"({attrs['camera_timestamp_pixels']}); noise filter {attrs['camera_noise_filter']}; "
            f"pixel rate {rate_text}.")

    @staticmethod
    def _readout_mode_label(mode: ReadoutMode) -> str:
        """Return e.g. "Global Shutter"."""
        return mode.name.replace("_", " ").title()

    def _show_readout_mode(self, mode: Optional[ReadoutMode]) -> None:
        """Show ``mode`` in the selector without switching the camera; None = not known yet."""
        index = -1 if mode is None else self.cmb_readout_mode.findData(mode)
        self.cmb_readout_mode.blockSignals(True)
        try:
            if index < 0:
                self.cmb_readout_mode.setPlaceholderText(
                    "Read when connected" if mode is None else f"{self._readout_mode_label(mode)} (current)")
            self.cmb_readout_mode.setCurrentIndex(index)
        finally:
            self.cmb_readout_mode.blockSignals(False)

    def _show_actual_readout_mode(self) -> None:
        """Point the shutter selector back at the camera's mode, without a switch."""
        self._show_readout_mode(self.camera._readout_mode if self.camera.is_connected
                                else self._known_readout_mode)

    def _refuse_readout_mode_change(self, message: str) -> None:
        """Refuse a shutter-mode selection: log, tell the operator, snap the box back."""
        self._append_log(f"[READOUT MODE BLOCKED] {message}")
        self._show_actual_readout_mode()
        QMessageBox.warning(self, "Measurement in Progress", message)

    def _start_mode_change(
        self,
        mode: ReadoutMode,
        resume_live: bool,
        after_mode: Optional[Callable[[], None]] = None,
    ) -> None:
        self._mode_change_pending = False
        if self._configuration_busy() or self.active_preview_task is not None or self._hardware_state_unknown:
            return
        self._append_log(f"[READOUT MODE] {self.camera._readout_mode.name} -> {mode.name} (PCO setup value {mode.value}); physical camera will reboot if the mode changes.")
        self._resume_live_after_mode = resume_live
        self._after_connect = after_mode
        self._mode_change_succeeded = False
        self._configuration_controls(True)
        self.active_mode_task = CameraModeTask(self.scan_manager, mode)
        self.lbl_system_status.setText("Status: Switching shutter mode — camera reboot and settings restore...")
        self.active_mode_task.timing_ready.connect(self._on_mode_switch_timing)
        self.active_mode_task.mode_applied.connect(self._on_mode_applied)
        self.active_mode_task.error_occurred.connect(self._on_mode_error)
        self.active_mode_task.finished.connect(self._on_mode_task_finished)
        self.active_mode_task.start()

    def _on_mode_switch_timing(self, timing: dict) -> None:
        """Show measured reboot/reconnect costs; do not guess device readiness."""
        stages = ", ".join(f"{key.removesuffix('_s')}: {value:.2f} s" for key, value in timing.items())
        self._append_log(f"[READOUT TIMING] {stages}")

    def _on_mode_applied(self, mode: ReadoutMode) -> None:
        self._mode_change_succeeded = True
        self._set_exposure_mode_limit(mode)
        self._remember_readout_mode(mode)
        self._mode_first_frame_pending = True
        self._plot_background = None
        self.lbl_system_status.setText("Status: Shutter configured; waiting for first new frame...")
        self._append_log(f"[READOUT MODE] Camera successfully configured to {mode.name}.")
        # Status outputs (HWIO 3/4) keep the new mode's camera setting; record it.
        for change in getattr(self.camera, "last_mode_switch_output_changes", []):
            # Filter "line" before unpacking: its value is an int, not a pair.
            fields = "; ".join(f"{key} {value[0]} -> {value[1]}"
                               for key, value in change.items() if key != "line")
            self._append_log(f"[READOUT MODE] HWIO {change['line']} status output uses the "
                             f"camera's {mode.name} setting: {fields}.")

    def _set_exposure_mode_limit(self, mode: ReadoutMode) -> None:
        """Show the active readout mode's exposure range and the camera's exposure (ms)."""
        self._show_exposure_range(mode)
        self.spn_exposure.blockSignals(True)
        self.spn_exposure.setValue(self.camera._exposure_time_s * 1000.0)
        self.spn_exposure.blockSignals(False)

    def _show_exposure_range(self, mode: ReadoutMode) -> None:
        """Limit the exposure box to ``mode``'s range in ms; a longer value drops to the maximum."""
        global_shutter = mode == ReadoutMode.GLOBAL_SHUTTER
        minimum, maximum = self.camera.get_exposure_limits()
        maximum = min(maximum, 0.1 if global_shutter else 2.0)
        self.spn_exposure.blockSignals(True)
        self.spn_exposure.setRange(minimum * 1000, maximum * 1000)
        self.spn_exposure.blockSignals(False)
        self.lbl_exposure.setText(f"Exposure (ms, {minimum * 1000:g}–{maximum * 1000:,.0f}):")

    def _on_mode_error(self, error: str) -> None:
        self._mode_change_succeeded = False
        self._resume_live_after_mode = False
        self._after_connect = None
        if getattr(self.camera, "state_unknown", False):
            self._hardware_state_unknown = True
            self.lbl_system_status.setText("Status: Camera state unknown; reconnect required")
        self._append_log(f"[READOUT MODE ERROR] {error}")
        QMessageBox.warning(self, "Readout Mode Error", f"Could not switch readout mode:\n\n{error}")
        current = self.camera._readout_mode
        self.cmb_readout_mode.blockSignals(True)
        for index in range(self.cmb_readout_mode.count()):
            if self.cmb_readout_mode.itemData(index) == current:
                self.cmb_readout_mode.setCurrentIndex(index)
                break
        self.cmb_readout_mode.blockSignals(False)

    def _on_mode_task_finished(self) -> None:
        task = self.active_mode_task
        self.active_mode_task = None
        if task is not None:
            task.deleteLater()
        self._configuration_controls(False)
        if self._closing:
            self.close()
            return
        if not self._mode_change_succeeded:
            return
        self._sync_trigger_checkbox()
        self.chk_external_trigger.setEnabled(True)
        callback = self._after_connect
        self._after_connect = None
        if callback is not None:
            callback()
        elif self._resume_live_after_mode:
            self._resume_live_after_mode = False
            self._start_live()
        else:
            self._capture_single_preview()
        self._refresh_disconnect_button()

    def _sync_trigger_checkbox(self) -> None:
        """Display the camera's verified trigger mode without issuing a change."""
        mode = self.camera._trigger_mode
        self.chk_external_trigger.blockSignals(True)
        self.chk_external_trigger.setChecked(mode == TriggerMode.EXTERNAL_EXPOSURE_START)
        self.chk_external_trigger.blockSignals(False)

    def _on_external_trigger_toggled(self, checked: bool) -> None:
        """Serialize a user trigger change with live and scan camera ownership."""
        if not self.camera.is_connected:
            return
        if (self.active_scan_task is not None and self.active_scan_task.isRunning()
                or self._configuration_busy()
                or self.active_trigger_task is not None or self.active_preview_task is not None):
            self._sync_trigger_checkbox()
            self._append_log("[TRIGGER] Wait for the current camera operation to finish.")
            return
        mode = TriggerMode.EXTERNAL_EXPOSURE_START if checked else TriggerMode.AUTO_SEQUENCE
        if self.camera._trigger_mode == mode:
            return
        if self._is_live_active:
            self._trigger_change_pending = True
            self._configuration_controls(True)
            self._stop_live(after_stop=lambda generation=self._stop_generation: self._start_trigger_change(mode, resume_live=generation == self._stop_generation))
            return
        self._start_trigger_change(mode, resume_live=False)

    def _start_trigger_change(self, mode: TriggerMode, *, resume_live: bool) -> None:
        """Apply the selected trigger in a worker after the live reader stops."""
        self._trigger_change_pending = False
        if self._closing:
            self.close()
            return
        self._resume_live_after_trigger = resume_live
        self._trigger_change_succeeded = False
        self._append_log(f"[TRIGGER REQUEST] {self.camera._trigger_mode.value} -> {mode.value}")
        self._configuration_controls(True)
        self.active_trigger_task = CameraTriggerTask(self.scan_manager, mode)
        self.active_trigger_task.trigger_applied.connect(self._on_trigger_applied)
        self.active_trigger_task.error_occurred.connect(self._on_trigger_error)
        self.active_trigger_task.finished.connect(self._on_trigger_task_finished)
        self.active_trigger_task.start()

    def _on_trigger_applied(self, mode: TriggerMode) -> None:
        """Acknowledge a trigger change only after the worker's hardware readback."""
        self._trigger_change_succeeded = True
        self._sync_trigger_checkbox()
        self._append_log(f"[TRIGGER] Camera confirmed {mode.value}.")

    def _on_trigger_error(self, error: str) -> None:
        self._trigger_change_succeeded = False
        if getattr(self.camera, "state_unknown", False):
            self._hardware_state_unknown = True
            self.lbl_system_status.setText("Status: Camera state unknown; reconnect required")
        self._append_log(f"[TRIGGER ERROR] {error}")
        try:
            self._sync_trigger_checkbox()
        except Exception:
            pass
        QMessageBox.warning(self, "Trigger Mode Error", error)

    def _on_trigger_task_finished(self) -> None:
        task = self.active_trigger_task
        self.active_trigger_task = None
        if task is not None:
            task.deleteLater()
        if self._closing:
            self.close()
            return
        self._configuration_controls(False)
        self.cmb_readout_mode.setEnabled(not self._hardware_state_unknown)
        resume = self._resume_live_after_trigger and self._trigger_change_succeeded
        self._resume_live_after_trigger = False
        if resume:
            self._start_live()

    # =========================================================================
    # Live Preview & Single Capture
    # =========================================================================
    def _capture_single_preview(self) -> None:
        """Acquire a single frame and update display without starting live loop."""
        if not self.camera.is_connected:
            self._connect_camera(after_connect=self._capture_next_preview)
            return
        if not self._is_live_active:
            self._capture_next_preview()

    def _capture_next_preview(self) -> None:
        if not self.camera.is_connected or self._is_live_active or self._configuration_busy() or self._hardware_state_unknown:
            return
        if self.active_preview_task is not None and self.active_preview_task.isRunning():
            return
        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            return

        self.active_preview_task = PreviewTask(scan_manager=self.scan_manager)
        self.active_preview_task.frame_ready.connect(self._on_preview_frame_ready)
        self.active_preview_task.error_occurred.connect(self._on_preview_error)
        self.active_preview_task.finished.connect(self._on_preview_task_finished)
        self.active_preview_task.start()

    def _on_live_frame_ready(self, frame: np.ndarray, meta: dict) -> None:
        """Paint live frames between edits, acknowledging skipped frames immediately."""
        if not self._is_live_active or self._is_dragging_roi:
            return

        try:
            if perf_counter() < self._preview_edit_until:
                return
            self._update_display(frame, meta=meta)
        finally:
            if self.active_live_task is not None:
                self.active_live_task.acknowledge_frame()

    def _on_preview_frame_ready(self, frame: np.ndarray, meta: dict) -> None:
        self._update_display(frame, meta=meta)

    def _on_preview_error(self, err_msg: str) -> None:
        if getattr(self.camera, "state_unknown", False):
            self._hardware_state_unknown = True
            self._after_live_stopped = None  # nothing is sent to a camera in an unknown state
            self._exposure_change_pending = self._measure_after_exposure = False
        self._append_log(f"[ERROR] Live frame error: {err_msg}")
        self._stop_live()

    def _on_preview_task_finished(self) -> None:
        if self.active_preview_task is not None:
            self.active_preview_task.deleteLater()
            self.active_preview_task = None
        if self._closing:
            self.close()
        elif self._disconnect_pending:
            self._begin_camera_disconnect()
        elif (self.camera.is_connected and not self._configuration_busy() and not self._hardware_state_unknown
                and not self._scan_running() and self._exposure_box_differs()):
            self._on_exposure_changed(self.spn_exposure.value())  # typed during the preview

    # =========================================================================
    # Display & Color Scale
    # =========================================================================
    def _set_clim(self, low: int, high: int) -> None:
        """Set color limits programmatically and sync spinbox values.

        Args:
            low:  Lower intensity bound in ADU (0–65534).
            high: Upper intensity bound in ADU (1–65535, must be > low).
        """
        self._clim_low = min(65534, max(0, int(low)))
        self._clim_high = min(65535, max(self._clim_low + 1, int(high)))
        # Sync spinboxes without triggering extra redraws
        self.spn_clim_low.blockSignals(True)
        self.spn_clim_high.blockSignals(True)
        self.spn_clim_low.setValue(self._clim_low)
        self.spn_clim_high.setValue(self._clim_high)
        self.spn_clim_low.blockSignals(False)
        self.spn_clim_high.blockSignals(False)
        self._show_clim_middle()
        if self._image_artist is not None:
            with self._image_artist.norm.callbacks.blocked():
                self._image_artist.set_clim(self._clim_low, self._clim_high)
            self._image_artist.changed()
            self._colorbar.set_ticks([])
            self._plot_background = None
            self.canvas.draw_idle()

    def _show_clim_middle(self) -> None:
        """Show the value (ADU) halfway between the color limits beside the bar."""
        self.lbl_clim_middle.setText(f"– {(self._clim_low + self._clim_high) // 2}")

    def _on_clim_changed(self) -> None:
        """Apply color limits immediately whenever spinbox values change."""
        self._set_clim(self.spn_clim_low.value(), self.spn_clim_high.value())

    def _on_clim_apply_clicked(self) -> None:
        self._on_clim_changed()

    def _on_clim_auto_clicked(self) -> None:
        """Auto-scale to the last acquired frame's min and max pixel values."""
        if hasattr(self, "_last_frame") and self._last_frame is not None:
            self._set_clim(int(self._last_frame.min()), int(self._last_frame.max()))

    def _on_canvas_button_press(self, event) -> None:
        """Start a lightweight ROI overlay while pausing live-frame delivery."""
        if not self.btn_draw_roi.isChecked() or event.inaxes is not self.axis:
            return
        if event.xdata is None or event.ydata is None or event.button != 1:
            return
        self._roi_drag_start = (float(event.xdata), float(event.ydata))
        self._is_dragging_roi = True
        self._roi_drag_patch = mpatches.Rectangle(
            self._roi_drag_start, 0, 0, linewidth=1.5,
            edgecolor="red", facecolor="none", linestyle="--", zorder=6,
        )
        self._roi_drag_patch.set_animated(True)
        self.axis.add_patch(self._roi_drag_patch)
        self._blit_frame()

    def _on_canvas_motion(self, event) -> None:
        """Redraw only the changing drag outline over the current image."""
        if not self._is_dragging_roi or self._roi_drag_start is None:
            return
        if event.xdata is None or event.ydata is None:
            return
        start_x, start_y = self._roi_drag_start
        end_x, end_y = float(event.xdata), float(event.ydata)
        self._roi_drag_patch.set_bounds(
            min(start_x, end_x), min(start_y, end_y),
            abs(end_x - start_x), abs(end_y - start_y),
        )
        self._blit_frame()

    def _on_canvas_button_release(self, event) -> None:
        """Commit a drawn ROI and resume live acquisition after the overlay clears."""
        start = self._roi_drag_start
        end = (event.xdata, event.ydata) if event is not None else (None, None)
        self._is_dragging_roi = False
        self._roi_drag_start = None
        if self._roi_drag_patch is not None:
            self._roi_drag_patch.remove()
            self._roi_drag_patch = None
        if start is not None and end[0] is not None and end[1] is not None:
            self._on_roi_drawn(start[0], start[1], float(end[0]), float(end[1]))
            self._uncheck_draw_roi()
        else:
            self._blit_frame()
        if self.active_live_task is not None:
            self.active_live_task.acknowledge_frame()

    def _on_canvas_click(self, event) -> None:
        pass

    def _on_canvas_draw(self, event) -> None:
        """Cache the static plot after a full draw, then paint the current frame."""
        if event.canvas is self.canvas:
            self._plot_background = self.canvas.copy_from_bbox(self.axis.bbox)
            self._blit_frame()

    def _blit_frame(self) -> None:
        """Redraw only the image and a ROI being drawn over the cached plot background."""
        if self._plot_background is None:
            return
        self.canvas.restore_region(self._plot_background)
        if self._image_artist is not None:
            self.axis.draw_artist(self._image_artist)
        if self._roi_drag_patch is not None:
            self.axis.draw_artist(self._roi_drag_patch)
        self.canvas.blit(self.axis.bbox)

    def _update_display(self, frame: np.ndarray, meta: Optional[dict] = None) -> None:
        """Display one sensor frame using bounded downsampling and cached plot blitting."""
        # Never interrupt canvas while the user is actively dragging the ROI rectangle
        if self._is_dragging_roi:
            return

        first_after_mode = self._mode_first_frame_pending
        if first_after_mode:
            self._mode_first_frame_pending = False
            self.lbl_system_status.setText("Status: Live View Active (Streaming)" if self._is_live_active
                                           else "Status: Shutter configured; preview ready")
            if self._mode_switch_started_at is not None:
                self._append_log(f"[READOUT TIMING] First new frame after {perf_counter() - self._mode_switch_started_at:.2f} s total (including live stop/start and trigger wait).")
                self._mode_switch_started_at = None
        self._last_frame = frame
        self._frame_count += 1

        # Metrics are intentionally throttled; saturation still checks every pixel.
        if first_after_mode or self._frame_count == 1 or self._frame_count % 5 == 0:
            sample = frame[::2, ::2] if frame.size > 500000 else frame
            c_min = int(sample.min())
            c_max = int(frame.max())
            c_mean = float(sample.mean())
            sat_warning = " [WARNING: SENSOR SATURATION DETECTED!]" if c_max >= 65530 else ""
            sat_color = "#dc3545" if sat_warning else "#212529"
            metrics_style = (
                f"font-size: 11px; font-weight: bold; padding: 3px 6px; background: #f8f9fa; "
                f"border: 1px solid #dee2e6; border-radius: 3px; color: {sat_color};"
            )
            if self.lbl_intensity_metrics.styleSheet() != metrics_style:
                self.lbl_intensity_metrics.setStyleSheet(metrics_style)
            self.lbl_intensity_metrics.setText(
                f"Pixel Intensity Metrics | Minimum{' (sampled)' if sample is not frame else ''}: {c_min:,} ADU | Maximum: {c_max:,} ADU | Mean{' (sampled)' if sample is not frame else ''}: {c_mean:,.1f} ADU{sat_warning}"
            )

        # Downsample to the current image axes so display work tracks the viewer size.
        h, w = frame.shape
        target_height = max(1, int(self.axis.bbox.height))
        target_width = max(1, int(self.axis.bbox.width))
        step_y = max(1, (h + target_height - 1) // target_height)
        step_x = max(1, (w + target_width - 1) // target_width)
        downsample_factor = max(step_y, step_x)
        display_frame = frame[::downsample_factor, ::downsample_factor] if downsample_factor > 1 else frame
        reported_roi = meta.get("roi") if meta else None
        if isinstance(reported_roi, (tuple, list)) and len(reported_roi) == 4:
            x0, y0, x1, y1 = map(int, reported_roi)
        else:
            x0, y0, x1, y1 = self._cached_roi()

        full_draw_needed = self._plot_background is None

        if self._image_artist is None:
            self.axis.clear()
            # aspect="auto" ensures the image fills the entire viewport without leaving blank space
            self._image_artist = self.axis.imshow(
                display_frame,
                cmap=LABVIEW_COLORMAP,
                interpolation="nearest",
                # Resample scalar pixels before color conversion: avoid allocating
                # and resampling a larger RGBA image on the GUI event thread.
                interpolation_stage="data",
                origin="upper",
                aspect="auto",
                extent=[x0, x1, y1, y0]
            )
            self._image_artist.set_animated(True)
            color_axis = self.figure.add_axes(COLOR_AXIS_RECT)
            self._colorbar = self.figure.colorbar(self._image_artist, cax=color_axis)
            # The scale endpoints are the adjacent editable spinboxes, not raster labels.
            self._colorbar.set_ticks([])
            self.grp_color_scale.show()
            self.axis.tick_params(axis="both", labelbottom=False, labelleft=False, colors="#263542")

            if self._roi_patch is not None:
                self._roi_patch = None
                self._sync_roi_patch_from_spinboxes()
            self._current_displayed_roi = (x0, y0, x1, y1)
            self.axis.set_aspect("auto")
            self._set_view_limits()
            self._image_artist.set_clim(self._clim_low, self._clim_high)
            full_draw_needed = True
        else:
            self._image_artist.set_data(display_frame)
            if self._current_displayed_roi != (x0, y0, x1, y1):
                self._current_displayed_roi = (x0, y0, x1, y1)
                self._image_artist.set_extent([x0, x1, y1, y0])
                self.axis.set_aspect("auto")
                self._set_view_limits()
                full_draw_needed = True

        if full_draw_needed:
            self.canvas.draw()
        else:
            self._blit_frame()

    # =========================================================================
    # Hardware ROI Constraints & Dynamic Redraw
    # =========================================================================
    def _sync_roi_patch_from_spinboxes(self) -> None:
        """Clear the transient selection outline; ROI bounds remain in the controls."""
        if self._roi_patch is None:
            return
        patch = self._roi_patch
        self._roi_patch = None
        if patch.axes is not None:
            patch.remove()
        self._blit_frame()

    def _on_roi_x0_changed(self) -> None:
        """Ensure minimum span of 64 px (push X End up if needed) and redraw ROI."""
        if self._is_updating_roi:
            return
        self._is_updating_roi = True
        try:
            x0 = self.spn_roi_x0.value()
            x1 = self.spn_roi_x1.value()
            if x1 - x0 < 64:
                x1 = min(2560, x0 + 64)
                if x1 == 2560:
                    x0 = 2560 - 64
                self.spn_roi_x0.setValue(x0)
                self.spn_roi_x1.setValue(x1)
        finally:
            self._is_updating_roi = False
        self._sync_roi_patch_from_spinboxes()

    def _on_roi_x1_changed(self) -> None:
        """Ensure minimum span of 64 px (push X Start down if needed) and redraw ROI."""
        if self._is_updating_roi:
            return
        self._is_updating_roi = True
        try:
            x1 = self.spn_roi_x1.value()
            x0 = self.spn_roi_x0.value()
            if x1 - x0 < 64:
                x0 = max(0, x1 - 64)
                if x0 == 0:
                    x1 = 64
                self.spn_roi_x0.setValue(x0)
                self.spn_roi_x1.setValue(x1)
        finally:
            self._is_updating_roi = False
        self._sync_roi_patch_from_spinboxes()

    def _roi_vertical_limits(self) -> tuple[int, int, int, bool]:
        """Return sensor height, Y step, minimum height, and symmetry requirement."""
        height = int(self.camera.get_sensor_info().get("height", 2160))
        limits = self.camera.get_roi_limits()
        step_y = max(1, int(limits["steps"][1]))
        min_height = max(1, int(limits["minimum"][1]))
        symmetric_y = bool(limits["symmetric"][1])
        return height, step_y, min_height, symmetric_y

    def _update_roi_constraint_ui(self) -> None:
        """Show the connected camera's Y ROI capability without altering raw coordinates."""
        height, step_y, min_height, symmetric_y = self._roi_vertical_limits()
        self._is_updating_roi = True
        try:
            self.spn_roi_y0.setSingleStep(step_y)
            self.spn_roi_y1.setSingleStep(step_y)
            if symmetric_y:
                half_minimum = (min_height + 1) // 2
                # Accept a coordinate from either half, then map it to the
                # hardware-required mirrored pair in the value-change handler.
                self.spn_roi_y0.setRange(0, height)
                self.spn_roi_y1.setRange(min(height, height // 2 + half_minimum), height)
                y0 = min(self.spn_roi_y0.value(), max(0, height // 2 - half_minimum))
                self.spn_roi_y0.setValue(y0)
                self.spn_roi_y1.setValue(height - y0)
                self.lbl_roi_y_axis.setText("Y (sym):")
                self.lbl_roi_hint.setText(
                    f"Y bounds must mirror around {height // 2}; X uses 4-pixel steps."
                )
            else:
                self.spn_roi_y0.setRange(0, height)
                self.spn_roi_y1.setRange(0, height)
                self.lbl_roi_y_axis.setText("Y:")
                self.lbl_roi_hint.setText(
                    f"Y bounds can be positioned independently; minimum height {min_height} px. "
                    "X uses 4-pixel steps."
                )
        finally:
            self._is_updating_roi = False
        self._sync_roi_patch_from_spinboxes()

    def _on_roi_y0_changed(self) -> None:
        """Keep Y bounds valid while preserving off-center placement when supported."""
        if self._is_updating_roi:
            return
        height, _step_y, min_height, symmetric_y = self._roi_vertical_limits()
        self._is_updating_roi = True
        try:
            y0, y1 = self.spn_roi_y0.value(), self.spn_roi_y1.value()
            if symmetric_y:
                half_minimum = (min_height + 1) // 2
                lower = min(y0, height - y0, height // 2 - half_minimum)
                y0 = max(0, lower)
                y1 = height - y0
            elif y1 - y0 < min_height:
                y1 = min(height, y0 + min_height)
                if y1 - y0 < min_height:
                    y0 = max(0, y1 - min_height)
            self.spn_roi_y0.setValue(y0)
            self.spn_roi_y1.setValue(y1)
        finally:
            self._is_updating_roi = False
        self._sync_roi_patch_from_spinboxes()

    def _on_roi_y1_changed(self) -> None:
        """Keep the Y span valid without recentering an asymmetric ROI."""
        if self._is_updating_roi:
            return
        height, _step_y, min_height, symmetric_y = self._roi_vertical_limits()
        self._is_updating_roi = True
        try:
            y0, y1 = self.spn_roi_y0.value(), self.spn_roi_y1.value()
            if symmetric_y:
                half_minimum = (min_height + 1) // 2
                y1 = max(height // 2 + half_minimum, min(height, y1))
                y0 = height - y1
            elif y1 - y0 < min_height:
                y0 = max(0, y1 - min_height)
                if y1 - y0 < min_height:
                    y1 = min(height, y0 + min_height)
            self.spn_roi_y0.setValue(y0)
            self.spn_roi_y1.setValue(y1)
        finally:
            self._is_updating_roi = False
        self._sync_roi_patch_from_spinboxes()

    def _toggle_draw_roi(self, checked: bool) -> None:
        if checked:
            self._append_log("[ROI] Draw mode active: Drag a rectangle on the camera image.")
        else:
            self._on_canvas_button_release(None)

    @staticmethod
    def _snap_roi_span(start: float, end: float, sensor_size: int,
                       step: int, minimum: int) -> tuple[int, int]:
        """Round a drawn interval outward to hardware steps and minimum size."""
        step = max(1, step)
        minimum_span = ((minimum + step - 1) // step) * step
        lower = max(0, int(np.floor(start / step)) * step)
        upper = min(sensor_size, int(np.ceil(end / step)) * step)
        if upper - lower < minimum_span:
            upper = min(sensor_size, lower + minimum_span)
            if upper - lower < minimum_span:
                lower = max(0, upper - minimum_span)
                lower = (lower // step) * step
                upper = min(sensor_size, lower + minimum_span)
        return lower, upper

    def _on_roi_drawn(self, start_x: float, start_y: float, end_x: float, end_y: float) -> None:
        """Snap a drawn rectangle to hardware steps while preserving its placement."""
        x_min, x_max = sorted([start_x, end_x])
        y_min, y_max = sorted([start_y, end_y])

        # Outer bound to 4-pixel steps so no user-drawn area is clipped
        x0 = int(np.floor(x_min / 4.0) * 4)
        x1 = int(np.ceil(x_max / 4.0) * 4)
        x0 = max(0, min(2496, x0))
        x1 = max(x0 + 64, min(2560, x1))

        height, step_y, min_height, symmetric_y = self._roi_vertical_limits()
        if symmetric_y:
            center_y = height / 2
            max_dist = max(abs(center_y - y_min), abs(y_max - center_y), min_height / 2)
            y0 = int(np.floor((center_y - max_dist) / step_y) * step_y)
            y0 = max(0, min(height // 2, y0))
            y1 = height - y0
        else:
            y0, y1 = self._snap_roi_span(y_min, y_max, height, step_y, min_height)

        self._is_updating_roi = True
        try:
            self.spn_roi_x0.setValue(x0)
            self.spn_roi_x1.setValue(x1)
            self.spn_roi_y0.setValue(y0)
            self.spn_roi_y1.setValue(y1)
        finally:
            self._is_updating_roi = False

        # Keep the selected coordinates in the controls; do not leave an outline.
        self._sync_roi_patch_from_spinboxes()

        self._append_log(
            f"[ROI SELECTED] X:[{x0}, {x1}], Y:[{y0}, {y1}] ({x1-x0}x{y1-y0} px).\n"
            f"               Measurement uses these bounds automatically; Show ROI zooms the view."
        )

    def _deactivate_draw_roi(self) -> None:
        """Deactivate draw-ROI mode and uncheck the button."""
        self._is_dragging_roi = False
        if self.active_live_task is not None:
            self.active_live_task.acknowledge_frame()
        self._on_canvas_button_release(None)
        self._uncheck_draw_roi()

    def _uncheck_draw_roi(self) -> None:
        """Leave drawing mode without recursively handling the button toggle."""
        was_blocked = self.btn_draw_roi.blockSignals(True)
        self.btn_draw_roi.setChecked(False)
        self.btn_draw_roi.blockSignals(was_blocked)

    def _entered_roi(self) -> tuple[int, int, int, int]:
        """Read absolute, upper-exclusive sensor coordinates, committing typed text."""
        controls = (self.spn_roi_x0, self.spn_roi_y0, self.spn_roi_x1, self.spn_roi_y1)
        for control in controls:
            control.interpretText()
        return tuple(control.value() for control in controls)

    def _show_empty_picture(self) -> None:
        """Show the full sensor in black until the first frame, like the LabVIEW panel."""
        sensor = self.camera.get_sensor_info()
        self.axis.tick_params(axis="both", labelbottom=False, labelleft=False, colors="#263542")
        self.axis.set_facecolor("black")
        self.axis.set_xlim(0, int(sensor["width"]))
        self.axis.set_ylim(int(sensor["height"]), 0)

    def _set_view_limits(self) -> None:
        """Apply independent view bounds without changing sensor or acquisition ROI."""
        bounds = self._view_roi or self._current_displayed_roi
        if bounds is not None:
            x0, y0, x1, y1 = bounds
            self.axis.set_xlim(x0, x1)
            self.axis.set_ylim(y1, y0)

    def _apply_roi(self) -> None:
        """Zoom the image to the entered absolute coordinates; issue no camera commands."""
        self._view_roi = self._entered_roi()
        self._deactivate_draw_roi()
        self._set_view_limits()
        self._plot_background = None
        self.canvas.draw_idle()

    def _reset_full_sensor(self) -> None:
        """Show full sensor coordinates while preserving acquisition X/Y values."""
        sensor = self.camera.get_sensor_info()
        self._view_roi = (0, 0, int(sensor["width"]), int(sensor["height"]))
        self._set_view_limits()
        self._plot_background = None
        self.canvas.draw_idle()

    def _request_roi_change(self, roi: tuple[int, int, int, int], *, full_sensor: bool) -> None:
        """Serialize ROI changes with live acquisition and reject duplicate clicks.

        No button calls this now: Show ROI only zooms the view and a
        measurement applies the typed ROI itself (ScanSequenceTask). Kept with
        its safety test as the one serialized path for a hardware ROI change.
        """
        if self._configuration_busy() or self.active_preview_task is not None or self._hardware_state_unknown:
            return
        if self.active_trigger_task is not None:
            self._append_log("[ROI] Wait for the trigger mode change to finish.")
            return
        if not self.camera.is_connected:
            self._append_log("[ROI] Connect the camera with GO before changing sensor ROI.")
            return
        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            self._append_log("[ROI] Cannot change sensor ROI during a measurement scan.")
            return

        self._configuration_controls(True)
        self._roi_change_pending = True
        self._roi_change_succeeded = False
        self._append_log(f"[ROI REQUEST] {self._cached_roi()} -> {roi}")
        self._roi_change_full_sensor = full_sensor
        self._resume_live_after_roi = self._is_live_active
        if self.active_live_task is not None:
            self._stop_live(after_stop=lambda: self._start_roi_task(roi))
        else:
            self._start_roi_task(roi)

    def _start_roi_task(self, roi: tuple[int, int, int, int]) -> None:
        """Apply a ROI in a worker after the live camera buffer is idle."""
        if self._closing:
            self._roi_change_pending = False
            self.close()
            return
        self.active_roi_task = CameraRoiTask(self.scan_manager, roi)
        self.active_roi_task.roi_applied.connect(self._on_roi_task_applied)
        self.active_roi_task.error_occurred.connect(self._on_roi_task_error)
        self.active_roi_task.finished.connect(self._on_roi_task_finished)
        self.active_roi_task.start()

    def _on_roi_task_applied(self, roi: tuple[int, int, int, int]) -> None:
        """Update the display outline after the camera confirms the new ROI."""
        self._roi_change_succeeded = True
        self._current_displayed_roi = None
        if self._roi_change_full_sensor:
            self._append_log(
                "[FULL SENSOR] Switched readout to full 2560x2160. "
                "Configured ROI preserved; the next measurement applies it."
            )
            self._sync_roi_patch_from_spinboxes()
        else:
            x0, y0, x1, y1 = roi
            self._append_log(
                f"[ROI APPLIED] Sensor readout set to X:[{x0}, {x1}], "
                f"Y:[{y0}, {y1}] ({x1-x0}x{y1-y0} px)."
            )
            self._deactivate_draw_roi()
            self._sync_roi_patch_from_spinboxes()
            self._clear_paused_scan("Hardware ROI modified")

    def _on_roi_task_error(self, error: str) -> None:
        """Report a rejected ROI while leaving the camera's prior setting intact."""
        self._roi_change_succeeded = False
        if getattr(self.camera, "state_unknown", False):
            self._hardware_state_unknown = True
        self._append_log(f"[ROI ERROR] {error}")
        self.lbl_system_status.setText("Status: Sensor ROI change failed")
        QMessageBox.warning(self, "Sensor ROI Change Failed", error)

    def _on_roi_task_finished(self) -> None:
        """Restore controls and preview only after the ROI worker has exited."""
        task = self.active_roi_task
        self.active_roi_task = None
        if task is not None:
            task.deleteLater()
        self._roi_change_pending = False
        self._configuration_controls(False)
        self.btn_apply_roi.setEnabled(not self._hardware_state_unknown)
        self.btn_full_sensor.setEnabled(True)
        self.btn_draw_roi.setEnabled(True)
        resume_live = self._resume_live_after_roi and self._roi_change_succeeded
        self._resume_live_after_roi = False
        if self._closing:
            self.close()
        elif resume_live:
            self._start_live()
        elif self._roi_change_succeeded:
            self._capture_single_preview()
        self._refresh_disconnect_button()

    # =========================================================================
    # Two-Way Automatic Calculation & Display Sync for Experiment Parameters
    # =========================================================================
    def _open_start_at_motor(self, position_mm: float) -> None:
        """Set Start to the motor's position (mm) when it connects; nothing moves.

        End follows from Step and Steps. A Start or End the operator changed is
        kept, and so is the range of a paused measurement.
        """
        if self._scan_range_edited or self._paused_step is not None:
            return
        self.spn_start_val.setValue(position_mm)
        self._scan_range_edited = False  # set by this change, not by the operator
        self._append_log(f"[MOTOR] Start set to the motor's position, {self.spn_start_val.value():.4f} mm.")

    def _on_start_val_changed(self) -> None:
        if self._is_updating_range:
            return
        self._scan_range_edited = True
        self._is_updating_range = True
        try:
            start = self.spn_start_val.value()
            step_size = self.spn_step_size.value()
            num_steps = self.spn_num_steps.value()
            self.spn_end_val.setValue(start + (num_steps - 1) * step_size)
            self._update_progress_display()
        finally:
            self._is_updating_range = False

    def _on_step_size_changed(self) -> None:
        if self._is_updating_range:
            return
        self._is_updating_range = True
        try:
            start = self.spn_start_val.value()
            step_size = self.spn_step_size.value()
            num_steps = self.spn_num_steps.value()
            self.spn_end_val.setValue(start + (num_steps - 1) * step_size)
            self._update_progress_display()
        finally:
            self._is_updating_range = False

    def _on_num_steps_changed(self) -> None:
        if self._is_updating_range:
            return
        self._is_updating_range = True
        try:
            start = self.spn_start_val.value()
            step_size = self.spn_step_size.value()
            num_steps = self.spn_num_steps.value()
            self.spn_end_val.setValue(start + (num_steps - 1) * step_size)
            self.spn_step_size.setEnabled(num_steps > 1)
            self._update_progress_display()
        finally:
            self._is_updating_range = False

    def _on_end_val_changed(self) -> None:
        if self._is_updating_range:
            return
        self._scan_range_edited = True
        self._is_updating_range = True
        try:
            start = self.spn_start_val.value()
            end_val = self.spn_end_val.value()
            num_steps = self.spn_num_steps.value()
            if num_steps == 1:
                # Either endpoint edits the one setpoint; spacing is unused.
                self.spn_start_val.setValue(end_val)
            else:
                self.spn_step_size.setValue((end_val - start) / (num_steps - 1))
            self._update_progress_display()
        finally:
            self._is_updating_range = False

    def _clear_paused_scan(self, reason: str = "") -> None:
        if self._paused_step is not None:
            self._paused_step = None
            self._refresh_motor_controls()
            self._paused_run_id = None
            self._current_run_id = None
            self._scan_active_elapsed_s = 0.0
            self._scan_segment_started_at = None
            self.btn_cut_measurement.setVisible(False)
            self.btn_take_measurement.setText("Take Measurement")
            self._measurement_dir = None
            if reason:
                self._append_log(f"[SCAN RESET] {reason}. Next scan starts from Step 1.")

    @staticmethod
    def _step_count_label(count: int) -> str:
        """Format a scan-point count for status text."""
        return f"{count} {'step' if count == 1 else 'steps'}"

    def _show_scan_progress(self, state: str, param_name: str, value: float) -> None:
        """Show the scan state and position; "(mm)" is left out here only, never in saved names."""
        self.lbl_scan_progress.setText(
            f"Scan Progress: {state} | {param_name.removesuffix(' (mm)')}: {value:.4f}"
        )

    def _update_progress_display(self) -> None:
        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            return
        if self._paused_step is not None:
            self._clear_paused_scan(reason="Parameters modified")
        start = self.spn_start_val.value()
        total_steps = self.spn_num_steps.value()
        param_name = self.txt_scan_param.text().strip() or "Setpoint"
        self._show_scan_progress(f"Ready (0 of {self._step_count_label(total_steps)})", param_name, start)

    def _on_exposure_changed(self, value_ms: float) -> None:
        """Commit exposure in a worker after the live reader has stopped."""
        if not self.camera.is_connected:
            return
        if self._configuration_busy() or self._hardware_state_unknown:
            self.spn_exposure.blockSignals(True)
            self.spn_exposure.setValue(self.camera._exposure_time_s * 1000)
            self.spn_exposure.blockSignals(False)
            return
        if self.active_preview_task is not None:
            return  # _on_preview_task_finished applies the box
        self._resume_live_after_exposure = self._is_live_active
        self._exposure_change_pending = True
        self._append_log(f"[EXPOSURE REQUEST] {self.camera._exposure_time_s:.6f} s -> {value_ms / 1000:.6f} s")
        self._configuration_controls(True)
        if self.active_live_task is not None:
            self._stop_live(after_stop=lambda: self._start_exposure_change(value_ms / 1000))
        else:
            self._start_exposure_change(value_ms / 1000)

    def _exposure_box_differs(self) -> bool:
        """Whether the box shows another exposure (ms) than the one the camera was last asked for."""
        half_a_digit = 0.5 * 10 ** -self.spn_exposure.decimals()
        asked_ms = self.camera.get_requested_exposure_time() * 1000
        return abs(self.spn_exposure.value() - asked_ms) > half_a_digit

    def _commit_typed_exposure(self) -> bool:
        """Use an exposure typed without Enter for the measurement being started.

        Returns False while the camera is still being set to it;
        ``_on_exposure_finished`` then starts the measurement. Call only while
        no other camera command is running.
        """
        self.spn_exposure.interpretText()  # a new value starts the change (valueChanged)
        self._measure_after_exposure = self._exposure_change_pending or self.active_exposure_task is not None
        return not self._measure_after_exposure

    def _start_exposure_change(self, exposure_s: float) -> None:
        """Run exposure configuration without waiting on the Qt event thread."""
        self._exposure_change_pending = False
        if self._closing:
            self.close()
            return
        if self._hardware_state_unknown or getattr(self.camera, "state_unknown", False):
            # Stopping the live view failed: send nothing to a camera in an unknown state.
            self._measure_after_exposure = self._resume_live_after_exposure = False
            self._configuration_controls(False)
            return
        self._exposure_change_succeeded = False
        self.active_exposure_task = CameraExposureTask(self.scan_manager, exposure_s)
        self.active_exposure_task.exposure_applied.connect(self._on_exposure_applied)
        self.active_exposure_task.error_occurred.connect(self._on_exposure_error)
        self.active_exposure_task.finished.connect(self._on_exposure_finished)
        self.active_exposure_task.start()

    def _on_exposure_applied(self, exposure_s: float) -> None:
        """Show the requested exposure; log it with the camera's armed readback (s)."""
        self._exposure_change_succeeded = True
        requested_s = self.camera.get_requested_exposure_time()
        self.spn_exposure.blockSignals(True)
        self.spn_exposure.setValue(requested_s * 1000)
        self.spn_exposure.blockSignals(False)
        self._append_log(f"[EXPOSURE] Requested {requested_s:.6f} s; camera runs at {exposure_s:.6f} s.")

    def _on_exposure_error(self, error: str) -> None:
        """Report failed readback; do not automatically resume acquisition."""
        if getattr(self.camera, "state_unknown", False):
            self._hardware_state_unknown = True
            self.lbl_system_status.setText("Status: Camera state unknown; reconnect required")
        self._append_log(f"[EXPOSURE ERROR] {error}")
        self.spn_exposure.blockSignals(True)
        self.spn_exposure.setValue(self.camera._exposure_time_s * 1000)
        self.spn_exposure.blockSignals(False)
        QMessageBox.warning(self, "Exposure Change Failed", error)

    def _on_exposure_finished(self) -> None:
        """Restore controls immediately when the exposure worker completes."""
        task, self.active_exposure_task = self.active_exposure_task, None
        if task is not None:
            task.deleteLater()
        self._configuration_controls(False)
        resume = self._resume_live_after_exposure and self._exposure_change_succeeded
        self._resume_live_after_exposure = False
        measure = self._measure_after_exposure and self._exposure_change_succeeded
        self._measure_after_exposure = False
        if self._closing:
            self.close()
            return
        if resume:
            self._start_live()
        if measure:
            self._toggle_measurement_scan()

    # =========================================================================
    # Storage Directory Handlers
    # =========================================================================
    def _on_storage_dir_edited(self) -> None:
        # The text is a pending destination; filesystem validation belongs to the scan worker.
        if self.active_scan_task is not None:
            self.txt_storage_dir.setText(str(self.scan_manager.storage_dir))

    def _browse_directory(self) -> None:
        if self.active_scan_task is not None:
            return
        chosen_dir = QFileDialog.getExistingDirectory(
            self, "Select Destination Folder for HDF5 Datasets", self.txt_storage_dir.text()
        )
        if chosen_dir:
            self.txt_storage_dir.setText(chosen_dir)
            self._append_log(f"[STORAGE] Destination folder set to: {chosen_dir}")

    def _open_storage_folder(self) -> None:
        if self.active_storage_task is not None:
            return
        task = StorageDirectoryTask(self.txt_storage_dir.text().strip())
        self.active_storage_task = task
        task.error_occurred.connect(lambda error: QMessageBox.warning(self, "Unable to Open Folder", error))
        task.finished.connect(self._on_storage_task_finished)
        task.start()

    def _on_storage_task_finished(self):
        """Release folder-worker ownership and complete a pending cooperative close."""
        task, self.active_storage_task = self.active_storage_task, None
        if task is not None: task.deleteLater()
        if self._closing: self.close()

    # =========================================================================
    # Automated Scan Execution & Pause / Resume Coordination
    # =========================================================================
    def _configure_writer_memory(self) -> None:
        """Apply the application's queue and free-memory reserve (bytes) before measurements."""
        self.scan_manager.set_writer_queue_memory(
            int(APPLICATION_WRITER_QUEUE_GIB * 2**30),
            reserve_bytes=int(APPLICATION_WRITER_MEMORY_RESERVE_GIB * 2**30),
        )

    def _run_parameter_name(self) -> str:
        """Name saved and shown for the current measurement's steps.

        The Param box names labels; a motor scan's steps are real motor
        positions and always get the same name.
        """
        if self._run_moves_motor:
            from hhg_control.scan.motor_scan import DEFAULT_PARAMETER_NAME

            return DEFAULT_PARAMETER_NAME
        return self.txt_scan_param.text().strip() or "Setpoint"

    def _measurement_fingerprint(self):
        """Identify a paused run's scientific settings and frozen output selection."""
        return (self.camera._exposure_time_s, self.camera._readout_mode,
                self.camera._trigger_mode, self._cached_roi(), self.spn_frames.value(),
                self.spn_start_val.value(), self.spn_step_size.value(), self.spn_num_steps.value(),
                self.txt_scan_param.text(), self.txt_file_header.text(),
                os.path.normcase(os.path.abspath(os.path.expanduser(self.txt_storage_dir.text().strip()))),
                tuple(self._scan_metadata_values().items()))

    def _on_take_measurement_clicked(self) -> None:
        """Apply the text of the box being edited, then start (or stop) the measurement.

        If that starts an exposure change, ``_on_exposure_finished`` starts the
        measurement. A click during any other camera command is still refused.
        """
        if not self._configuration_busy():
            self.btn_take_measurement.setFocus()  # commits the text, as clicking elsewhere does
            if self._exposure_change_pending or self.active_exposure_task is not None:
                self._measure_after_exposure = True
                return
        self._toggle_measurement_scan()

    def _toggle_measurement_scan(self) -> None:
        """Start scan, stop in-progress scan, or continue paused scan."""
        if not self.camera.is_connected:
            self._connect_camera(after_connect=self._toggle_measurement_scan, records_data=True)
            return

        # If scan is already running, this button functions as Stop
        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            self._on_stop_clicked()
            return

        motor_task = self.active_motor_task
        if motor_task is not None and (self.motor is None or motor_task.label == "Read motor position"):
            # Still connecting (e.g. Take Measurement right after opening the window).
            self._measure_when_motor_ready = True
            self._append_log("[SCAN] Waiting for the TC motor before measuring...")
            self.lbl_system_status.setText("Status: Waiting for the TC motor before measuring...")
            return
        self._measure_when_motor_ready = False  # this click replaces a waiting one

        if self._disk_test_running():
            message = "Wait for the disk test in the Tests dialog to finish (or stop it): it competes for the data drive."
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.information(self, "Disk test running", message)
            self._resume_live_if_scan_not_started()
            return

        if self._configuration_busy() or self.active_preview_task is not None or self._hardware_state_unknown:
            self._append_log("[SCAN] Wait for the trigger mode change to finish.")
            return

        if self._roi_change_pending:
            self._append_log("[SCAN] Wait for the hardware ROI change to finish before measuring.")
            self._resume_live_if_scan_not_started()
            return

        if not self._commit_typed_exposure():
            return  # the measurement starts as soon as the camera has the typed exposure

        # Stop live stream cleanly before starting multi-step scan
        if self.active_live_task is not None:
            self._resume_live_after_scan = self._is_live_active
            self._stop_live(after_stop=self._toggle_measurement_scan)
            return

        selected_roi = self._entered_roi()

        requested_trigger = (
            TriggerMode.EXTERNAL_EXPOSURE_START
            if self.chk_external_trigger.isChecked() else TriggerMode.AUTO_SEQUENCE
        )
        try:
            actual_trigger = self.camera._trigger_mode
        except Exception as exc:
            message = f"Cannot verify the camera's active trigger mode: {exc}"
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "Trigger Readback Failed", message)
            self._resume_live_if_scan_not_started()
            return
        if actual_trigger != requested_trigger:
            message = (
                f"Trigger checkbox requests {requested_trigger.value}, but camera reports "
                f"{actual_trigger.value}. Reapply the trigger selection before measuring."
            )
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "Trigger Mode Mismatch", message)
            self._resume_live_if_scan_not_started()
            return

        # On "Continue", a measurement recorded without moving stays that way, also when
        # changed settings make it a new run below. One measurement never mixes real
        # positions with labels.
        move = self._paused_step is None or self._run_moves_motor
        fingerprint = self._measurement_fingerprint()
        # The exposure box decides, like the ROI boxes: if the camera has another
        # exposure (s) for any reason, the worker sets the box's before recording.
        box_exposure_s = self.spn_exposure.value() / 1000.0 if self._exposure_box_differs() else None
        if self._paused_step is not None and (fingerprint != self._run_fingerprint or box_exposure_s is not None):
            self._clear_paused_scan("Acquisition settings or destination changed; starting a new run.")
        start_step = self._paused_step if self._paused_step is not None else 0
        if self._paused_step is None:
            self._current_run_id = datetime.now().strftime("%Y%m%dT%H%M%S_%f")
            self._scan_active_elapsed_s = 0.0
            self._run_fingerprint = (fingerprint if box_exposure_s is None
                                     else (box_exposure_s, *fingerprint[1:]))
        else:
            self._current_run_id = self._paused_run_id

        target_dir = Path(self.txt_storage_dir.text().strip()).expanduser().resolve()
        remaining_steps = self.spn_num_steps.value() - start_step
        raw_bytes = (
            (selected_roi[2] - selected_roi[0]) * (selected_roi[3] - selected_roi[1])
            * 2 * self.spn_frames.value() * remaining_steps
        )
        required_bytes = int(raw_bytes * 1.1) + 100_000_000
        try:
            filesystem_path(target_dir).mkdir(parents=True, exist_ok=True)
            free_bytes = shutil.disk_usage(filesystem_path(target_dir)).free
        except OSError as exc:
            message = f"Cannot use or check free space in {target_dir}: {exc}"
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "Storage Check Failed", message)
            self._resume_live_if_scan_not_started()
            return
        if required_bytes > free_bytes:
            message = (
                f"This measurement needs about {required_bytes / 1024**3:.1f} GiB "
                f"for {remaining_steps} remaining steps; only {free_bytes / 1024**3:.1f} GiB "
                "is free. Reduce ROI, frames, or steps, or choose a drive with more space."
            )
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "Insufficient Storage", message)
            self._resume_live_if_scan_not_started()
            return
        motor_plan = self._prepare_motor_plan(start_step, move=move)
        if motor_plan is False:
            self._resume_live_if_scan_not_started()
            return
        self._run_moves_motor = motor_plan is not None

        scan_metadata = self._scan_metadata_values()
        try:
            measurement_attrs = scan_metadata_attrs(scan_metadata)
        except (TypeError, ValueError) as exc:
            message = f"Scan metadata cannot be saved: {exc}"
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "Scan Metadata", message)
            self._resume_live_if_scan_not_started()
            return

        # Every measurement gets its own folder named after its header, with
        # its scan metadata as text; a continued (paused) measurement keeps
        # writing into the same folder.
        new_folder = start_step == 0 or self._measurement_dir is None
        try:
            if new_folder:
                self._measurement_dir = new_measurement_folder(
                    target_dir, self.txt_file_header.text().strip() or "HHG_Scan")
                write_scan_metadata_sidecar(self._measurement_dir, scan_metadata,
                                            run_id=self._current_run_id or "")
            self.scan_manager.set_storage_dir(self._measurement_dir)
        except OSError as exc:
            message = f"Cannot create the measurement folder in {target_dir}: {exc}"
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "Storage Check Failed", message)
            self._resume_live_if_scan_not_started()
            return
        self._configure_writer_memory()
        if new_folder:
            self._remember_scan_metadata(scan_metadata)
            self._append_log(f"[SCAN] Saving this measurement in {self._measurement_dir} "
                             f"(scan metadata: {SIDECAR_NAME} and every step file)")

        self._scan_completed_successfully = False
        self._scan_preflight_failed = False
        self._set_ui_scanning_state(is_scanning=True)

        exp_name = self.txt_file_header.text().strip() or "HHG_Scan"
        param_name = self._run_parameter_name()
        start_val = self.spn_start_val.value()
        step_size = self.spn_step_size.value()
        num_steps = self.spn_num_steps.value()
        num_frames = self.spn_frames.value()
        curr_val = start_val + start_step * step_size

        self._show_scan_progress(f"Step {start_step + 1} of {num_steps} (Acquiring...)", param_name, curr_val)
        self.lbl_system_status.setText(
            f"Status: Scan in Progress [Step {start_step + 1} of {num_steps}]..."
        )
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #0d6efd; padding-left: 8px;")

        if start_step > 0:
            self._append_log(
                f"[SCAN RESUME] Continuing scan from Step {start_step} (Step {start_step + 1} of {num_steps}) "
                f"at {param_name} = {curr_val:.4f}."
            )
        else:
            self._append_log(
                f"[SCAN START][PHYSICAL] Initiating scan: "
                f"{self._step_count_label(num_steps)} from {start_val:.4f} to "
                f"{self.spn_end_val.value():.4f} | Param: '{param_name}' | Frames/step: {num_frames}"
            )

        self.active_scan_task = ScanSequenceTask(
            scan_mgr=self.scan_manager,
            exp_name=exp_name,
            param_name=param_name,
            start_val=start_val,
            step_size=step_size,
            num_steps=num_steps,
            num_frames=num_frames,
            start_step=start_step,
            run_id=self._current_run_id,
            expected_roi=selected_roi, expected_trigger=requested_trigger, exposure_s=box_exposure_s,
            measurement_attrs=measurement_attrs,
            motor=self.motor if motor_plan is not None else None,
            motor_plan=motor_plan, motor_source="physical", motor_gate=self._motor_gate,
            standing_motor=self._standing_motor() if motor_plan is None else None,
        )
        self.active_scan_task.motor_step_recorded.connect(self._on_motor_step_recorded)
        self.active_scan_task.motor_status.connect(self._show_motor_status)
        self.active_scan_task.step_started.connect(self._on_scan_step_started)
        self.active_scan_task.step_completed.connect(self._on_scan_step_completed)
        self.active_scan_task.scan_finished.connect(self._on_scan_finished)
        self.active_scan_task.scan_aborted.connect(self._on_scan_aborted)
        self.active_scan_task.error_occurred.connect(self._on_scan_error)
        self.active_scan_task.finished.connect(self._on_scan_task_finished)
        self._scan_segment_started_at = perf_counter()
        self._scan_requested_roi = selected_roi
        self._scan_final_frame = None
        self._scan_preview_timer.start(100)
        self.active_scan_task.start()

    def _prepare_motor_plan(self, start_step: int, *, move: bool = True):
        """Return a MotorScanPlan, None to record without moving, or False if cancelled.

        Take Measurement moves the TC motor to Start from wherever it is and then to
        every step, without asking (lab choice, 2026-12-23); the range is logged. If
        the motor cannot do the scan the operator is asked, and can record without
        moving: the positions are then labels only, so a measurement in which nothing
        moves is never silent. ``move=False`` continues such a measurement. All limit
        checks are repeated in the worker before any motion.
        """
        from hhg_control.scan.motor_scan import MotorScanPlan

        labels_only = "[SCAN] Recording without moving the TC motor: positions are labels only."
        continuing = self._paused_step is not None
        if not move:
            self._append_log(labels_only)
            return None

        def ask(title: str, message: str):
            """The motor cannot do this scan: record with labels only (None), or cancel (False)."""
            if self._ask_motor_scan(title, message, can_stay=not continuing) == "stay":
                self._append_log(labels_only)
                return None
            self._append_log(f"[SCAN] Not started, nothing moved. {title}: {message.splitlines()[0]}")
            return False

        if continuing and (self.motor is None or self.active_motor_task is not None):
            message = ("This measurement moves the TC motor, which is not ready. Wait for it, or press "
                       "'Reconnect motor', then continue.")
            self._append_log(f"[SCAN BLOCKED] {message}")
            QMessageBox.warning(self, "TC motor", message)
            return False
        if self.motor is None:
            return ask("TC motor not connected", "The TC motor is not connected, so it will NOT move.")
        if self.active_motor_task is not None:
            return ask("TC motor busy", "The TC motor is still busy. Wait for it to finish before scanning with it.")
        try:
            plan = MotorScanPlan(
                start_mm=self.spn_start_val.value(), step_mm=self.spn_step_size.value(),
                num_steps=self.spn_num_steps.value(), frames_per_step=self.spn_frames.value(),
                move_timeout_s=MOTOR_MOVE_TIMEOUT_S,
                drift_tolerance_mm=MOTOR_DRIFT_TOLERANCE_MM, approach_mm=MOTOR_APPROACH_MM,
            )
        except ValueError as exc:
            return ask("Invalid motor scan", str(exc))
        first, last = plan.setpoint(start_step), plan.setpoint(plan.num_steps - 1)
        approach = plan.approach_point(start_step)
        limits = self.motor.limits
        problem = limits.target_problem(first) or limits.target_problem(last)
        if problem:
            return ask("TC motor", f"{problem}\n\nThis scan goes from {first:.4f} to {last:.4f} mm.")
        if approach is not None and limits.target_problem(approach):
            return ask("TC motor", f"The motor first goes {plan.approach_mm:g} mm before the first step, to "
                                   f"{approach:.4f} mm, which is outside {limits.range_text()}. "
                                   "Start a little further from the end.")
        # Setpoints lie on a straight line, so the two ends and the approach
        # point bound every step. validate_target applies the same rule as the
        # driver (limits, plus half an encoder count of margin) without any
        # serial I/O, so an endpoint the controller would refuse is caught here,
        # before a measurement folder is created.
        for value in (first, last) + ((approach,) if approach is not None else ()):
            try:
                self.motor.driver.validate_target(value)
            except MotorSafetyError as exc:
                hint = "" if self.motor.motion_enabled else " Press Disconnect, then GO, to reconnect the motor."
                return ask("TC motor", f"{exc}{hint}")
        here = f"{self._motor_position_mm:.4f} mm" if self._motor_position_mm is not None else "its position"
        self._append_log(
            f"[SCAN] This measurement moves the TC motor from {here} to {first:.4f} mm "
            + (f"(approached from {approach:.4f} mm) " if approach is not None else "")
            + f"and steps it to {last:.4f} mm: {plan.num_steps - start_step} steps of "
            f"{plan.step_mm * 1000:g} µm, settling {plan.settle_s:g} s at each."
        )
        return plan

    def _ask_motor_scan(self, title: str, message: str, *, can_stay: bool = True) -> str:
        """The motor cannot do the scan: ask for ``"stay"`` (labels only) or ``"cancel"`` (default)."""
        box = QMessageBox(QMessageBox.Icon.Warning, title, message, parent=self)
        if can_stay:
            box.setInformativeText("'Record without moving' writes the positions into the files as labels only.")
        stay = box.addButton("Record without moving", QMessageBox.ButtonRole.ActionRole) if can_stay else None
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return "stay" if stay is not None and box.clickedButton() is stay else "cancel"

    def _resume_live_if_scan_not_started(self) -> None:
        """Restore an interrupted live view when scan preflight blocks acquisition."""
        if self._resume_live_after_scan and not self._closing:
            self._resume_live_after_scan = False
            self._start_live()

    def _finish_scan_segment(self) -> float:
        """Return active scan seconds, excluding time spent paused between segments."""
        if self._scan_segment_started_at is not None:
            self._scan_active_elapsed_s += max(0.0, perf_counter() - self._scan_segment_started_at)
            self._scan_segment_started_at = None
        return self._scan_active_elapsed_s

    def _set_ui_scanning_state(self, is_scanning: bool) -> None:
        self.txt_storage_dir.setEnabled(not is_scanning)
        self.txt_file_header.setEnabled(not is_scanning)
        self.txt_scan_param.setEnabled(not is_scanning)
        for widget in self.scan_metadata_inputs.values():
            widget.setEnabled(not is_scanning)
        if is_scanning:
            self.btn_take_measurement.setText("Stop Measurement")
            self.btn_take_measurement.setStyleSheet(
                "QPushButton { font-weight: bold; font-size: 13px; background-color: #dc3545; color: white; padding: 8px; }"
            )
            self.btn_cut_measurement.setVisible(False)
            self.btn_go.setEnabled(False)
            self.spn_exposure.setEnabled(False)
            self.chk_external_trigger.setEnabled(False)
            self.spn_frames.setEnabled(False)
            self.spn_start_val.setEnabled(False)
            self.spn_end_val.setEnabled(False)
            self.spn_step_size.setEnabled(False)
            self.spn_num_steps.setEnabled(False)
            self.btn_apply_roi.setEnabled(True)
            self.btn_full_sensor.setEnabled(True)
            self.btn_draw_roi.setEnabled(True)
            self.btn_disconnect.setEnabled(False)
            for control in (self.btn_motor_connect, *self._motor_move_controls):
                control.setEnabled(False)
        else:
            self.btn_go.setEnabled(True)
            self.spn_exposure.setEnabled(True)
            self.chk_external_trigger.setEnabled(self.camera.is_connected and self.active_trigger_task is None)
            self.spn_frames.setEnabled(True)
            self.spn_start_val.setEnabled(True)
            self.spn_end_val.setEnabled(True)
            self.spn_step_size.setEnabled(self.spn_num_steps.value() > 1)
            self.spn_num_steps.setEnabled(True)
            self.btn_apply_roi.setEnabled(not self._roi_change_pending)
            self.btn_full_sensor.setEnabled(not self._roi_change_pending)
            self.btn_draw_roi.setEnabled(not self._roi_change_pending)
            self._refresh_disconnect_button()
            self._refresh_motor_controls()

    def _on_scan_step_started(
        self,
        step_idx: int,
        total_steps: int,
        param_val: float,
        param_name: str
    ) -> None:
        self._current_executing_step = step_idx
        self._show_scan_progress(f"Step {step_idx + 1} of {total_steps} (Acquiring...)", param_name, param_val)
        self.lbl_system_status.setText(
            f"Status: Scan in Progress [Step {step_idx + 1} of {total_steps}]..."
        )

    def _on_scan_step_completed(
        self,
        step_idx: int,
        total_steps: int,
        param_val: float,
        param_name: str,
        latest_frame: np.ndarray,
        h5_path: Path
    ) -> None:
        file_size_mb = h5_path.stat().st_size / (1024 * 1024)
        self._append_log(
            f"[SAVED][PHYSICAL] Step {step_idx + 1}/{total_steps} -> "
            f"{h5_path.name} ({file_size_mb:.2f} MB, {param_name}={param_val:.4f})"
        )
        # File progress must not force a repaint per file during acquisition.
        self._scan_final_frame = latest_frame
        self._show_scan_progress(f"Step {step_idx + 1} of {total_steps} (Saved)", param_name, param_val)

    def _on_scan_finished(self, total_steps: int) -> None:
        self._scan_completed_successfully = True
        elapsed_s = self._finish_scan_segment()
        self._paused_step = None
        self._paused_run_id = None
        self._current_run_id = None
        end_val = self.spn_end_val.value()
        param_name = self._run_parameter_name()
        self._show_scan_progress(f"Completed all {self._step_count_label(total_steps)}", param_name, end_val)
        self.lbl_system_status.setText(f"Status: Scan Completed Successfully ({self._step_count_label(total_steps)} saved)")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #198754; padding-left: 8px;")
        self._append_log(
            f"[SCAN COMPLETE][PHYSICAL] All {self._step_count_label(total_steps)} saved to disk. "
            f"Measurement duration: {elapsed_s:.2f} s."
        )
        pipeline = self.scan_manager.last_scan_pipeline
        durable_fps = pipeline.get("durable_fps")
        if durable_fps is not None:
            segment = " (resumed segment)" if pipeline.get("start_step", 0) else ""
            self._append_log(f"[MEASUREMENT COMPLETE] Durable FPS: {durable_fps:.1f}{segment}")
        self._scan_active_elapsed_s = 0.0

    def _on_scan_aborted(
        self,
        stopped_step_idx: int,
        total_steps: int,
        param_val: float,
        param_name: str
    ) -> None:
        self._scan_completed_successfully = False
        elapsed_s = self._finish_scan_segment()
        self._paused_step = stopped_step_idx
        self._paused_run_id = self._current_run_id
        self._show_scan_progress(f"Stopped at Step {stopped_step_idx + 1} of {total_steps}", param_name, param_val)
        self.lbl_system_status.setText(f"Status: Scan Stopped at Step {stopped_step_idx + 1} of {total_steps}")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #d97706; padding-left: 8px;")
        self._append_log(
            f"[SCAN STOPPED] Stopped at Step {stopped_step_idx + 1} of {total_steps}. "
            f"Active measurement duration: {elapsed_s:.2f} s.\n"
            f"              Click 'Continue from Step {stopped_step_idx + 1}' or 'Cut Measurement'."
        )

    def _cut_measurement(self) -> None:
        stopped = self._paused_step
        self._measurement_dir = None
        self._paused_step = None
        self._refresh_motor_controls()
        self._paused_run_id = None
        self._current_run_id = None
        self._scan_active_elapsed_s = 0.0
        self._scan_segment_started_at = None
        self.btn_cut_measurement.setVisible(False)
        self.btn_take_measurement.setText("Take Measurement")
        self.btn_take_measurement.setStyleSheet(
            "QPushButton { font-weight: bold; font-size: 13px; background-color: #0d6efd; color: white; padding: 8px; }"
        )
        total_steps = self.spn_num_steps.value()
        start_val = self.spn_start_val.value()
        param_name = self.txt_scan_param.text().strip() or "Setpoint"
        self._show_scan_progress(f"Ready (0 of {self._step_count_label(total_steps)})", param_name, start_val)
        self.lbl_system_status.setText("Status: Idle / Ready")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #198754; padding-left: 8px;")
        self._append_log(f"[SCAN FINALIZED] Scan cut at Step {stopped}. Next scan will start from Step 1.")

    def _on_scan_error(self, err_msg: str) -> None:
        if self.active_scan_task is not None:
            self.active_scan_task.preview.take_error()  # this handler and its dialog say it now
        self._scan_preflight_failed = self.active_scan_task is not None and not self.active_scan_task.acquisition_started
        self._hardware_state_unknown = self._hardware_state_unknown or getattr(self.camera, "state_unknown", False)
        self._scan_completed_successfully = False
        elapsed_s = self._finish_scan_segment()
        self._append_log(
            f"[ERROR] Scan execution error after {elapsed_s:.2f} s active measurement: {err_msg}"
        )
        self.lbl_system_status.setText("Status: Scan Error")
        self.lbl_system_status.setStyleSheet("font-weight: bold; font-size: 13px; color: #dc3545; padding-left: 8px;")
        resume_step = self._resume_step_after_error()
        if resume_step is not None:
            # Same as a STOP: the button becomes "Continue from Step N" (same
            # folder and run id, re-records the interrupted step) or "Cut".
            # Continue still re-runs every preflight (settings fingerprint,
            # disk space, motor READY and limits) before anything moves.
            self._paused_step = resume_step
            self._paused_run_id = self._current_run_id
            total = self.spn_num_steps.value()
            self._append_log(
                f"[SCAN STOPPED BY ERROR] Steps before Step {resume_step + 1} are saved; Step "
                f"{resume_step + 1} was not completed (any partial file is kept). Fix the cause, then "
                f"click 'Continue from Step {resume_step + 1}' to record Steps {resume_step + 1}–{total} "
                "into the same measurement folder, or 'Cut Measurement'."
            )
            err_msg += (f"\n\nSteps before Step {resume_step + 1} are saved. After fixing the cause, "
                        f"'Continue from Step {resume_step + 1}' finishes this measurement in the same "
                        "folder; 'Cut Measurement' ends it here.")
        elif self._paused_step is not None and getattr(self.active_scan_task, "step_attempted", False):
            # A continued segment recorded steps and then failed in a way that
            # must not be continued: the older "Continue from" step is stale and
            # would record saved steps twice. (If no step began, e.g. the motor
            # preflight refused, the earlier paused step is still correct.)
            self._clear_paused_scan("This measurement cannot be continued after that error")
        QMessageBox.warning(self, "Scan Execution Error", f"Scan error occurred:\n\n{err_msg}")

    def _resume_step_after_error(self) -> Optional[int]:
        """Step a failed scan may continue from, or None to end the measurement.

        Continue is offered only for a real measurement (not a Tests-dialog
        run) whose camera state is still known: an unknown camera state forces
        a disconnect, and after a file verification failure the task itself
        returns None (see ``ScanSequenceTask._resume_step_for``).
        """
        task = self.active_scan_task
        if type(task) is not ScanSequenceTask or self._closing:
            return None
        if self._hardware_state_unknown or getattr(self.camera, "state_unknown", False):
            return None
        if self._current_run_id is None or self._measurement_dir is None:
            return None
        return task.resume_step_after_error

    def _poll_measurement_preview(self) -> None:
        """Render opportunistically, budgeting roughly 10% GUI time for preview.

        The reader never waits for this timer. Pixel copies and painting happen
        here, on separate display arrays, with no extra SDK reads or HDF5 reads.
        """
        if self.active_scan_task is None:
            return
        self._show_recording_error(self.active_scan_task.preview.take_error())
        if self._is_dragging_roi:
            return
        if perf_counter() < self._preview_edit_until:
            return
        started = perf_counter()
        try:
            pending = self.active_scan_task.preview.take()
            if pending is None:
                return
            self._update_display(pending[0], meta=pending[1])
            # Reduce refresh frequency when canvas work is expensive.
            self._scan_preview_timer.setInterval(max(100, int((perf_counter() - started) * 10000)))
        except Exception as exc:
            self._scan_preview_timer.stop()
            self._append_log(f"[DISPLAY] Measurement preview stopped: {exc}")

    def _show_recording_error(self, reason: Optional[str]) -> None:
        """Say at once that the camera reader stopped, e.g. because its buffer is full.

        The error dialog (``_on_scan_error``) follows when the images still in
        memory are saved. That can take minutes on a slow disk.
        """
        if reason is None:
            return
        self._append_log(f"[ERROR] Recording stopped: {reason} Saving the images still in memory; "
                         "this can take a while. Do not close the window.")
        self.lbl_system_status.setText("Status: Recording stopped by an error - saving the rest")
        self.lbl_system_status.setStyleSheet(
            "font-weight: bold; font-size: 13px; color: #dc3545; padding-left: 8px;")

    def _on_scan_task_finished(self) -> None:
        # A cancelled reader can discover a failed stop during final cleanup.
        self._hardware_state_unknown = self._hardware_state_unknown or getattr(self.camera, "state_unknown", False)
        self._scan_preview_timer.stop()
        if self._scan_final_frame is not None and not self._closing:
            try:
                self._update_display(self._scan_final_frame, meta={"roi": self._scan_requested_roi})
            except Exception as exc:
                self._append_log(f"[DISPLAY] Final measurement preview failed: {exc}")
        self._scan_final_frame = None
        if self.active_scan_task is not None:
            self.active_scan_task.deleteLater()
            self.active_scan_task = None
        self._refresh_motor_controls()

        if self._paused_step is not None:
            self.btn_take_measurement.setText(f"Continue from Step {self._paused_step + 1}")
            self.btn_take_measurement.setStyleSheet(
                "QPushButton { font-weight: bold; font-size: 13px; background-color: #0d6efd; color: white; padding: 8px; }"
            )
            self.btn_take_measurement.setEnabled(True)
            self.btn_cut_measurement.setVisible(True)
            self.btn_cut_measurement.setEnabled(True)
        else:
            self.btn_take_measurement.setText("Take Measurement")
            self.btn_take_measurement.setStyleSheet(
                "QPushButton { font-weight: bold; font-size: 13px; background-color: #0d6efd; color: white; padding: 8px; }"
            )
            self.btn_take_measurement.setEnabled(True)
            self.btn_cut_measurement.setVisible(False)

        self._set_ui_scanning_state(is_scanning=False)
        if self._hardware_state_unknown:
            self._configuration_controls(False)
        try:
            self.scan_manager.set_storage_dir(Path(self.txt_storage_dir.text().strip()).expanduser())
        except OSError as exc:
            # The next measurement selects its own folder; finish the cleanup.
            self._append_log(f"[STORAGE] Could not reset the storage folder: {exc}")
        if self._phase_dialog is not None:
            self._phase_dialog.measurement_finished()
        if self.motor is not None and not self._closing:
            self._read_motor_position()

        # If user closed window while scan was aborting, finish close now
        if self._closing:
            self.close()
        elif self._resume_live_after_scan and (self._scan_completed_successfully or self._scan_preflight_failed):
            self._resume_live_after_scan = False
            self._append_log("[LIVE] Resuming live view after measurement.")
            self._start_live()
        else:
            self._resume_live_after_scan = False
        self._scan_completed_successfully = False

    def _append_log(self, message: str) -> None:
        self.txt_activity_log.append(message)

    def closeEvent(self, event) -> None:
        """Cooperatively stop workers before disconnecting the camera."""
        if self.delay_diagnostic.active:
            self._closing = True
            event.ignore()
            self.delay_diagnostic.stop()
            return
        self._is_live_active = False
        self._resume_live_after_scan = False
        self._after_live_stopped = None
        self._stop_generation += 1
        self._exposure_change_pending = self._mode_change_pending = False
        self._roi_change_pending = self._trigger_change_pending = False
        self._resume_live_after_exposure = self._resume_live_after_mode = False
        self._resume_live_after_roi = self._resume_live_after_trigger = False

        if self.active_scan_task is not None and self.active_scan_task.isRunning():
            self._closing = True
            self.active_scan_task.request_abort()
            event.ignore()
            return

        if self.active_live_task is not None and self.active_live_task.isRunning():
            self._closing = True
            self._stop_live()
            event.ignore()
            return

        if self.active_preview_task is not None and self.active_preview_task.isRunning():
            self._closing = True
            event.ignore()
            return

        if self.active_connect_task is not None and self.active_connect_task.isRunning():
            self._closing = True
            event.ignore()
            return

        if self.active_mode_task is not None and self.active_mode_task.isRunning():
            self._closing = True
            event.ignore()
            return

        if self.active_trigger_task is not None and self.active_trigger_task.isRunning():
            self._closing = True
            event.ignore()
            return

        if self.active_roi_task is not None and self.active_roi_task.isRunning():
            self._closing = True
            event.ignore()
            return

        if self.active_disconnect_task is not None and self.active_disconnect_task.isRunning():
            self._closing = True
            event.ignore()
            return

        if self.active_storage_task is not None:
            self._closing = True
            event.ignore()
            return
        if self.active_exposure_task is not None and self.active_exposure_task.isRunning():
            self._closing = True
            event.ignore()
            return
        if self.active_motor_task is not None:
            self._closing = True
            event.ignore()
            return
        if self.motor is not None:
            # Release the motor (confirmed standstill) in a worker, then close.
            self._closing = True
            self._disconnect_motor()
            event.ignore()
            return
        self._motor_poll_timer.stop()
        if self._motor_poll_task is not None:
            self._motor_poll_task.wait()  # its read already ended before the motor was released
        if self._phase_dialog is not None:
            if self._phase_dialog.is_busy():
                self._closing = True  # The dialog closes the window when its task ends.
                event.ignore()
                return
            self._phase_dialog.close()
        if not self._close_disconnect_done and (self.camera.is_connected or self._hardware_state_unknown):
            self._closing = True
            self._begin_camera_disconnect()
            event.ignore()
            return

        # A queued Matplotlib draw_idle callback can otherwise try to repaint
        # this canvas after Qt deletes its native widget.
        self.canvas._draw_pending = False
        event.accept()


# Re-export CameraPanel alias for backward compatibility
CameraPanel = CameraMainWindow


def main() -> None:
    app = QApplication(sys.argv)
    window = CameraMainWindow(metadata_settings=QSettings("HHGControl", "Camera"))
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
