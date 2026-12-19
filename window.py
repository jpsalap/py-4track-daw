"""Mini-DAW: 4-Channel Python Audio Mixer, Multitrack Recorder & Waveform Arrange View (PySide6)."""

import array
import math
import os
import re
import shutil
import sys
import threading
import time

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None

try:
    from PySide6.QtCore import QEvent, QObject, QRect, QSettings, Qt, QTimer, QUrl, Signal
    from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QFont, QKeySequence
    from PySide6.QtWidgets import (
        QApplication,
        QColorDialog,
        QFileDialog,
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QInputDialog,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMenu,
        QMessageBox,
        QProgressBar,
        QProgressDialog,
        QPushButton,
        QSizePolicy,
        QSplitter,
        QVBoxLayout,
        QWidget,
    )

    _PYSIDE6_IMPORT_ERROR = None
except Exception as _qt_exc:
    _PYSIDE6_IMPORT_ERROR = _qt_exc
    QObject = object  # type: ignore[assignment,misc]
    QMainWindow = object  # type: ignore[assignment,misc]
    QLineEdit = object  # type: ignore[assignment,misc]
    QLabel = object  # type: ignore[assignment,misc]

    def Signal(*_args, **_kwargs):  # type: ignore[no-redef]
        return None


try:
    import pyaudio

    _PYAUDIO_IMPORT_ERROR = None
except Exception as _exc:
    pyaudio = None
    _PYAUDIO_IMPORT_ERROR = _exc

from Chorus import ChorusProcessor, ChorusWindow
from Compressor import CompressorProcessor, CompressorWindow
from Delay import DelayProcessor, DelayWindow
from MasterLimiter import MasterLimiterProcessor
from themes import THEMES, get_theme
from Tremolo import TremoloProcessor, TremoloWindow
from wav_io import open_wav_read, open_wav_write

if _PYSIDE6_IMPORT_ERROR is None:
    from ui.project_dialogs import MissingAudioDialog
    from ui_widgets import (
        MAX_FADER_DB,
        MIN_FADER_DB,
        ChannelFileWell,
        ChannelMeter,
        FaderBadge,
        FaderWithScale,
        InsertSlotWidget,
        MeterScaleTicks,
        PanSlider,
        PeakReadout,
        TogglePadButton,
        TransportButton,
        WaveformTimeline,
        format_peak_db,
        format_timecode,
    )
else:
    MAX_FADER_DB = 6.0
    MIN_FADER_DB = -60.0

    def format_timecode(seconds):  # type: ignore[no-redef]
        sec = max(0, int(seconds))
        return f"{sec // 60:02d}:{sec % 60:02d}"

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.join(os.path.expanduser("~"), "Music", "Mini-DAW")
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
    except OSError:
        BASE_DIR = os.path.expanduser("~")
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def db_to_linear(db):
    """Convert a DAW fader value in dB to linear amplitude gain (-60 dB = -inf / silence)."""
    val = float(db)
    if val <= MIN_FADER_DB:
        return 0.0
    return 10.0 ** (val / 20.0)


def format_fader_db(db):
    """Format a fader dB value for display (e.g. '+3.0 dB', '0.0 dB', '-12.5 dB', '-∞ dB')."""
    val = float(db)
    if val <= MIN_FADER_DB:
        return "-∞ dB"
    if abs(val) < 0.05:
        return "0.0 dB"
    if val > 0.0:
        return f"+{val:.1f} dB"
    return f"{val:.1f} dB"


def format_audio_meta(sample_rate, bit_depth, channels, sample_format="pcm"):
    """Format WAV metadata concisely (e.g. '44.1 kHz · 16-bit · Stereo' or '48 kHz · 32f · Stereo')."""
    khz = sample_rate / 1000.0
    sr_txt = f"{int(khz)} kHz" if abs(khz - round(khz)) < 1e-3 else f"{khz:.1f} kHz"
    ch_txt = "Mono" if channels == 1 else ("Stereo" if channels == 2 else f"{channels}ch")
    depth_txt = f"{bit_depth}f" if sample_format == "float" else f"{bit_depth}-bit"
    return f"{sr_txt} · {depth_txt} · {ch_txt}"


def sanitize_filename_stem(raw_name):
    """Sanitize a user-entered filename stem (rejects paths, slashes, control chars, and reserved recovery prefixes)."""
    name = str(raw_name).strip()
    if not name or "/" in name or "\\" in name or os.sep in name:
        return ""
    if name.lower().endswith(".wav"):
        name = name[:-4].strip()
    cleaned = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    if cleaned in ("", ".", ".."):
        return ""
    if is_reserved_recovery_filename(f"{cleaned}.wav") or cleaned.startswith(RECOVERY_PREFIX):
        return ""
    return cleaned


def unique_recording_paths(base_dir, base_name, armed_indices):
    """Generate non-colliding WAV paths for all armed channels so earlier takes are never overwritten."""
    if is_reserved_recovery_filename(f"{base_name}_ch1.wav"):
        raise ValueError(
            f"Recording name '{base_name}' uses a reserved recovery filename prefix."
        )
    suffix = ""
    take = 1
    while True:
        candidates = []
        collision = False
        for idx in armed_indices:
            fname = f"{base_name}{suffix}_ch{idx + 1}.wav"
            if is_reserved_recovery_filename(fname):
                raise ValueError(
                    f"Recording filename '{fname}' uses a reserved recovery filename prefix."
                )
            fpath = os.path.join(base_dir, fname)
            if os.path.exists(fpath):
                collision = True
                break
            candidates.append((fname, fpath))
        if not collision:
            return candidates
        take += 1
        suffix = f"_{take}"


# Backward-compatible alias
sanitize_filename = sanitize_filename_stem

# Re-exported headless audio engine components (extracted to engine/)
from engine import (
    ChannelSnapshot,
    ChannelState,
    MixBufferPool,
    MixGainSmoother,
    OverdubMonitor,
    PrefetchChannelReaders,
    RECOVERY_ARCHIVE_DIR,
    RECOVERY_PREFIX,
    SUPPORTED_BUFFER_SIZES,
    StreamingWavReader,
    StreamingWavRecorder,
    TailTracker,
    _audible_tail_indices,
    _estimate_delay_tail_frames,
    _estimate_effect_tail_frames,
    build_channel_readers,
    close_channel_handles,
    compute_input_meters,
    decode_pcm_to_mono_float,
    default_recovered_save_path,
    extract_waveform_peaks,
    find_recoverable_recordings,
    is_input_overflow_error,
    is_reserved_recovery_filename,
    list_audio_devices,
    mix_stereo_chunk,
    open_channel_handles,
    open_input_stream,
    open_output_stream,
    open_overdub_output_stream,
    pack_recorded_mono,
    read_channel_chunks,
    recover_recording_to_path,
    render_offline_bounce,
    resample_linear,
)
from project import (
    EditCommand,
    PROJECT_EXTENSION,
    ProjectModel,
    TRACK_COLOR_PALETTE,
    UndoManager,
    apply_effect_params_dict,
    apply_project_to_engine,
    capture_project_from_engine,
    collect_all_audio,
    get_effect_params_dict,
    linear_to_db,
    load_project,
    save_project,
    write_autosave,
)


class _UiBridge(QObject):
    """Thread-safe queued Qt signal dispatcher replacing Tkinter's root.after(0, ...)."""

    invoke = Signal(object, tuple, dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active = True
        self.invoke.connect(self._execute, Qt.ConnectionType.QueuedConnection)

    def shutdown(self):
        self._active = False

    def post(self, fn, *args, **kwargs):
        if self._active:
            try:
                self.invoke.emit(fn, args, kwargs)
            except RuntimeError:
                self._active = False

    def _execute(self, fn, args, kwargs):
        if self._active:
            fn(*args, **kwargs)


class _FocusAwareLineEdit(QLineEdit):
    """QLineEdit that enables the app-level focus-release filter only while focused."""

    def __init__(self, parent=None, on_focus_change=None):
        super().__init__(parent)
        self._on_focus_change = on_focus_change

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self._on_focus_change is not None:
            self._on_focus_change(True)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self._on_focus_change is not None:
            self._on_focus_change(False)


class _ClickableHeaderLabel(QLabel):
    """Channel strip header label supporting double-click rename and right-click menu."""

    doubleClicked = Signal()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.doubleClicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _MainWindow(QMainWindow):
    """QMainWindow wrapper handling Spacebar transport shortcut, focus release, and clean shutdown."""

    def __init__(self, controller):
        super().__init__()
        self._controller = controller
        self._close_handled = False

    def keyPressEvent(self, event):
        if (
            event.key() == Qt.Key.Key_Space
            and not event.isAutoRepeat()
            and not self._controller.nameBox.hasFocus()
        ):
            self._controller._on_space_key()
            event.accept()
            return
        super().keyPressEvent(event)

    def eventFilter(self, watched, event):
        etype = event.type()
        name_box = getattr(self._controller, "nameBox", None)
        if name_box is not None and name_box.hasFocus():
            if etype == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
                # Prevent Transport -> Stop (Escape) menu shortcut from firing while typing in nameBox
                event.accept()
                return True
            if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                name_box.clearFocus()
                return True
            if etype == QEvent.Type.MouseButtonPress:
                # Check actual clicked widget (handles QWidgetWindow events & QLineEdit context menu)
                gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else None
                clicked = QApplication.widgetAt(gp) if gp is not None else None
                in_name_box = clicked is name_box or (
                    clicked is not None and name_box.isAncestorOf(clicked)
                )
                in_popup_menu = clicked is not None and bool(
                    clicked.windowFlags() & Qt.WindowType.Popup
                )
                if not in_name_box and not in_popup_menu:
                    name_box.clearFocus()
        return super().eventFilter(watched, event)

    def closeEvent(self, event):
        if not self._close_handled:
            if self._controller._begin_async_close_if_recording():
                event.ignore()
                return
            if not self._controller._confirm_unsaved_changes():
                event.ignore()
                return
            self._close_handled = True
            self._controller._shutdown_resources()
        super().closeEvent(event)


class Window:
    """4-Channel Audio Mixer PySide6 GUI & Multithreaded Audio Engine."""

    THEME = {
        "bg_root": "#1a2836",
        "bg_strip": "#263e54",
        "bg_master": "#22384c",
        "bg_header": "#1b2f40",
        "bg_well": "#14222f",
        "border": "#3f5f7d",
        "divider": "#38546e",
        "text_primary": "#f0f6fc",
        "text_muted": "#9cb8d1",
        "unity_gold": "#ffd166",
        "boost_coral": "#fc8181",
        "status_fg": "#7ef2b8",
    }

    TRACK_ACCENTS = ["#4da3ff", "#48d18a", "#f5c542", "#a375ff"]

    # (key, label, active_bg, led_color, inactive_bg, hover_bg, popup_cls)
    # Ordered top-to-bottom to match the DSP signal flow: Compressor -> Chorus -> Tremolo -> Delay
    EFFECT_SPECS = [
        ("compressor", "Compressor", "#9b2c2c", "#fc8181", "#38242c", "#4c303b", CompressorWindow),
        ("chorus", "Chorus", "#1c747d", "#6be0eb", "#1c3742", "#244957", ChorusWindow),
        ("tremolo", "Tremolo", "#246e4c", "#68d391", "#1e3736", "#274947", TremoloWindow),
        ("delay", "Delay", "#245994", "#63b3ed", "#20354a", "#2a4561", DelayWindow),
    ]

    def __init__(self, start_mainloop=True):
        if _PYSIDE6_IMPORT_ERROR is not None:
            raise ImportError(
                "PySide6 is required to launch the Mini-DAW GUI"
            ) from _PYSIDE6_IMPORT_ERROR
        self.buffer = 1024
        self._input_device_index = None
        self._output_device_index = None
        self.bitdepth = 16
        self.rec_bitdepth = 16
        self.rec_sample_format = "pcm"
        self.bounce_bitdepth = 16
        self.bounce_sample_format = "pcm"
        self.bounce_dither = True
        self.channels = 2
        self.rate = 44100

        # Ensure a QApplication exists (use Fusion style for fast, uniform dark controls on macOS)
        self._app = QApplication.instance()
        self._owns_app = False
        if self._app is None:
            self._app = QApplication(sys.argv)
            self._app.setStyle("Fusion")
            self._owns_app = True

        # Thread synchronization
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._active_thread = None
        self._transport_gen = 0
        self.playing = False
        self.paused = False
        self.recording = False
        self.bouncing = False
        self._closing = False
        self._awaiting_rec_shutdown = False
        self._shutdown_poll_timer = None
        self._shutdown_progress_dlg = None

        # Live post-fader VU RMS levels AND true sample peaks (4 channels + stereo master L/R)
        self._meter_lock = threading.Lock()
        self._channel_peaks = [0.0, 0.0, 0.0, 0.0]
        self._master_peaks = [0.0, 0.0]
        self._channel_true_peaks = [0.0, 0.0, 0.0, 0.0]
        self._master_true_peaks = [0.0, 0.0]

        # Master bus volume (linear gain, 1.0 = 0.0 dB unity) & optional safety limiter
        self._master_lock = threading.Lock()
        self._master_volume = 1.0
        self._master_limiter_enabled = False
        self._master_limiter = MasterLimiterProcessor()

        # Session playhead, scrubbing & live recording waveform state
        self._seek_lock = threading.Lock()
        self._session_duration_sec = 0.0
        self._playhead_sec = 0.0
        self._pending_seek_sec = None
        self._rec_wave_lock = threading.Lock()
        self._rec_wave_armed = []
        self._rec_wave_peaks = []
        self._rec_wave_stride = 1
        self._rec_wave_accum = 0.0
        self._rec_wave_count = 0
        self._rec_wave_elapsed = 0.0
        self._rec_wave_active = False

        # Blink timer tick counter for armed Rec buttons (~2 Hz flash at 60 FPS)
        self._blink_tick = 0

        # 4 independent channel states
        self.channel_states = [ChannelState(i + 1) for i in range(4)]

        # Project management & Undo/Redo history (v2.3)
        self._project_path = None
        self._project_name = "Untitled"
        self._project_tempo = 120.0
        self._last_ch_vol_db = [0.0, 0.0, 0.0, 0.0]
        self._last_ch_pan = [0.5, 0.5, 0.5, 0.5]
        self._last_master_vol_db = 0.0
        self._undo_action = None
        self._redo_action = None
        self._recent_menu = None
        self._ch_headers = []
        self._undo_stack = UndoManager(max_depth=200, on_change=self._sync_undo_and_title)

        # Open effect popup windows keyed by (channel_index_0_based, effect_name)
        self._effect_windows = {}

        # Load persisted UI theme ('studio' or 'classic') and audio settings
        self._settings = QSettings("Mini-DAW", "Mini-DAW")
        saved_buf = self._settings.value("audio/buffer_size", 1024)
        try:
            saved_buf_int = int(saved_buf)
        except (TypeError, ValueError):
            saved_buf_int = 1024
        self.buffer = saved_buf_int if saved_buf_int in SUPPORTED_BUFFER_SIZES else 1024
        self._output_device_name = str(self._settings.value("audio/output_device", "") or "")
        self._input_device_name = str(self._settings.value("audio/input_device", "") or "")
        self._name_filter_installed = False

        saved_theme = str(self._settings.value("ui/theme", "studio") or "studio")
        self._theme_key = saved_theme if saved_theme in THEMES else "studio"
        self.THEME = get_theme(self._theme_key)
        self._themed_headers = []
        self._themed_wells = []
        self._tips_box = None
        self._theme_actions = {}
        self._buffer_actions = {}

        # Build Qt6 main window
        self.root = _MainWindow(self)
        self.root.setWindowTitle("Mini-DAW")
        self.root.setMinimumSize(1080, 740)
        self.root.resize(1180, 820)
        self._apply_global_stylesheet()

        self._ui_bridge = _UiBridge(self.root)

        # Central layout with resizable vertical splitter (Arrange View / Mixer Console)
        central = QWidget(self.root)
        central.setObjectName("centralWidget")
        self.root.setCentralWidget(central)
        outer_layout = QVBoxLayout(central)
        outer_layout.setContentsMargins(12, 10, 12, 12)
        outer_layout.setSpacing(0)

        self.splitter = QSplitter(Qt.Orientation.Vertical, central)
        self.splitter.setHandleWidth(8)
        outer_layout.addWidget(self.splitter, 1)

        # Top: 4-Track Waveform Arrange View
        self._zoom_detail_gen = 0
        self.timeline = WaveformTimeline(self.splitter, on_seek=self.seek_to_seconds)
        self.timeline.fileDroppedOnChannel.connect(self.load_channel_file_path)
        self.timeline.detailRequested.connect(self._load_zoomed_waveforms_async)
        self.splitter.addWidget(self.timeline)

        # Native menu bar (built after timeline exists)
        self._build_menu_bar()

        # Bottom: Mixer Console Board (Ch 1-4 + Master Bus + Control & Export)
        mixer_board = QWidget(self.splitter)
        mixer_board.setObjectName("mixerBoard")
        self._mixer_layout = QHBoxLayout(mixer_board)
        self._mixer_layout.setContentsMargins(0, 4, 0, 0)
        self._mixer_layout.setSpacing(8)
        self.splitter.addWidget(mixer_board)

        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setSizes([230, 560])

        # Per-channel & master widget references
        self._ch_widgets = []
        self._channel_meters = []
        self._channel_peak_readouts = []
        self._rec_pad_modes = []
        self._master_meters = []
        self._master_peak_readout = None

        self._set_play_lit = lambda _lit: None
        self._set_pause_lit = lambda _lit: None
        self._set_rec_lit = lambda _lit: None
        self._set_rec_mode = lambda _mode: None

        self._build_channel_strips(mixer_board)
        self._build_master_bus_strip(mixer_board)
        self._build_master_panel(mixer_board)
        self.apply_theme(self._theme_key, persist=False)
        self._sync_undo_and_title()

        self._last_bounce_color = "#48d18a"

        # Periodic project autosave (every 60 s when dirty & idle)
        self._autosave_timer = QTimer(self.root)
        self._autosave_timer.setInterval(60000)
        self._autosave_timer.timeout.connect(self._on_autosave_tick)
        self._autosave_timer.start()

        # 30 FPS UI timer (33 ms) — smooth VU ballistics with minimal Python GIL overhead
        self._meter_timer = QTimer(self.root)
        self._meter_timer.setInterval(33)
        self._meter_timer.timeout.connect(self._poll_meters)
        self._meter_timer.start()

        if start_mainloop:
            self.root.show()
            QTimer.singleShot(350, self._check_pending_recoveries)
            if self._owns_app:
                self._app.exec()

    # ---------- Styling & Menu ----------

    def _apply_global_stylesheet(self):
        T = self.THEME
        card_r = int(T.get("card_radius", 6))
        hdr_r = max(1, card_r - 1)
        ctrl_r = int(T.get("ctrl_radius", 5))
        btn_r = int(T.get("btn_radius", 4))
        self.root.setStyleSheet(
            f"""
            QMainWindow, QWidget#centralWidget, QWidget#mixerBoard, QSplitter {{
                background-color: {T['bg_root']};
                color: {T['text_primary']};
                font-family: ".AppleSystemUIFont", "Helvetica Neue", Helvetica, Arial;
            }}
            QSplitter::handle {{
                background-color: transparent;
            }}
            QSplitter::handle:hover {{
                background-color: #2f4b66;
                border-radius: 3px;
            }}
            QFrame.channelStrip {{
                background-color: {T['bg_strip']};
                border: 1px solid {T['border']};
                border-radius: {card_r}px;
            }}
            QFrame.masterStrip {{
                background-color: {T['bg_master']};
                border: 1px solid {T.get('border_master', '#4f7496')};
                border-radius: {card_r}px;
            }}
            QFrame.stripHeader {{
                background-color: {T['bg_header']};
                border-bottom: 1px solid {T.get('border_header', '#2e4963')};
                border-top-left-radius: {hdr_r}px;
                border-top-right-radius: {hdr_r}px;
            }}
            QLabel.stripTitle {{
                background: transparent;
                color: {T['text_primary']};
                font-size: 12px;
                font-weight: 700;
                letter-spacing: 0.6px;
            }}
            QLabel.sectionLbl {{
                background: transparent;
                color: {T['text_muted']};
                font-size: 9px;
                font-weight: 700;
                letter-spacing: 0.7px;
            }}
            QFrame.hDivider {{
                background-color: {T['divider']};
                max-height: 1px;
                min-height: 1px;
                border: none;
            }}
            QLineEdit#nameBox {{
                background-color: {T['bg_well']};
                color: {T['text_primary']};
                border: 1px solid #45698a;
                border-radius: {ctrl_r}px;
                padding: 6px 8px;
                font-size: 12px;
            }}
            QLineEdit#nameBox:focus {{
                border-color: #63b3ed;
            }}
            QPushButton#exportBtn {{
                background-color: #3b7a47;
                color: #ffffff;
                border: 1px solid #529c60;
                border-radius: {ctrl_r}px;
                padding: 7px 10px;
                font-size: 12px;
                font-weight: 700;
            }}
            QPushButton#exportBtn:hover {{
                background-color: #4a9458;
            }}
            QPushButton#exportBtn:pressed {{
                background-color: #2d6037;
            }}
            QPushButton#unityBtn {{
                background-color: {T.get('unity_btn_bg', '#1c3144')};
                color: {T['unity_gold']};
                border: 1px solid {T['border']};
                border-radius: {btn_r}px;
                padding: 5px 8px;
                font-size: 10px;
                font-weight: 700;
            }}
            QPushButton#unityBtn:hover {{
                background-color: {T.get('unity_btn_hover', '#2a4763')};
            }}
            QProgressBar#bounceBar {{
                background-color: {T['bg_well']};
                border: 1px solid {T.get('border_subtle', '#38546e')};
                border-radius: {btn_r}px;
                max-height: 12px;
                min-height: 12px;
                text-align: center;
            }}
            QProgressBar#bounceBar::chunk {{
                background-color: #48d18a;
                border-radius: {max(1, btn_r - 1)}px;
            }}
            """
        )

    def apply_theme(self, theme_key, persist=True):
        """Switch live between 'studio' (Qt 6 dark studio) and 'classic' (v1.3 Tkinter-inspired)."""
        T = get_theme(theme_key)
        self._theme_key = T["key"]
        self.THEME = T
        self._apply_global_stylesheet()

        hdr_r = max(1, int(T.get("card_radius", 6)) - 1)
        hdr_bd = T.get("border_header", "#2e4963")
        for hdr_widget, obj_name, top_accent in self._themed_headers:
            hdr_widget.setStyleSheet(
                f"QFrame#{obj_name} {{ background-color: {T['bg_header']}; "
                f"border-top: 3px solid {top_accent}; "
                f"border-bottom: 1px solid {hdr_bd}; "
                f"border-top-left-radius: {hdr_r}px; border-top-right-radius: {hdr_r}px; }}"
            )
        for hdr_widget, ch_idx in self._ch_headers:
            accent_c = self.channel_states[ch_idx].get_color()
            hdr_widget.setStyleSheet(
                f"QFrame#chHeader {{ background-color: {T['bg_header']}; "
                f"border-top: 3px solid {accent_c}; "
                f"border-bottom: 1px solid {hdr_bd}; "
                f"border-top-left-radius: {hdr_r}px; border-top-right-radius: {hdr_r}px; }}"
            )

        ctrl_r = int(T.get("ctrl_radius", 5))
        well_bd = T.get("border_subtle", "#38546e")
        for well_widget, extra_css in self._themed_wells:
            well_widget.setStyleSheet(
                f"background-color: {T['bg_well']}; border: 1px solid {well_bd}; "
                f"border-radius: {ctrl_r}px; {extra_css}"
            )
        if self._tips_box is not None:
            card_r = int(T.get("card_radius", 6))
            self._tips_box.setStyleSheet(
                f"background-color: {T['bg_header']}; border: 1px solid {well_bd}; "
                f"border-radius: {card_r}px;"
            )

        if hasattr(self, "timeline"):
            self.timeline.set_theme(T)
        for m in self._channel_meters:
            m.set_theme(T)
        for p in self._channel_peak_readouts:
            p.set_theme(T)
        for m in self._master_meters:
            m.set_theme(T)
        if self._master_peak_readout is not None:
            self._master_peak_readout.set_theme(T)
        if hasattr(self, "master_vol_badge"):
            self.master_vol_badge.set_theme(T)
        if hasattr(self, "_master_fader_widget"):
            self._master_fader_widget.set_theme(T)

        for cw in self._ch_widgets:
            cw["file_well"].set_theme(T)
            cw["pan_slider"].set_theme(T)
            if "fader_with_scale" in cw:
                cw["fader_with_scale"].set_theme(T)
            if "vol_badge" in cw:
                cw["vol_badge"].set_theme(T)

        for btn_attr in ("stop_button", "play_button", "pause_button", "rec_button"):
            btn = getattr(self, btn_attr, None)
            if btn is not None:
                btn.set_theme(T)

        if hasattr(self, "_refresh_export_fmt_cb"):
            self._refresh_export_fmt_cb()
        if hasattr(self, "_refresh_rec_fmt_cb"):
            self._refresh_rec_fmt_cb()

        for key, act in self._theme_actions.items():
            act.setChecked(key == self._theme_key)

        if persist and hasattr(self, "_settings"):
            self._settings.setValue("ui/theme", self._theme_key)

    def _build_menu_bar(self):
        menubar = self.root.menuBar()

        file_menu = menubar.addMenu("&File")
        new_act = QAction("New Project", self.root)
        new_act.setShortcut(QKeySequence.StandardKey.New)
        new_act.triggered.connect(self.new_project)
        file_menu.addAction(new_act)

        open_proj_act = QAction("Open Project...", self.root)
        open_proj_act.setShortcut(QKeySequence.StandardKey.Open)
        open_proj_act.triggered.connect(self.open_project)
        file_menu.addAction(open_proj_act)

        self._recent_menu = file_menu.addMenu("Open Recent")
        self._recent_menu.aboutToShow.connect(self._populate_recent_projects_menu)

        file_menu.addSeparator()
        save_act = QAction("Save Project", self.root)
        save_act.setShortcut(QKeySequence.StandardKey.Save)
        save_act.triggered.connect(self.save_project_current)
        file_menu.addAction(save_act)

        save_as_act = QAction("Save Project As...", self.root)
        save_as_act.setShortcuts([QKeySequence.StandardKey.SaveAs, QKeySequence("Ctrl+Shift+S")])
        save_as_act.triggered.connect(self.save_project_as)
        file_menu.addAction(save_as_act)

        collect_act = QAction("Collect All Audio into Project...", self.root)
        collect_act.triggered.connect(self.collect_project_audio)
        file_menu.addAction(collect_act)

        file_menu.addSeparator()
        for idx in range(4):
            act = QAction(f"Load WAV on Channel {idx + 1}...", self.root)
            act.setShortcut(QKeySequence(f"Ctrl+{idx + 1}"))
            act.triggered.connect(lambda _checked=False, c=idx: self.open_channel_file(c))
            file_menu.addAction(act)

        file_menu.addSeparator()
        bounce_act = QAction("Bounce Mix (.wav)...", self.root)
        bounce_act.setShortcut(QKeySequence("Ctrl+E"))
        bounce_act.triggered.connect(self.bounce)
        file_menu.addAction(bounce_act)

        file_menu.addSeparator()
        exit_act = QAction("Exit", self.root)
        exit_act.setShortcut(QKeySequence.StandardKey.Quit)
        exit_act.triggered.connect(self.on_close)
        file_menu.addAction(exit_act)

        edit_menu = menubar.addMenu("&Edit")
        self._undo_action = QAction("Undo", self.root)
        self._undo_action.setShortcut(QKeySequence.StandardKey.Undo)
        self._undo_action.setEnabled(False)
        self._undo_action.triggered.connect(self.undo)
        edit_menu.addAction(self._undo_action)

        self._redo_action = QAction("Redo", self.root)
        self._redo_action.setShortcuts(
            [QKeySequence.StandardKey.Redo, QKeySequence("Ctrl+Shift+Z"), QKeySequence("Ctrl+Y")]
        )
        self._redo_action.setEnabled(False)
        self._redo_action.triggered.connect(self.redo)
        edit_menu.addAction(self._redo_action)

        edit_menu.addSeparator()
        tracks_menu = edit_menu.addMenu("Tracks")
        for idx in range(4):
            ch_sub = tracks_menu.addMenu(f"Channel {idx + 1}")
            ren_act = QAction("Rename Track...", ch_sub)
            ren_act.triggered.connect(lambda _c=False, c=idx: self._prompt_rename_track(c))
            ch_sub.addAction(ren_act)
            col_sub = ch_sub.addMenu("Track Color")
            col_sub.aboutToShow.connect(
                lambda m=col_sub, c=idx: (m.clear(), self._populate_track_color_submenu(m, c))
            )
            ch_sub.addSeparator()
            rst_act = QAction("Reset Name & Color", ch_sub)
            rst_act.triggered.connect(lambda _c=False, c=idx: self._reset_track_appearance(c))
            ch_sub.addAction(rst_act)

        transport_menu = menubar.addMenu("&Transport")
        play_act = QAction("Play / Pause", self.root)
        play_act.triggered.connect(lambda: self._on_space_key(ignore_focus=True))
        transport_menu.addAction(play_act)

        stop_act = QAction("Stop", self.root)
        stop_act.setShortcut(QKeySequence(Qt.Key.Key_Escape))
        stop_act.triggered.connect(self.stop)
        transport_menu.addAction(stop_act)

        rec_act = QAction("Record / Stop Recording", self.root)
        rec_act.setShortcut(QKeySequence("Ctrl+R"))
        rec_act.triggered.connect(self.press_rec)
        transport_menu.addAction(rec_act)

        audio_menu = menubar.addMenu("&Audio")
        buf_menu = audio_menu.addMenu("Buffer Size")
        buf_group = QActionGroup(self.root)
        buf_group.setExclusive(True)
        buf_hints = {
            128: "128 frames (~2.7 ms @ 48 kHz · Low Latency)",
            256: "256 frames (~5.3 ms @ 48 kHz)",
            512: "512 frames (~10.7 ms @ 48 kHz)",
            1024: "1024 frames (~21.3 ms @ 48 kHz · Default)",
        }
        for bsize in SUPPORTED_BUFFER_SIZES:
            b_act = QAction(buf_hints.get(bsize, f"{bsize} frames"), self.root)
            b_act.setCheckable(True)
            b_act.setChecked(bsize == self.buffer)
            b_act.triggered.connect(lambda _checked=False, b=bsize: self._select_buffer_size(b))
            buf_group.addAction(b_act)
            buf_menu.addAction(b_act)
            self._buffer_actions[bsize] = b_act

        audio_menu.addSeparator()
        self._output_device_menu = audio_menu.addMenu("Output Device")
        self._output_device_menu.aboutToShow.connect(
            lambda: self._populate_device_menu(self._output_device_menu, "output")
        )
        self._input_device_menu = audio_menu.addMenu("Input Device")
        self._input_device_menu.aboutToShow.connect(
            lambda: self._populate_device_menu(self._input_device_menu, "input")
        )

        view_menu = menubar.addMenu("&View")
        zoom_in_act = QAction("Zoom In Timeline", self.root)
        zoom_in_act.setShortcuts([QKeySequence.StandardKey.ZoomIn, QKeySequence("Ctrl+=")])
        zoom_in_act.triggered.connect(lambda: self.timeline.canvas.set_zoom(self.timeline.canvas.zoom() * 1.4))
        view_menu.addAction(zoom_in_act)

        zoom_out_act = QAction("Zoom Out Timeline", self.root)
        zoom_out_act.setShortcuts([QKeySequence.StandardKey.ZoomOut, QKeySequence("Ctrl+-")])
        zoom_out_act.triggered.connect(lambda: self.timeline.canvas.set_zoom(self.timeline.canvas.zoom() / 1.4))
        view_menu.addAction(zoom_out_act)

        zoom_reset_act = QAction("Reset Timeline Zoom", self.root)
        zoom_reset_act.setShortcut(QKeySequence("Ctrl+0"))
        zoom_reset_act.triggered.connect(self.timeline.reset_zoom)
        view_menu.addAction(zoom_reset_act)

        view_menu.addSeparator()
        vfit_act = QAction("Fit Waveform Height", self.root)
        vfit_act.triggered.connect(self.timeline.fit_vertical_zoom)
        view_menu.addAction(vfit_act)

        vreset_act = QAction("Restore Waveform Height (1.0×)", self.root)
        vreset_act.triggered.connect(self.timeline.reset_vertical_zoom)
        view_menu.addAction(vreset_act)

        view_menu.addSeparator()
        theme_menu = view_menu.addMenu("Theme")
        theme_group = QActionGroup(self.root)
        theme_group.setExclusive(True)
        for key in ("studio", "classic"):
            t_cfg = THEMES[key]
            act = QAction(t_cfg["name"], self.root)
            act.setCheckable(True)
            act.setChecked(key == self._theme_key)
            act.triggered.connect(lambda _checked=False, k=key: self.apply_theme(k, persist=True))
            theme_group.addAction(act)
            theme_menu.addAction(act)
            self._theme_actions[key] = act

    # ---------- Console Construction ----------

    def _build_channel_strips(self, parent):
        T = self.THEME
        ch_ticks = (
            (6.0, "+6"),
            (0.0, "0"),
            (-6.0, "-6"),
            (-12.0, "-12"),
            (-18.0, "-18"),
            (-24.0, "-24"),
            (-30.0, "-30"),
            (-36.0, "-36"),
            (-42.0, "-42"),
            (-48.0, "-48"),
            (-54.0, "-54"),
            (MIN_FADER_DB, "-∞"),
        )

        for idx in range(4):
            ch_num = idx + 1
            accent = self.TRACK_ACCENTS[idx]

            strip = QFrame(parent)
            strip.setProperty("class", "channelStrip")
            strip.setMinimumWidth(164)
            strip.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            strip_layout = QVBoxLayout(strip)
            strip_layout.setContentsMargins(0, 0, 0, 8)
            strip_layout.setSpacing(0)

            # Header bar with subtle track-color top accent (double-click to rename, right-click for color/menu)
            header = QFrame(strip)
            header.setObjectName("chHeader")
            header.setFixedHeight(32)
            header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            header.customContextMenuRequested.connect(
                lambda pos, c=idx, hdr=header: self._open_track_header_menu(c, hdr.mapToGlobal(pos))
            )
            self._ch_headers.append((header, idx))
            header.setStyleSheet(
                f"QFrame#chHeader {{ background-color: {T['bg_header']}; border-top: 3px solid {accent}; "
                "border-bottom: 1px solid #2e4963; border-top-left-radius: 5px; border-top-right-radius: 5px; }"
            )
            hdr_layout = QHBoxLayout(header)
            hdr_layout.setContentsMargins(8, 0, 8, 0)
            hdr_lbl = _ClickableHeaderLabel(f"CHANNEL {ch_num}", header)
            hdr_lbl.setProperty("class", "stripTitle")
            hdr_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hdr_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
            hdr_lbl.setToolTip("Double-click to rename · Right-click for track color")
            hdr_lbl.doubleClicked.connect(lambda c=idx: self._prompt_rename_track(c))
            hdr_layout.addWidget(hdr_lbl)
            strip_layout.addWidget(header)

            body = QWidget(strip)
            body.setStyleSheet("background: transparent;")
            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(8, 7, 8, 0)
            body_layout.setSpacing(6)
            strip_layout.addWidget(body, 1)

            # File well (click or drag & drop WAV)
            file_well = ChannelFileWell(body)
            file_well.loadClicked.connect(lambda c=idx: self.open_channel_file(c))
            file_well.clearClicked.connect(lambda c=idx: self.clear_channel_file(c))
            file_well.fileDropped.connect(lambda path, c=idx: self.load_channel_file_path(c, path))
            body_layout.addWidget(file_well)

            # Inserts section
            ins_lbl = QLabel("INSERTS", body)
            ins_lbl.setProperty("class", "sectionLbl")
            body_layout.addWidget(ins_lbl)

            fx_slots = {}
            ins_box = QVBoxLayout()
            ins_box.setSpacing(4)
            for fx_key, fx_label, active_bg, led_color, inactive_bg, hover_bg, _ in self.EFFECT_SPECS:
                slot = InsertSlotWidget(
                    fx_label=fx_label,
                    active_bg=active_bg,
                    led_color=led_color,
                    inactive_bg=inactive_bg,
                    hover_bg=hover_bg,
                    parent=body,
                )
                slot.toggled.connect(lambda en, c=idx, k=fx_key: self._on_effect_toggle(c, k, en))
                slot.editClicked.connect(lambda c=idx, k=fx_key: self.open_effect_window(c, k))
                ins_box.addWidget(slot)
                fx_slots[fx_key] = slot
            body_layout.addLayout(ins_box)

            # Divider
            div = QFrame(body)
            div.setProperty("class", "hDivider")
            body_layout.addWidget(div)

            # Pan control
            pan_lbl = QLabel("Pan: C", body)
            pan_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pan_lbl.setStyleSheet("background: transparent; color: #f0f6fc; font-size: 11px;")
            body_layout.addWidget(pan_lbl)

            pan_row = QHBoxLayout()
            pan_row.setContentsMargins(0, 0, 0, 0)
            pan_row.setSpacing(4)
            l_lbl = QLabel("L", body)
            l_lbl.setProperty("class", "sectionLbl")
            r_lbl = QLabel("R", body)
            r_lbl.setProperty("class", "sectionLbl")
            pan_slider = PanSlider(body)
            pan_slider.panChanged.connect(lambda val, c=idx, lbl=pan_lbl: self._on_pan_change(c, val, lbl))
            pan_row.addWidget(l_lbl)
            pan_row.addWidget(pan_slider, 1)
            pan_row.addWidget(r_lbl)
            body_layout.addLayout(pan_row)

            # Dual readouts: [Peak dBFS] [Fader dB]
            readout_row = QHBoxLayout()
            readout_row.setContentsMargins(0, 0, 0, 0)
            readout_row.setSpacing(4)
            peak_readout = PeakReadout(body)
            self._channel_peak_readouts.append(peak_readout)

            vol_badge = FaderBadge("0.0 dB", body)

            readout_row.addWidget(peak_readout, 1)
            readout_row.addWidget(vol_badge, 1)
            body_layout.addLayout(readout_row)

            # Independent dBFS Meter Scale + Meter + Custom DAW Fader + Painted dB Scale
            fader_row = QHBoxLayout()
            fader_row.setContentsMargins(0, 2, 0, 2)
            fader_row.setSpacing(4)
            fader_row.addStretch(1)

            meter_ticks = MeterScaleTicks(MeterScaleTicks.CHANNEL_TICKS, minor_step_db=3.0, parent=body)
            meter = ChannelMeter(body, width=16, height=150, segments=22)
            self._channel_meters.append(meter)
            fader_with_scale = FaderWithScale(ch_ticks, accent_color=accent, parent=body)
            fader_with_scale.fader.dbChanged.connect(
                lambda db, c=idx, bdg=vol_badge: self._on_vol_change(c, db, bdg)
            )

            fader_row.addWidget(meter_ticks)
            fader_row.addWidget(meter)
            fader_row.addSpacing(4)
            fader_row.addWidget(fader_with_scale)
            fader_row.addStretch(1)
            body_layout.addLayout(fader_row, 1)

            # Channel toggle pads: Solo / Mute / Phase / Rec
            ctrl_grid = QGridLayout()
            ctrl_grid.setContentsMargins(0, 2, 0, 0)
            ctrl_grid.setHorizontalSpacing(4)
            ctrl_grid.setVerticalSpacing(4)
            ctrl_grid.setColumnStretch(0, 1)
            ctrl_grid.setColumnStretch(1, 1)

            solo_pad = TogglePadButton(
                "S  Solo", "#f5c542", "#332c19", "#473d22", "#fae08c", "#7a662b",
                "#dba316", "#1c1400", "#fff1ad", parent=body,
            )
            solo_pad.toggled.connect(lambda en, c=idx: self._on_solo_toggle(c, en))

            mute_pad = TogglePadButton(
                "M  Mute", "#f27a30", "#382319", "#4d2f21", "#ffa873", "#804a2c",
                "#d95516", "#ffffff", "#ffc6a3", parent=body,
            )
            mute_pad.toggled.connect(lambda en, c=idx: self._on_mute_toggle(c, en))

            pol_pad = TogglePadButton(
                "Ø  Phase", "#a375ff", "#2b2142", "#3b2d5c", "#d1b3ff", "#614994",
                "#7242d6", "#ffffff", "#dec9ff", parent=body,
            )
            pol_pad.toggled.connect(lambda en, c=idx: self._on_polarity_toggle(c, en))

            rec_pad = TogglePadButton(
                "●  Rec", "#f24957", "#3a1c22", "#52252e", "#ff8c96", "#853743",
                "#cc2431", "#ffffff", "#ffb8bf", parent=body,
            )
            def _on_rec_pad_toggle(en, c=idx, pad=rec_pad):
                with self._state_lock:
                    rec_active = self.recording
                if rec_active:
                    pad.blockSignals(True)
                    pad.setChecked(self.channel_states[c].snapshot().rec_armed)
                    pad.blockSignals(False)
                    return
                self.channel_states[c].set_rec_armed(en)

            rec_pad.toggled.connect(_on_rec_pad_toggle)

            ctrl_grid.addWidget(solo_pad, 0, 0)
            ctrl_grid.addWidget(mute_pad, 0, 1)
            ctrl_grid.addWidget(pol_pad, 1, 0)
            ctrl_grid.addWidget(rec_pad, 1, 1)
            body_layout.addLayout(ctrl_grid)

            self._rec_pad_modes.append(rec_pad.set_flash_mode)
            self._ch_widgets.append(
                {
                    "header": header,
                    "hdr_lbl": hdr_lbl,
                    "file_well": file_well,
                    "fx_slots": fx_slots,
                    "pan_lbl": pan_lbl,
                    "pan_slider": pan_slider,
                    "vol_fader": fader_with_scale.fader,
                    "fader_with_scale": fader_with_scale,
                    "vol_badge": vol_badge,
                    "solo_pad": solo_pad,
                    "mute_pad": mute_pad,
                    "pol_pad": pol_pad,
                    "rec_pad": rec_pad,
                }
            )
            self._mixer_layout.addWidget(strip, 1)

    def _build_master_bus_strip(self, parent):
        T = self.THEME
        master_ticks = (
            (6.0, "+6"),
            (3.0, "+3"),
            (0.0, "0"),
            (-3.0, "-3"),
            (-6.0, "-6"),
            (-9.0, "-9"),
            (-12.0, "-12"),
            (-15.0, "-15"),
            (-18.0, "-18"),
            (-24.0, "-24"),
            (-30.0, "-30"),
            (-36.0, "-36"),
            (-42.0, "-42"),
            (-48.0, "-48"),
            (-54.0, "-54"),
            (MIN_FADER_DB, "-∞"),
        )

        strip = QFrame(parent)
        strip.setProperty("class", "masterStrip")
        strip.setMinimumWidth(168)
        strip.setMaximumWidth(200)
        strip_layout = QVBoxLayout(strip)
        strip_layout.setContentsMargins(0, 0, 0, 8)
        strip_layout.setSpacing(0)

        header = QFrame(strip)
        header.setObjectName("masterHeader")
        header.setFixedHeight(32)
        self._themed_headers.append((header, "masterHeader", T["unity_gold"]))
        header.setStyleSheet(
            f"QFrame#masterHeader {{ background-color: {T['bg_header']}; border-top: 3px solid {T['unity_gold']}; "
            "border-bottom: 1px solid #2e4963; border-top-left-radius: 5px; border-top-right-radius: 5px; }"
        )
        hdr_layout = QHBoxLayout(header)
        hdr_layout.setContentsMargins(8, 0, 8, 0)
        hdr_lbl = QLabel("MASTER BUS", header)
        hdr_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hdr_lbl.setStyleSheet(
            f"background: transparent; border: none; color: {T['unity_gold']}; "
            "font-size: 12px; font-weight: 700; letter-spacing: 0.6px;"
        )
        hdr_layout.addWidget(hdr_lbl)
        strip_layout.addWidget(header)

        body = QWidget(strip)
        body.setStyleSheet("background: transparent;")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(8, 8, 8, 0)
        body_layout.setSpacing(7)
        strip_layout.addWidget(body, 1)

        bus_badge = QLabel("SUM · CH 1–4", body)
        bus_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._themed_wells.append(
            (bus_badge, "color: #8fc5f5; padding: 5px; font-size: 10px; font-weight: 700;")
        )
        bus_badge.setStyleSheet(
            f"background-color: {T['bg_well']}; color: #8fc5f5; border: 1px solid #38546e; "
            "border-radius: 4px; padding: 5px; font-size: 10px; font-weight: 700;"
        )
        body_layout.addWidget(bus_badge)

        pf_lbl = QLabel("PEAK  /  FADER", body)
        pf_lbl.setProperty("class", "sectionLbl")
        pf_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body_layout.addWidget(pf_lbl)

        readout_row = QHBoxLayout()
        readout_row.setSpacing(4)
        self._master_peak_readout = PeakReadout(body)
        self.master_vol_badge = FaderBadge("0.0 dB", body)
        readout_row.addWidget(self._master_peak_readout, 1)
        readout_row.addWidget(self.master_vol_badge, 1)
        body_layout.addLayout(readout_row)

        # Independent dBFS Meter Scale + Stereo L/R VU meters + Master Fader + dB ticks
        bus_row = QHBoxLayout()
        bus_row.setContentsMargins(0, 4, 0, 4)
        bus_row.setSpacing(6)
        bus_row.addStretch(1)

        meters_col = QVBoxLayout()
        meters_col.setSpacing(3)
        lr_pair = QHBoxLayout()
        lr_pair.setSpacing(3)
        master_meter_ticks = MeterScaleTicks(MeterScaleTicks.MASTER_TICKS, minor_step_db=3.0, parent=body)
        meter_l = ChannelMeter(body, width=16, height=230, segments=36)
        meter_r = ChannelMeter(body, width=16, height=230, segments=36)
        lr_pair.addWidget(master_meter_ticks)
        lr_pair.addWidget(meter_l)
        lr_pair.addWidget(meter_r)
        self._master_meters = [meter_l, meter_r]
        meters_col.addLayout(lr_pair, 1)

        lr_labels = QHBoxLayout()
        lr_labels.setSpacing(3)
        lr_pad = QWidget(body)
        lr_pad.setFixedWidth(25)
        lr_pad.setStyleSheet("background: transparent;")
        lbl_l = QLabel("L", body)
        lbl_l.setProperty("class", "sectionLbl")
        lbl_l.setFixedWidth(16)
        lbl_l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_r = QLabel("R", body)
        lbl_r.setProperty("class", "sectionLbl")
        lbl_r.setFixedWidth(16)
        lbl_r.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lr_labels.addWidget(lr_pad)
        lr_labels.addWidget(lbl_l)
        lr_labels.addWidget(lbl_r)
        meters_col.addLayout(lr_labels)

        self._master_fader_widget = FaderWithScale(
            master_ticks, accent_color=T["unity_gold"], is_master=True, parent=body
        )
        self.master_scale = self._master_fader_widget.fader
        self.master_scale.dbChanged.connect(self._on_master_vol_change)

        fader_col = QVBoxLayout()
        fader_col.setSpacing(3)
        fader_col.addWidget(self._master_fader_widget, 1)
        spacer_lbl = QLabel(" ", body)
        spacer_lbl.setProperty("class", "sectionLbl")
        fader_col.addWidget(spacer_lbl)

        bus_row.addLayout(meters_col)
        bus_row.addLayout(fader_col)
        bus_row.addStretch(1)
        body_layout.addLayout(bus_row, 1)

        self._master_lim_btn = TogglePadButton(
            text="LIM -0.3 dB",
            accent_color="#48d18a",
            off_bg="#1a2e3e",
            off_hover_bg="#243f54",
            off_fg="#9cb8d1",
            off_border="#35526d",
            on_bg="#1f5c43",
            on_fg="#ffffff",
            on_border="#68d391",
            parent=body,
        )
        self._master_lim_btn.setToolTip(
            "Stereo-linked Master Safety Limiter (-0.3 dBFS brickwall ceiling)"
        )
        self._master_lim_btn.toggled.connect(self._on_master_limiter_toggle)
        body_layout.addWidget(self._master_lim_btn)

        unity_btn = QPushButton("0.0 dB Unity", body)
        unity_btn.setObjectName("unityBtn")
        unity_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        unity_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        unity_btn.clicked.connect(lambda: self.master_scale.set_db(0.0))
        body_layout.addWidget(unity_btn)

        self._mixer_layout.addWidget(strip)

    def _build_master_panel(self, parent):
        T = self.THEME

        panel = QFrame(parent)
        panel.setProperty("class", "channelStrip")
        panel.setMinimumWidth(248)
        panel.setMaximumWidth(285)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 0, 10)
        panel_layout.setSpacing(0)

        header = QFrame(panel)
        header.setObjectName("ctrlHeader")
        header.setFixedHeight(32)
        self._themed_headers.append((header, "ctrlHeader", "#5aa9f5"))
        header.setStyleSheet(
            f"QFrame#ctrlHeader {{ background-color: {T['bg_header']}; border-top: 3px solid #5aa9f5; "
            "border-bottom: 1px solid #2e4963; border-top-left-radius: 5px; border-top-right-radius: 5px; }"
        )
        hdr_layout = QHBoxLayout(header)
        hdr_layout.setContentsMargins(8, 0, 8, 0)
        hdr_lbl = QLabel("CONTROL & EXPORT", header)
        hdr_lbl.setProperty("class", "stripTitle")
        hdr_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hdr_layout.addWidget(hdr_lbl)
        panel_layout.addWidget(header)

        body = QWidget(panel)
        body.setStyleSheet("background: transparent;")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(10, 7, 10, 0)
        body_layout.setSpacing(5)
        panel_layout.addWidget(body, 1)

        # Transport bay
        t_lbl = QLabel("TRANSPORT", body)
        t_lbl.setProperty("class", "sectionLbl")
        body_layout.addWidget(t_lbl)

        transport_bay = QFrame(body)
        self._themed_wells.append((transport_bay, ""))
        transport_bay.setStyleSheet(
            f"background-color: {T['bg_well']}; border: 1px solid #38546e; border-radius: 6px;"
        )
        tb_layout = QHBoxLayout(transport_bay)
        tb_layout.setContentsMargins(6, 7, 6, 7)
        tb_layout.setSpacing(6)

        self.stop_button = TransportButton(
            kind="stop", caption="STOP", icon_color="#d5e4f2", hover_icon_color="#ffffff", parent=transport_bay
        )
        self.stop_button.clicked.connect(self.stop)

        self.play_button = TransportButton(
            kind="play",
            caption="PLAY",
            icon_color="#48d18a",
            hover_icon_color="#7ef2b8",
            lit_bg="#246e4c",
            lit_border="#68d391",
            parent=transport_bay,
        )
        self.play_button.clicked.connect(self.press_play)
        self._set_play_lit = self.play_button.set_lit

        self.pause_button = TransportButton(
            kind="pause",
            caption="PAUSE",
            icon_color="#f5c542",
            hover_icon_color="#ffe28a",
            lit_bg="#b88414",
            lit_border="#ffe28a",
            parent=transport_bay,
        )
        self.pause_button.clicked.connect(self.press_pause)
        self._set_pause_lit = self.pause_button.set_lit

        self.rec_button = TransportButton(
            kind="rec",
            caption="REC",
            icon_color="#f24957",
            hover_icon_color="#ff7a85",
            lit_bg="#b82530",
            lit_border="#ff858f",
            parent=transport_bay,
        )
        self.rec_button.clicked.connect(self.press_rec)
        self._set_rec_lit = self.rec_button.set_lit
        self._set_rec_mode = self.rec_button.set_mode

        tb_layout.addStretch(1)
        tb_layout.addWidget(self.stop_button)
        tb_layout.addWidget(self.play_button)
        tb_layout.addWidget(self.pause_button)
        tb_layout.addWidget(self.rec_button)
        tb_layout.addStretch(1)
        body_layout.addWidget(transport_bay)

        # Status screen + DSP backend indicator
        status_hdr_row = QHBoxLayout()
        status_hdr_row.setContentsMargins(0, 0, 0, 0)
        status_hdr_row.setSpacing(6)
        s_lbl = QLabel("STATUS", body)
        s_lbl.setProperty("class", "sectionLbl")
        status_hdr_row.addWidget(s_lbl)
        status_hdr_row.addStretch(1)

        dsp_backend = getattr(_dsp, "BACKEND", "Python") if _dsp is not None else "Python"
        dsp_detail = (
            getattr(_dsp, "BACKEND_DETAIL", "Pure-Python DSP fallback")
            if _dsp is not None
            else "Pure-Python DSP fallback"
        )
        dsp_fg = (
            "#48d18a" if dsp_backend == "C" else ("#63b3ed" if dsp_backend == "NumPy" else "#f6ad55")
        )
        dsp_border = (
            "#2d6b4c" if dsp_backend == "C" else ("#2c5b82" if dsp_backend == "NumPy" else "#7a5429")
        )
        self.dsp_badge_label = QLabel(f"DSP: {dsp_backend}", body)
        self.dsp_badge_label.setToolTip(dsp_detail)
        self.dsp_badge_label.setStyleSheet(
            f"background-color: {T['bg_well']}; color: {dsp_fg}; "
            f"border: 1px solid {dsp_border}; border-radius: 3px; "
            "padding: 1px 5px; font-size: 9px; font-weight: 700;"
        )
        self._themed_wells.append(
            (
                self.dsp_badge_label,
                f"color: {dsp_fg}; border: 1px solid {dsp_border}; border-radius: 3px; "
                "padding: 1px 5px; font-size: 9px; font-weight: 700;",
            )
        )
        status_hdr_row.addWidget(self.dsp_badge_label)
        body_layout.addLayout(status_hdr_row)

        self.status_label = QLabel("Ready", body)
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumHeight(32)
        self._themed_wells.append(
            (self.status_label, f"color: {T['status_fg']}; padding: 5px; font-size: 11px; font-weight: 700;")
        )
        self.status_label.setStyleSheet(
            f"background-color: {T['bg_well']}; color: {T['status_fg']}; "
            "border: 1px solid #38546e; border-radius: 5px; padding: 5px; "
            "font-size: 11px; font-weight: 700;"
        )
        body_layout.addWidget(self.status_label)

        div = QFrame(body)
        div.setProperty("class", "hDivider")
        body_layout.addWidget(div)

        # Mix / Recording Name & Export
        n_lbl = QLabel("MIX / RECORDING NAME", body)
        n_lbl.setProperty("class", "sectionLbl")
        body_layout.addWidget(n_lbl)

        self.nameBox = _FocusAwareLineEdit(body, on_focus_change=self._set_name_focus_filter)
        self.nameBox.setObjectName("nameBox")
        self.nameBox.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.nameBox.setPlaceholderText("Optional filename (e.g. final_mix)")
        self.nameBox.returnPressed.connect(self.nameBox.clearFocus)
        body_layout.addWidget(self.nameBox)

        # Recording & Export bit depth + TPDF dither selector
        fmt_lbl = QLabel("REC / BOUNCE FORMAT", body)
        fmt_lbl.setProperty("class", "sectionLbl")
        body_layout.addWidget(fmt_lbl)

        fmt_box = QFrame(body)
        self._themed_wells.append((fmt_box, ""))
        fmt_box.setStyleSheet(
            f"background-color: {T['bg_well']}; border: 1px solid #38546e; border-radius: 5px;"
        )
        fmt_layout = QVBoxLayout(fmt_box)
        fmt_layout.setContentsMargins(6, 6, 6, 6)
        fmt_layout.setSpacing(5)

        rec_row = QHBoxLayout()
        rec_row.setContentsMargins(0, 0, 0, 0)
        rec_row.setSpacing(4)
        rec_tag_lbl = QLabel("REC", fmt_box)
        rec_tag_lbl.setFixedWidth(28)
        rec_tag_lbl.setStyleSheet(
            "background: transparent; border: none; color: #f27a85; font-size: 9px; font-weight: 700;"
        )
        rec_row.addWidget(rec_tag_lbl)
        self._rec_depth_btns = {}

        def _refresh_rec_fmt():
            btn_r = int(self.THEME.get("btn_radius", 4))
            cur_rec = (self.rec_bitdepth, self.rec_sample_format)
            for key, btn in self._rec_depth_btns.items():
                if key == cur_rec:
                    btn.setStyleSheet(
                        f"background-color: #8f242f; color: #ffffff; border: 1px solid #ff7a85; "
                        f"border-radius: {btn_r}px; padding: 2px; font-size: 10px; font-weight: 700;"
                    )
                else:
                    btn.setStyleSheet(
                        f"background-color: #1d3042; color: #9cb8d1; border: 1px solid #33506b; "
                        f"border-radius: {btn_r}px; padding: 2px; font-size: 10px; font-weight: 700;"
                    )

        def _select_rec_fmt(depth, sfmt):
            self.rec_bitdepth = depth
            self.rec_sample_format = sfmt
            _refresh_rec_fmt()

        for depth, sfmt, text_lbl, tip in (
            (16, "pcm", "16-bit", "Record mono tracks at 16-bit integer PCM WAV"),
            (24, "pcm", "24-bit", "Record mono tracks at 24-bit integer PCM WAV (studio headroom)"),
            (32, "float", "32f", "Record mono tracks at 32-bit IEEE Float WAV"),
        ):
            rbtn = QPushButton(text_lbl, fmt_box)
            rbtn.setFixedHeight(22)
            rbtn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            rbtn.setCursor(Qt.CursorShape.PointingHandCursor)
            rbtn.setToolTip(tip)
            rbtn.clicked.connect(lambda _checked=False, d=depth, sf=sfmt: _select_rec_fmt(d, sf))
            rec_row.addWidget(rbtn, 1)
            self._rec_depth_btns[(depth, sfmt)] = rbtn
        self._refresh_rec_fmt_cb = _refresh_rec_fmt
        _refresh_rec_fmt()
        fmt_layout.addLayout(rec_row)

        depth_row = QHBoxLayout()
        depth_row.setContentsMargins(0, 0, 0, 0)
        depth_row.setSpacing(4)
        self._depth_btns = {}

        def _refresh_export_fmt():
            btn_r = int(self.THEME.get("btn_radius", 4))
            cur_key = (self.bounce_bitdepth, self.bounce_sample_format)
            for key, btn in self._depth_btns.items():
                if key == cur_key:
                    btn.setStyleSheet(
                        f"background-color: #245994; color: #ffffff; border: 1px solid #63b3ed; "
                        f"border-radius: {btn_r}px; padding: 2px; font-size: 10px; font-weight: 700;"
                    )
                else:
                    btn.setStyleSheet(
                        f"background-color: #1d3042; color: #9cb8d1; border: 1px solid #33506b; "
                        f"border-radius: {btn_r}px; padding: 2px; font-size: 10px; font-weight: 700;"
                    )
            if self.bounce_sample_format == "float":
                self._dither_btn.setEnabled(False)
                self._dither_btn.setText("○  TPDF Dither (N/A · 32f Float)")
                self._dither_btn.setStyleSheet(
                    f"background-color: #182735; color: #637e96; border: 1px solid #2b4257; "
                    f"border-radius: {btn_r}px; padding: 2px 6px; font-size: 10px; font-weight: 700;"
                )
            elif self.bounce_bitdepth >= 32:
                self._dither_btn.setEnabled(False)
                self._dither_btn.setText("○  TPDF Dither (N/A at 32-bit)")
                self._dither_btn.setStyleSheet(
                    f"background-color: #182735; color: #637e96; border: 1px solid #2b4257; "
                    f"border-radius: {btn_r}px; padding: 2px 6px; font-size: 10px; font-weight: 700;"
                )
            elif self.bounce_dither:
                self._dither_btn.setEnabled(True)
                self._dither_btn.setText("●  TPDF Dither (1-LSB)")
                self._dither_btn.setStyleSheet(
                    f"background-color: #1f4d3b; color: #8cf5c0; border: 1px solid #48d18a; "
                    f"border-radius: {btn_r}px; padding: 2px 6px; font-size: 10px; font-weight: 700;"
                )
            else:
                self._dither_btn.setEnabled(True)
                self._dither_btn.setText("○  TPDF Dither (Off · Round)")
                self._dither_btn.setStyleSheet(
                    f"background-color: #1d3042; color: #9cb8d1; border: 1px solid #33506b; "
                    f"border-radius: {btn_r}px; padding: 2px 6px; font-size: 10px; font-weight: 700;"
                )

        def _select_bitdepth(depth, sfmt):
            self.bounce_bitdepth = depth
            self.bounce_sample_format = sfmt
            if depth == 16 and sfmt == "pcm":
                self.bounce_dither = True
            else:
                self.bounce_dither = False
            _refresh_export_fmt()

        def _toggle_dither():
            if self.bounce_bitdepth >= 32 or self.bounce_sample_format == "float":
                return
            self.bounce_dither = not self.bounce_dither
            _refresh_export_fmt()

        fmt_choices = (
            (16, "pcm", "16-bit", "16-bit integer PCM WAV (universal playback)"),
            (24, "pcm", "24-bit", "24-bit integer PCM WAV (studio headroom)"),
            (32, "pcm", "32i", "32-bit signed integer PCM WAV"),
            (32, "float", "32f", "32-bit IEEE Float WAV (unclipped stems above 0 dBFS)"),
        )
        for depth, sfmt, text_lbl, tip in fmt_choices:
            btn = QPushButton(text_lbl, fmt_box)
            btn.setFixedHeight(22)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, d=depth, sf=sfmt: _select_bitdepth(d, sf))
            depth_row.addWidget(btn, 1)
            self._depth_btns[(depth, sfmt)] = btn
        fmt_layout.addLayout(depth_row)

        self._dither_btn = QPushButton("●  TPDF Dither (1-LSB)", fmt_box)
        self._dither_btn.setFixedHeight(22)
        self._dither_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._dither_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dither_btn.setToolTip(
            "1-LSB Triangular PDF dither eliminates quantization distortion when reducing bit depth"
        )
        self._dither_btn.clicked.connect(_toggle_dither)
        fmt_layout.addWidget(self._dither_btn)
        self._refresh_export_fmt_cb = _refresh_export_fmt
        _refresh_export_fmt()
        body_layout.addWidget(fmt_box)

        self.export_button = QPushButton("Bounce Mix (.wav)", body)
        self.export_button.setObjectName("exportBtn")
        self.export_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.export_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.export_button.clicked.connect(self.bounce)
        body_layout.addWidget(self.export_button)

        self._bounce_prog_lbl = QLabel("Bounce: ready", body)
        self._bounce_prog_lbl.setStyleSheet("background: transparent; color: #9cb8d1; font-size: 10px; font-weight: 700;")
        body_layout.addWidget(self._bounce_prog_lbl)

        self._bounce_bar = QProgressBar(body)
        self._bounce_bar.setObjectName("bounceBar")
        self._bounce_bar.setRange(0, 1000)
        self._bounce_bar.setValue(0)
        self._bounce_bar.setTextVisible(False)
        body_layout.addWidget(self._bounce_bar)

        body_layout.addStretch(1)

        # Quick Guide
        tips_box = QFrame(body)
        self._tips_box = tips_box
        card_r = int(T.get("card_radius", 6))
        tips_box.setStyleSheet(
            f"background-color: {T['bg_header']}; border: 1px solid {T.get('border_subtle', '#38546e')}; "
            f"border-radius: {card_r}px;"
        )
        tips_layout = QVBoxLayout(tips_box)
        tips_layout.setContentsMargins(8, 6, 8, 6)
        tips_layout.setSpacing(3)

        tips_hdr = QLabel("QUICK GUIDE", tips_box)
        tips_hdr.setProperty("class", "sectionLbl")
        tips_layout.addWidget(tips_hdr)

        tips_text = QLabel(
            "• Drag & drop .wav onto any track or slot\n"
            "• Scroll wheel over waveforms to zoom\n"
            "• Click / drag top view to scrub playhead\n"
            "• Spacebar toggles Play / Pause\n"
            "• Double-click fader / pan to reset\n"
            "• Arm ● Rec (flashes), click REC",
            tips_box,
        )
        tips_text.setWordWrap(True)
        tips_text.setStyleSheet("background: transparent; color: #c9dced; font-size: 10px;")
        tips_layout.addWidget(tips_text)
        body_layout.addWidget(tips_box)

        self._mixer_layout.addWidget(panel)

    # ---------- Thread-safe UI helper ----------

    def _ui_call(self, fn, *args, **kwargs):
        if self._closing:
            return
        self._ui_bridge.post(fn, *args, **kwargs)

    def _set_status(self, text):
        self._ui_call(self.status_label.setText, text)

    def _show_info(self, title, message):
        QMessageBox.information(self.root, title, message)

    def _show_error(self, title, message):
        QMessageBox.critical(self.root, title, message)

    def _set_meter_peaks(
        self, ch_levels, master_levels=None, ch_true_peaks=None, master_true_peaks=None
    ):
        with self._meter_lock:
            for i in range(min(4, len(ch_levels))):
                self._channel_peaks[i] = ch_levels[i]
            if master_levels is not None and len(master_levels) >= 2:
                self._master_peaks[0] = master_levels[0]
                self._master_peaks[1] = master_levels[1]
            if ch_true_peaks is not None:
                for i in range(min(4, len(ch_true_peaks))):
                    if ch_true_peaks[i] > self._channel_true_peaks[i]:
                        self._channel_true_peaks[i] = ch_true_peaks[i]
            if master_true_peaks is not None and len(master_true_peaks) >= 2:
                if master_true_peaks[0] > self._master_true_peaks[0]:
                    self._master_true_peaks[0] = master_true_peaks[0]
                if master_true_peaks[1] > self._master_true_peaks[1]:
                    self._master_true_peaks[1] = master_true_peaks[1]

    def _reset_meter_peaks(self):
        with self._meter_lock:
            self._channel_peaks = [0.0, 0.0, 0.0, 0.0]
            self._master_peaks = [0.0, 0.0]
            self._channel_true_peaks = [0.0, 0.0, 0.0, 0.0]
            self._master_true_peaks = [0.0, 0.0]

    def _get_master_volume(self):
        with self._master_lock:
            return self._master_volume

    def _get_master_limiter_enabled(self):
        with self._master_lock:
            return bool(getattr(self, "_master_limiter_enabled", False))

    def _on_master_limiter_toggle(self, enabled):
        flag = bool(enabled)
        prev = self._get_master_limiter_enabled()
        if flag and hasattr(self, "_master_limiter"):
            self._master_limiter.reset()
        with self._master_lock:
            self._master_limiter_enabled = flag
        if hasattr(self, "_undo_stack") and not self._undo_stack.is_replaying and flag != prev:
            self._undo_stack.push(
                EditCommand(
                    f"Master Limiter {'On' if flag else 'Off'}",
                    apply_fn=lambda v=flag: self._apply_master_limiter_ui(v),
                    undo_fn=lambda v=prev: self._apply_master_limiter_ui(v),
                )
            )

    def _set_name_focus_filter(self, active):
        """Install/remove the global focus-release event filter only while nameBox is focused."""
        if active and not self._name_filter_installed:
            self._app.installEventFilter(self.root)
            self._name_filter_installed = True
        elif not active and self._name_filter_installed:
            self._app.removeEventFilter(self.root)
            self._name_filter_installed = False

    def _select_buffer_size(self, buffer_size):
        if buffer_size not in SUPPORTED_BUFFER_SIZES:
            return
        self.buffer = int(buffer_size)
        if hasattr(self, "_settings"):
            self._settings.setValue("audio/buffer_size", self.buffer)
        for bsize, act in self._buffer_actions.items():
            act.setChecked(bsize == self.buffer)
        note = " (applies on next Play/Rec)" if self._is_busy() else ""
        self._set_status(f"Buffer size: {self.buffer} frames{note}")

    def _select_audio_device(self, kind, device_index, device_name):
        name_val = str(device_name or "")
        if kind == "output":
            self._output_device_index = device_index
            self._output_device_name = name_val
            if hasattr(self, "_settings"):
                self._settings.setValue("audio/output_device", name_val)
            label = name_val if name_val else "System Default"
            note = " (applies on next Play/Rec)" if self._is_busy() else ""
            self._set_status(f"Output: {label}{note}")
        else:
            self._input_device_index = device_index
            self._input_device_name = name_val
            if hasattr(self, "_settings"):
                self._settings.setValue("audio/input_device", name_val)
            label = name_val if name_val else "System Default"
            note = " (applies on next Rec)" if self._is_busy() else ""
            self._set_status(f"Input: {label}{note}")

    def _populate_device_menu(self, menu, kind):
        menu.clear()
        if pyaudio is None:
            placeholder = QAction("PyAudio not installed", self.root)
            placeholder.setEnabled(False)
            menu.addAction(placeholder)
            return

        devices = []
        pa = None
        try:
            pa = pyaudio.PyAudio()
            info = list_audio_devices(pa)
            devices = info["outputs"] if kind == "output" else info["inputs"]
        except Exception as exc:
            err_act = QAction(f"Could not query devices: {exc}", self.root)
            err_act.setEnabled(False)
            menu.addAction(err_act)
            return
        finally:
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass

        saved_name = self._output_device_name if kind == "output" else self._input_device_name
        saved_idx = self._output_device_index if kind == "output" else self._input_device_index

        grp = QActionGroup(menu)
        grp.setExclusive(True)

        default_act = QAction("System Default", menu)
        default_act.setCheckable(True)
        default_act.setChecked(saved_name == "" and saved_idx is None)
        default_act.triggered.connect(
            lambda _checked=False, k=kind: self._select_audio_device(k, None, "")
        )
        grp.addAction(default_act)
        menu.addAction(default_act)

        if devices:
            menu.addSeparator()
        matched_saved = False
        for dev in devices:
            dev_idx = dev["index"]
            dev_name = dev["name"]
            sr_khz = dev.get("default_sample_rate", 0) / 1000.0
            ch_count = dev["max_output_channels"] if kind == "output" else dev["max_input_channels"]
            sr_txt = f"{sr_khz:.1f} kHz" if sr_khz > 0 else ""
            suffix = f" ({ch_count}ch, {sr_txt})" if sr_txt else f" ({ch_count}ch)"
            act = QAction(f"{dev_name}{suffix}", menu)
            act.setCheckable(True)
            is_selected = False
            if saved_idx is not None and dev_idx == saved_idx and (not saved_name or dev_name == saved_name):
                is_selected = True
            elif not matched_saved and saved_name and dev_name == saved_name:
                is_selected = True
            if is_selected:
                matched_saved = True
            act.setChecked(is_selected)
            act.triggered.connect(
                lambda _checked=False, k=kind, i=dev_idx, n=dev_name: self._select_audio_device(k, i, n)
            )
            grp.addAction(act)
            menu.addAction(act)
        if saved_name and not matched_saved:
            default_act.setChecked(True)

    def _resolve_device_index(self, pa, kind):
        """Resolve a saved audio device by name/index, gracefully falling back to System Default."""
        saved_name = self._output_device_name if kind == "output" else self._input_device_name
        cached_idx = self._output_device_index if kind == "output" else self._input_device_index
        if not saved_name and cached_idx is None:
            return None
        try:
            info = list_audio_devices(pa)
            entries = info["outputs"] if kind == "output" else info["inputs"]
        except Exception:
            return cached_idx
        if cached_idx is not None:
            for dev in entries:
                if dev["index"] == cached_idx and (not saved_name or dev["name"] == saved_name):
                    return cached_idx
        if saved_name:
            for dev in entries:
                if dev["name"] == saved_name:
                    return dev["index"]
        return None

    def _open_output_stream(self, pa, preferred_rate, frames_per_buffer=None):
        """Open stereo PyAudio output stream preferring paFloat32, falling back to paInt16."""
        buf_size = int(self.buffer if frames_per_buffer is None else frames_per_buffer)
        return open_output_stream(
            pa,
            preferred_rate,
            frames_per_buffer=buf_size,
            device_index=self._resolve_device_index(pa, "output"),
            pa_module=pyaudio,
        )

    def _open_input_stream(
        self,
        pa,
        preferred_rate,
        target_bitdepth=16,
        target_sample_format="pcm",
        frames_per_buffer=None,
    ):
        """Open mono PyAudio input stream (prefers paFloat32 for 24-bit/32f capture, paInt16 fallback)."""
        buf_size = int(self.buffer if frames_per_buffer is None else frames_per_buffer)
        return open_input_stream(
            pa,
            preferred_rate,
            target_bitdepth=target_bitdepth,
            target_sample_format=target_sample_format,
            frames_per_buffer=buf_size,
            device_index=self._resolve_device_index(pa, "input"),
            pa_module=pyaudio,
        )

    def _on_master_vol_change(self, db):
        new_db = float(db)
        old_db = getattr(self, "_last_master_vol_db", 0.0)
        self._last_master_vol_db = new_db
        gain = db_to_linear(new_db)
        with self._master_lock:
            self._master_volume = gain
        self.master_vol_badge.set_db_display(format_fader_db(new_db), new_db)
        if (
            hasattr(self, "_undo_stack")
            and not self._undo_stack.is_replaying
            and abs(new_db - old_db) > 1e-4
        ):
            self._undo_stack.push(
                EditCommand(
                    f"Master Volume ({format_fader_db(new_db)})",
                    apply_fn=lambda v=new_db: self._apply_master_vol_ui(v),
                    undo_fn=lambda v=old_db: self._apply_master_vol_ui(v),
                    merge_key="master_vol",
                )
            )

    def _update_session_duration(self):
        """Recompute total session duration (max length across loaded channels) and update playhead bar."""
        max_dur = 0.0
        for ch in self.channel_states:
            path = ch.get_filepath()
            if not path:
                continue
            try:
                with open_wav_read(path) as wf:
                    sr = max(1, wf.getframerate())
                    dur = wf.getnframes() / float(sr)
                    if dur > max_dur:
                        max_dur = dur
            except Exception:
                pass
        with self._seek_lock:
            self._session_duration_sec = max_dur
            if self._playhead_sec > max_dur:
                self._playhead_sec = 0.0
            cur_pos = self._playhead_sec
        self._ui_call(self.timeline.set_duration, max_dur)
        self._ui_call(self.timeline.set_position, cur_pos)

    def seek_to_seconds(self, target_sec):
        """Scrub / seek playhead to target_sec (works stopped, playing, or paused)."""
        with self._seek_lock:
            dur = self._session_duration_sec
            clamped = max(0.0, min(dur, float(target_sec))) if dur > 0.0 else 0.0
            self._playhead_sec = clamped
            with self._state_lock:
                is_playing = self.playing
            if is_playing:
                self._pending_seek_sec = clamped
        self.timeline.set_position(clamped)
        if not is_playing and dur > 0.0:
            self._set_status(f"Playhead: {format_timecode(clamped)}")

    def _poll_meters(self):
        """60 FPS main-thread loop: VU meters, playhead sync, and armed Rec LED flashing."""
        if self._closing:
            return

        with self._state_lock:
            is_playing = self.playing
            is_paused = self.paused
            is_recording = self.recording

        with self._meter_lock:
            ch_peaks = list(self._channel_peaks)
            m_peaks = list(self._master_peaks)
            ch_true = list(self._channel_true_peaks)
            m_true = list(self._master_true_peaks)
            self._channel_true_peaks = [0.0, 0.0, 0.0, 0.0]
            self._master_true_peaks = [0.0, 0.0]
            if not is_playing and not is_recording:
                self._channel_peaks = [0.0, 0.0, 0.0, 0.0]
                self._master_peaks = [0.0, 0.0]

        now = time.monotonic()
        for idx, meter in enumerate(self._channel_meters):
            meter.update_level(ch_peaks[idx])
        for idx, readout in enumerate(self._channel_peak_readouts):
            readout.update_peak(ch_true[idx], now=now)
        for idx, meter in enumerate(self._master_meters):
            meter.update_level(m_peaks[idx])
        if self._master_peak_readout is not None:
            self._master_peak_readout.update_peak(max(m_true[0], m_true[1]), now=now)

        snaps_aud = [ch.snapshot() for ch in self.channel_states]
        any_s = any(s.solo for s in snaps_aud)
        self.timeline.set_audible_flags([(not s.mute) and (not any_s or s.solo) for s in snaps_aud])

        if is_recording:
            with self._rec_wave_lock:
                r_act = self._rec_wave_active
                r_armed = list(self._rec_wave_armed)
                r_peaks = list(self._rec_wave_peaks)
                r_elapsed = self._rec_wave_elapsed
            if r_act:
                self.timeline.update_live_recording(True, r_armed, r_peaks, r_elapsed)
        elif is_playing and not is_paused:
            with self._seek_lock:
                pos_sec = self._playhead_sec
            self.timeline.set_position(pos_sec)

        # Synchronized ~2 Hz flash for armed Rec buttons (30 FPS -> toggle every 14 ticks)
        self._blink_tick += 1
        blink_hi = (self._blink_tick // 14) % 2 == 0
        any_armed = False
        for idx, snap in enumerate(snaps_aud):
            armed = snap.rec_armed
            if armed:
                any_armed = True
            if idx < len(self._rec_pad_modes):
                if armed and is_recording:
                    self._rec_pad_modes[idx]("solid")
                elif armed:
                    self._rec_pad_modes[idx]("blink_hi" if blink_hi else "blink_lo")
                else:
                    self._rec_pad_modes[idx](None)

        if is_recording:
            self._set_rec_mode("solid")
        elif any_armed:
            self._set_rec_mode("blink_hi" if blink_hi else "blink_lo")
        else:
            self._set_rec_mode("off")

    def _on_space_key(self, ignore_focus=False):
        """Spacebar shortcut: Play/Pause/Resume, or Stop when recording (ignored while typing or bouncing)."""
        if not ignore_focus and self.nameBox.hasFocus():
            return
        with self._state_lock:
            is_playing = self.playing
            is_recording = self.recording
            is_bouncing = self.bouncing
        if is_bouncing:
            return
        if is_recording:
            self.stop()
        elif is_playing:
            self.press_pause()
        else:
            self.press_play()

    def _set_bounce_progress(self, fraction, label=None, bar_color="#48d18a"):
        frac = max(0.0, min(1.0, float(fraction)))
        self._bounce_bar.setValue(int(round(frac * 1000)))
        if bar_color != self._last_bounce_color:
            self._last_bounce_color = bar_color
            self._bounce_bar.setStyleSheet(
                f"""
                QProgressBar#bounceBar {{
                    background-color: {self.THEME['bg_well']};
                    border: 1px solid #38546e;
                    border-radius: 4px;
                    max-height: 12px;
                    min-height: 12px;
                }}
                QProgressBar#bounceBar::chunk {{
                    background-color: {bar_color};
                    border-radius: 3px;
                }}
                """
            )
        if label is not None:
            self._bounce_prog_lbl.setText(label)

    # ---------- Slider, Pad, Track Appearance & Effect Popup Callbacks ----------

    def _format_pan_text(self, val):
        if abs(val - 0.5) < 0.02:
            return "Pan: C"
        if val < 0.5:
            pct = int(round((0.5 - val) * 200))
            return f"Pan: {pct}% L"
        pct = int(round((val - 0.5) * 200))
        return f"Pan: {pct}% R"

    def _apply_channel_vol_ui(self, channel_idx, db):
        val = float(db)
        self._last_ch_vol_db[channel_idx] = val
        self.channel_states[channel_idx].set_volume_db(val)
        if channel_idx < len(self._ch_widgets):
            cw = self._ch_widgets[channel_idx]
            fader = cw.get("vol_fader")
            if fader is not None:
                fader.blockSignals(True)
                fader.set_db(val)
                fader.blockSignals(False)
            badge = cw.get("vol_badge")
            if badge is not None:
                badge.set_db_display(format_fader_db(val), val)

    def _apply_master_vol_ui(self, db):
        val = float(db)
        self._last_master_vol_db = val
        with self._master_lock:
            self._master_volume = db_to_linear(val)
        if hasattr(self, "master_scale"):
            self.master_scale.blockSignals(True)
            self.master_scale.set_db(val)
            self.master_scale.blockSignals(False)
        if hasattr(self, "master_vol_badge"):
            self.master_vol_badge.set_db_display(format_fader_db(val), val)

    def _apply_master_limiter_ui(self, enabled):
        flag = bool(enabled)
        if flag and hasattr(self, "_master_limiter"):
            self._master_limiter.reset()
        with self._master_lock:
            self._master_limiter_enabled = flag
        if hasattr(self, "_master_lim_btn"):
            self._master_lim_btn.blockSignals(True)
            self._master_lim_btn.setChecked(flag)
            self._master_lim_btn.blockSignals(False)

    def _apply_channel_pan_ui(self, channel_idx, value):
        val = max(0.0, min(1.0, float(value)))
        self._last_ch_pan[channel_idx] = val
        self.channel_states[channel_idx].set_pan(val)
        if channel_idx < len(self._ch_widgets):
            cw = self._ch_widgets[channel_idx]
            slider = cw.get("pan_slider")
            if slider is not None:
                slider.blockSignals(True)
                slider.set_pan(val)
                slider.blockSignals(False)
            lbl = cw.get("pan_lbl")
            if lbl is not None:
                lbl.setText(self._format_pan_text(val))

    def _apply_channel_pad_ui(self, channel_idx, pad_kind, enabled):
        flag = bool(enabled)
        ch = self.channel_states[channel_idx]
        widget_key = None
        if pad_kind == "solo":
            ch.set_solo(flag)
            widget_key = "solo_pad"
        elif pad_kind == "mute":
            ch.set_mute(flag)
            widget_key = "mute_pad"
        elif pad_kind == "polarity":
            ch.set_polarity_invert(flag)
            widget_key = "pol_pad"
        elif pad_kind == "rec":
            ch.set_rec_armed(flag)
            widget_key = "rec_pad"
        if widget_key and channel_idx < len(self._ch_widgets):
            pad = self._ch_widgets[channel_idx].get(widget_key)
            if pad is not None:
                pad.blockSignals(True)
                pad.setChecked(flag)
                pad.blockSignals(False)

    def _apply_effect_enabled_ui(self, channel_idx, effect_key, enabled, open_popup=False):
        en = bool(enabled)
        if en and effect_key in ("delay", "chorus"):
            self.channel_states[channel_idx].get_processor(effect_key).reset()
        self.channel_states[channel_idx].set_effect_enabled(effect_key, en)
        if channel_idx < len(self._ch_widgets):
            slot = self._ch_widgets[channel_idx].get("fx_slots", {}).get(effect_key)
            if slot is not None:
                slot.blockSignals(True)
                slot.set_enabled(en)
                slot.blockSignals(False)
        if en and open_popup:
            self.open_effect_window(channel_idx, effect_key)
        elif not en:
            self._close_effect_window(channel_idx, effect_key)

    def _apply_effect_params_ui(self, channel_idx, effect_key, params_dict):
        proc = self.channel_states[channel_idx].get_processor(effect_key)
        apply_effect_params_dict(effect_key, proc, params_dict)
        popup = self._effect_windows.get((channel_idx, effect_key))
        if popup is not None and popup.is_open() and hasattr(popup, "sync_from_processor"):
            popup.sync_from_processor()

    def _apply_track_name_ui(self, channel_idx, name):
        self.channel_states[channel_idx].set_name(name)
        clean = self.channel_states[channel_idx].get_name()
        if channel_idx < len(self._ch_widgets):
            hdr_lbl = self._ch_widgets[channel_idx].get("hdr_lbl")
            if hdr_lbl is not None:
                hdr_lbl.setText(clean.upper())
        if hasattr(self, "timeline") and hasattr(self.timeline, "set_track_name"):
            self.timeline.set_track_name(channel_idx, clean)

    def _apply_track_color_ui(self, channel_idx, color_hex):
        self.channel_states[channel_idx].set_color(color_hex)
        col = self.channel_states[channel_idx].get_color()
        if channel_idx < len(self._ch_widgets):
            cw = self._ch_widgets[channel_idx]
            hdr = cw.get("header")
            if hdr is not None:
                T = self.THEME
                hdr_r = max(1, int(T.get("card_radius", 6)) - 1)
                hdr_bd = T.get("border_header", "#2e4963")
                hdr.setStyleSheet(
                    f"QFrame#chHeader {{ background-color: {T['bg_header']}; "
                    f"border-top: 3px solid {col}; "
                    f"border-bottom: 1px solid {hdr_bd}; "
                    f"border-top-left-radius: {hdr_r}px; border-top-right-radius: {hdr_r}px; }}"
                )
            fws = cw.get("fader_with_scale")
            if fws is not None and hasattr(fws, "set_accent_color"):
                fws.set_accent_color(col)
        if hasattr(self, "timeline") and hasattr(self.timeline, "set_track_color"):
            self.timeline.set_track_color(channel_idx, col)

    def _prompt_rename_track(self, channel_idx):
        current = self.channel_states[channel_idx].get_name()
        new_name, ok = QInputDialog.getText(
            self.root,
            f"Rename Channel {channel_idx + 1}",
            "Track name:",
            text=current,
        )
        if not ok:
            return
        clean = str(new_name or "").strip() or f"Channel {channel_idx + 1}"
        if clean == current:
            return
        self._apply_track_name_ui(channel_idx, clean)
        self._undo_stack.push(
            EditCommand(
                f"Rename Ch {channel_idx + 1} to '{clean}'",
                apply_fn=lambda c=channel_idx, n=clean: self._apply_track_name_ui(c, n),
                undo_fn=lambda c=channel_idx, n=current: self._apply_track_name_ui(c, n),
            )
        )

    @staticmethod
    def _make_color_swatch_icon(hex_color):
        from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

        pm = QPixmap(12, 12)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QColor(255, 255, 255, 110))
        p.setBrush(QColor(hex_color))
        p.drawRoundedRect(1, 1, 10, 10, 3, 3)
        p.end()
        return QIcon(pm)

    def _populate_track_color_submenu(self, color_menu, channel_idx):
        cur_col = self.channel_states[channel_idx].get_color()
        for label, hex_col in TRACK_COLOR_PALETTE:
            act = QAction(self._make_color_swatch_icon(hex_col), label, color_menu)
            act.setCheckable(True)
            act.setChecked(hex_col.lower() == cur_col.lower())
            act.triggered.connect(
                lambda _chk=False, c=channel_idx, hc=hex_col: self._set_track_color_undoable(c, hc)
            )
            color_menu.addAction(act)
        color_menu.addSeparator()
        custom_act = QAction("Custom Color...", color_menu)
        custom_act.triggered.connect(lambda _chk=False, c=channel_idx: self._pick_custom_track_color(c))
        color_menu.addAction(custom_act)

    def _open_track_header_menu(self, channel_idx, global_pos):
        menu = QMenu(self.root)
        rename_act = QAction("Rename Track...", menu)
        rename_act.triggered.connect(lambda _chk=False, c=channel_idx: self._prompt_rename_track(c))
        menu.addAction(rename_act)

        color_menu = menu.addMenu("Track Color")
        self._populate_track_color_submenu(color_menu, channel_idx)

        menu.addSeparator()
        reset_act = QAction("Reset Name & Color", menu)
        reset_act.triggered.connect(lambda _chk=False, c=channel_idx: self._reset_track_appearance(c))
        menu.addAction(reset_act)
        menu.exec(global_pos)

    def _reset_track_appearance(self, channel_idx):
        default_name = f"Channel {channel_idx + 1}"
        default_col = self.TRACK_ACCENTS[channel_idx % len(self.TRACK_ACCENTS)]
        old_name = self.channel_states[channel_idx].get_name()
        old_col = self.channel_states[channel_idx].get_color()
        if old_name == default_name and old_col.lower() == default_col.lower():
            return

        def _apply():
            self._apply_track_name_ui(channel_idx, default_name)
            self._apply_track_color_ui(channel_idx, default_col)

        def _undo():
            self._apply_track_name_ui(channel_idx, old_name)
            self._apply_track_color_ui(channel_idx, old_col)

        _apply()
        self._undo_stack.push(
            EditCommand(f"Reset Ch {channel_idx + 1} Appearance", apply_fn=_apply, undo_fn=_undo)
        )

    def _pick_custom_track_color(self, channel_idx):
        from PySide6.QtGui import QColor

        initial = QColor(self.channel_states[channel_idx].get_color())
        chosen = QColorDialog.getColor(initial, self.root, f"Track Color — Channel {channel_idx + 1}")
        if chosen.isValid():
            self._set_track_color_undoable(channel_idx, chosen.name())

    def _set_track_color_undoable(self, channel_idx, new_color):
        old_color = self.channel_states[channel_idx].get_color()
        if str(new_color).lower() == old_color.lower():
            return
        self._apply_track_color_ui(channel_idx, new_color)
        self._undo_stack.push(
            EditCommand(
                f"Ch {channel_idx + 1} Color",
                apply_fn=lambda c=channel_idx, col=new_color: self._apply_track_color_ui(c, col),
                undo_fn=lambda c=channel_idx, col=old_color: self._apply_track_color_ui(c, col),
            )
        )

    def _on_solo_toggle(self, channel_idx, enabled):
        flag = bool(enabled)
        prev = self.channel_states[channel_idx].snapshot().solo
        self.channel_states[channel_idx].set_solo(flag)
        if hasattr(self, "_undo_stack") and not self._undo_stack.is_replaying and flag != prev:
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} Solo {'On' if flag else 'Off'}",
                    apply_fn=lambda c=channel_idx, v=flag: self._apply_channel_pad_ui(c, "solo", v),
                    undo_fn=lambda c=channel_idx, v=prev: self._apply_channel_pad_ui(c, "solo", v),
                )
            )

    def _on_mute_toggle(self, channel_idx, enabled):
        flag = bool(enabled)
        prev = self.channel_states[channel_idx].snapshot().mute
        self.channel_states[channel_idx].set_mute(flag)
        if hasattr(self, "_undo_stack") and not self._undo_stack.is_replaying and flag != prev:
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} Mute {'On' if flag else 'Off'}",
                    apply_fn=lambda c=channel_idx, v=flag: self._apply_channel_pad_ui(c, "mute", v),
                    undo_fn=lambda c=channel_idx, v=prev: self._apply_channel_pad_ui(c, "mute", v),
                )
            )

    def _on_polarity_toggle(self, channel_idx, enabled):
        flag = bool(enabled)
        prev = self.channel_states[channel_idx].snapshot().polarity_invert
        self.channel_states[channel_idx].set_polarity_invert(flag)
        if hasattr(self, "_undo_stack") and not self._undo_stack.is_replaying and flag != prev:
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} Phase {'Invert' if flag else 'Normal'}",
                    apply_fn=lambda c=channel_idx, v=flag: self._apply_channel_pad_ui(c, "polarity", v),
                    undo_fn=lambda c=channel_idx, v=prev: self._apply_channel_pad_ui(c, "polarity", v),
                )
            )

    def _on_vol_change(self, channel_idx, db, badge=None):
        val = float(db)
        old_db = self._last_ch_vol_db[channel_idx]
        self._last_ch_vol_db[channel_idx] = val
        self.channel_states[channel_idx].set_volume_db(val)
        if badge is not None:
            badge.set_db_display(format_fader_db(val), val)
        if (
            hasattr(self, "_undo_stack")
            and not self._undo_stack.is_replaying
            and abs(val - old_db) > 1e-4
        ):
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} Volume ({format_fader_db(val)})",
                    apply_fn=lambda c=channel_idx, v=val: self._apply_channel_vol_ui(c, v),
                    undo_fn=lambda c=channel_idx, v=old_db: self._apply_channel_vol_ui(c, v),
                    merge_key=f"ch_vol_{channel_idx}",
                )
            )

    def _on_pan_change(self, channel_idx, value, label_widget):
        val = float(value)
        old_pan = self._last_ch_pan[channel_idx]
        self._last_ch_pan[channel_idx] = val
        self.channel_states[channel_idx].set_pan(val)
        label_widget.setText(self._format_pan_text(val))
        if (
            hasattr(self, "_undo_stack")
            and not self._undo_stack.is_replaying
            and abs(val - old_pan) > 1e-4
        ):
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} Pan ({self._format_pan_text(val)})",
                    apply_fn=lambda c=channel_idx, v=val: self._apply_channel_pan_ui(c, v),
                    undo_fn=lambda c=channel_idx, v=old_pan: self._apply_channel_pan_ui(c, v),
                    merge_key=f"ch_pan_{channel_idx}",
                )
            )

    def _on_effect_toggle(self, channel_idx, effect_key, enabled):
        en = bool(enabled)
        prev = bool(getattr(self.channel_states[channel_idx].snapshot(), f"{effect_key}_enabled", False))
        if en and effect_key in ("delay", "chorus"):
            self.channel_states[channel_idx].get_processor(effect_key).reset()
        self.channel_states[channel_idx].set_effect_enabled(effect_key, en)
        if en:
            self.open_effect_window(channel_idx, effect_key)
        else:
            self._close_effect_window(channel_idx, effect_key)
        if hasattr(self, "_undo_stack") and not self._undo_stack.is_replaying and en != prev:
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} {effect_key.title()} {'On' if en else 'Off'}",
                    apply_fn=lambda c=channel_idx, k=effect_key, v=en: self._apply_effect_enabled_ui(
                        c, k, v, open_popup=False
                    ),
                    undo_fn=lambda c=channel_idx, k=effect_key, v=prev: self._apply_effect_enabled_ui(
                        c, k, v, open_popup=False
                    ),
                )
            )

    def open_effect_window(self, channel_idx, effect_key):
        key = (channel_idx, effect_key)
        existing = self._effect_windows.get(key)
        if existing is not None and existing.is_open():
            existing.focus()
            return

        win_cls = None
        for spec in self.EFFECT_SPECS:
            if spec[0] == effect_key:
                win_cls = spec[-1]
                break
        if win_cls is None:
            return

        processor = self.channel_states[channel_idx].get_processor(effect_key)

        def on_popup_close():
            self._effect_windows.pop(key, None)

        popup = win_cls(
            parent=self.root,
            processor=processor,
            channel_num=channel_idx + 1,
            on_close=on_popup_close,
        )

        def _tuple_to_dict(vals):
            if vals is None:
                return {}
            if effect_key == "compressor":
                keys = ("threshold_db", "ratio", "attack_ms", "release_ms", "makeup_db")
            elif effect_key == "chorus":
                keys = ("rate", "depth_ms", "base_delay_ms", "mix")
            elif effect_key == "tremolo":
                keys = ("rate", "depth")
            else:
                keys = ("delay_ms", "feedback", "mix")
            return {k: float(v) for k, v in zip(keys, vals)}

        def _on_fx_params_changed(old_tuple, new_tuple):
            if not hasattr(self, "_undo_stack") or self._undo_stack.is_replaying:
                return
            old_d = _tuple_to_dict(old_tuple)
            new_d = _tuple_to_dict(new_tuple)
            if old_d == new_d:
                return
            self._undo_stack.push(
                EditCommand(
                    f"Ch {channel_idx + 1} {effect_key.title()} Params",
                    apply_fn=lambda c=channel_idx, k=effect_key, p=new_d: self._apply_effect_params_ui(
                        c, k, p
                    ),
                    undo_fn=lambda c=channel_idx, k=effect_key, p=old_d: self._apply_effect_params_ui(
                        c, k, p
                    ),
                    merge_key=f"fx_{channel_idx}_{effect_key}",
                )
            )

        if hasattr(popup, "set_on_params_changed"):
            popup.set_on_params_changed(_on_fx_params_changed)
        self._effect_windows[key] = popup

    def _position_effect_window(self, popup):
        """Tile newly opened effect popups side-by-side instead of stacking on top of each other."""
        try:
            screen = self.root.screen() or QApplication.primaryScreen()
            avail = screen.availableGeometry() if screen is not None else self.root.frameGeometry()
            root_geo = self.root.frameGeometry()

            # Include titlebar allowance (~28 px on macOS) so rows never overlap frame-to-frame
            frame_extra_h = max(28, popup.frameGeometry().height() - popup.height())
            pw = max(popup.width(), popup.sizeHint().width(), 340)
            ph = max(popup.height(), popup.sizeHint().height(), 240) + frame_extra_h
            gap = 12

            occupied = [
                p.frameGeometry()
                for p in self._effect_windows.values()
                if p is not popup and p.is_open()
            ]

            start_x = max(avail.left() + gap, root_geo.left() + 24)
            if start_x + pw > avail.right() - gap:
                start_x = avail.left() + gap
            start_y = max(avail.top() + gap, root_geo.top() + 72)
            if start_y + ph > avail.bottom() - gap:
                start_y = avail.top() + gap

            # Search left-to-right, top-to-bottom for the first non-overlapping slot
            y = start_y
            placed = False
            while y + ph <= avail.bottom() - gap:
                x = start_x
                while x + pw <= avail.right() - gap:
                    cand = QRect(x, y, pw, ph)
                    if not any(cand.adjusted(-6, -6, 6, 6).intersects(r) for r in occupied):
                        popup.move(x, y)
                        placed = True
                        break
                    x += pw + gap
                if placed:
                    break
                y += ph + gap

            if not placed:
                offset = (len(occupied) % 6) * 28
                cx = min(avail.right() - pw - gap, start_x + offset)
                cy = min(avail.bottom() - ph - gap, start_y + offset)
                popup.move(max(avail.left() + gap, cx), max(avail.top() + gap, cy))
        except Exception:
            pass

    def _close_effect_window(self, channel_idx, effect_key):
        key = (channel_idx, effect_key)
        popup = self._effect_windows.pop(key, None)
        if popup is not None and popup.is_open():
            popup.close()

    # ---------- File Loading ----------

    def open_channel_file(self, channel_idx):
        filepath, _ = QFileDialog.getOpenFileName(
            self.root,
            f"Load WAV for Channel {channel_idx + 1}",
            BASE_DIR,
            "WAV files (*.wav);;All files (*.*)",
        )
        if not filepath:
            return
        self.load_channel_file_path(channel_idx, filepath)

    def load_channel_file_path(self, channel_idx, filepath, record_undo=True):
        """Load a WAV file path directly into a channel (used by file dialog and drag-and-drop)."""
        if self._is_busy():
            self._show_info(
                "Mixer Busy",
                "Please stop playback, recording, or bounce before loading a new file.",
            )
            return False

        try:
            with open_wav_read(filepath) as wf:
                channels = wf.getnchannels()
                samplefreq = wf.getframerate()
                sampwidth = wf.getsampwidth()
                samplefmt = wf.getsampleformat()
                bitdepth = sampwidth * 8
                if channels <= 0 or samplefreq <= 0:
                    raise ValueError(f"Invalid WAV header (channels={channels}, rate={samplefreq})")
                if samplefmt == "pcm" and sampwidth not in (1, 2, 3, 4):
                    raise ValueError(f"Unsupported WAV bit depth: {bitdepth}-bit")
                if samplefmt == "float" and sampwidth not in (4, 8):
                    raise ValueError(f"Unsupported IEEE Float WAV bit depth: {bitdepth}-bit")
                length = int(wf.getnframes() / samplefreq)
        except Exception as exc:
            self._show_error("Error loading WAV", f"Could not open file:\n{exc}")
            return False

        prev_path = self.channel_states[channel_idx].get_filepath()
        self.channel_states[channel_idx].set_filepath(filepath)
        well = self._ch_widgets[channel_idx]["file_well"]
        well.set_file_text(os.path.basename(filepath))
        well.file_btn.setToolTip(filepath)
        well.set_meta_text(format_audio_meta(samplefreq, bitdepth, channels, samplefmt))

        mins, secs = divmod(length, 60)
        print(
            f"Channel {channel_idx + 1} audio loaded\n"
            f"  File route: {filepath}\n"
            f"  Number of channels: {channels}\n"
            f"  Sample rate: {samplefreq} Hz\n"
            f"  Bit Depth: {bitdepth}-bit\n"
            f"  Duration: {mins}:{secs:02d}"
        )
        self.timeline.clear_track(channel_idx)
        self._update_session_duration()
        self._load_channel_waveform_async(channel_idx, filepath)
        self._set_status(f"Loaded Ch {channel_idx + 1}: {os.path.basename(filepath)}")

        if (
            record_undo
            and hasattr(self, "_undo_stack")
            and not self._undo_stack.is_replaying
            and prev_path != filepath
        ):
            self._undo_stack.push(
                EditCommand(
                    f"Load '{os.path.basename(filepath)}' on Ch {channel_idx + 1}",
                    apply_fn=lambda c=channel_idx, p=filepath: self._restore_channel_file_ui(c, p),
                    undo_fn=lambda c=channel_idx, p=prev_path: self._restore_channel_file_ui(c, p),
                )
            )
        return True

    def _restore_channel_file_ui(self, channel_idx, filepath):
        """Apply or clear a channel WAV path during Undo/Redo or project load without pushing undo."""
        if filepath and os.path.isfile(filepath):
            self.load_channel_file_path(channel_idx, filepath, record_undo=False)
        else:
            self._clear_channel_file_internal(channel_idx, silent=True)

    def _load_channel_waveform_async(self, channel_idx, filepath):
        """Extract high-resolution waveform envelope on a background thread and paint it on the Arrange view."""

        def _worker():
            try:
                peaks, dur = extract_waveform_peaks(filepath, num_bins=2400)
            except Exception as exc:
                print(f"Waveform extraction skipped: {exc}")
                return
            if self.channel_states[channel_idx].get_filepath() != filepath:
                return

            def _apply():
                if self.channel_states[channel_idx].get_filepath() != filepath:
                    return
                self.timeline.set_track_waveform(
                    channel_idx,
                    peaks,
                    dur,
                    os.path.basename(filepath),
                )

            self._ui_call(_apply)

        threading.Thread(target=_worker, name=f"WaveformCh{channel_idx + 1}", daemon=True).start()

    def _load_zoomed_waveforms_async(self, start_sec, end_sec, num_bins):
        """Extract sample-accurate zoomed waveform detail for the currently visible timeline window."""
        self._zoom_detail_gen += 1
        gen = self._zoom_detail_gen
        paths = [ch.get_filepath() for ch in self.channel_states]
        if not any(paths):
            return

        def _worker():
            for ch_idx, path in enumerate(paths):
                if self._closing or gen != self._zoom_detail_gen:
                    return
                if not path:
                    continue
                try:
                    with open_wav_read(path) as wf:
                        track_dur = wf.getnframes() / float(max(1, wf.getframerate()))
                    vis_s = max(0.0, float(start_sec))
                    vis_e = min(track_dur, float(end_sec))
                    if vis_e <= vis_s:
                        continue
                    bins, _ = extract_waveform_peaks(
                        path,
                        num_bins=max(200, int(num_bins)),
                        start_sec=vis_s,
                        end_sec=vis_e,
                    )
                except Exception:
                    continue
                if self._closing or gen != self._zoom_detail_gen:
                    return
                if self.channel_states[ch_idx].get_filepath() != path:
                    continue

                def _apply_detail(c=ch_idx, p=path, b=bins, s=vis_s, e=vis_e, g=gen):
                    if g != self._zoom_detail_gen or self.channel_states[c].get_filepath() != p:
                        return
                    self.timeline.set_track_detail(c, b, s, e)

                self._ui_call(_apply_detail)

        threading.Thread(target=_worker, name=f"WaveformZoom{gen}", daemon=True).start()

    def _clear_channel_file_internal(self, channel_idx, silent=False):
        self.channel_states[channel_idx].set_filepath(None)
        self.channel_states[channel_idx].reset_effects()
        if channel_idx < len(self._channel_meters):
            self._channel_meters[channel_idx].reset()
        if channel_idx < len(self._channel_peak_readouts):
            self._channel_peak_readouts[channel_idx].clear()
        if channel_idx < len(self._ch_widgets):
            well = self._ch_widgets[channel_idx]["file_well"]
            well.set_file_text("(click or drop .wav)")
            well.file_btn.setToolTip("Click to browse for a .wav file, or drag & drop one here")
            well.set_meta_text("—")
        self.timeline.clear_track(channel_idx)
        self._update_session_duration()
        if not silent:
            self._set_status(f"Cleared Channel {channel_idx + 1}")

    def clear_channel_file(self, channel_idx):
        """Clear the loaded WAV file from a channel without needing to load another."""
        if self._is_busy():
            self._show_info(
                "Mixer Busy",
                "Please stop playback, recording, or bounce before clearing a channel.",
            )
            return

        prev_path = self.channel_states[channel_idx].get_filepath()
        if not prev_path:
            return

        self._clear_channel_file_internal(channel_idx, silent=False)
        if hasattr(self, "_undo_stack") and not self._undo_stack.is_replaying:
            self._undo_stack.push(
                EditCommand(
                    f"Clear Ch {channel_idx + 1} Audio",
                    apply_fn=lambda c=channel_idx: self._clear_channel_file_internal(c, silent=True),
                    undo_fn=lambda c=channel_idx, p=prev_path: self._restore_channel_file_ui(c, p),
                )
            )

    # ---------- Project Management (v2.3) & Undo/Redo ----------

    def _sync_undo_and_title(self):
        if self._closing:
            return
        stack = getattr(self, "_undo_stack", None)
        if stack is None:
            return
        if self._undo_action is not None:
            self._undo_action.setEnabled(stack.can_undo)
            self._undo_action.setText(f"Undo {stack.undo_text}" if stack.can_undo else "Undo")
        if self._redo_action is not None:
            self._redo_action.setEnabled(stack.can_redo)
            self._redo_action.setText(f"Redo {stack.redo_text}" if stack.can_redo else "Redo")
        if hasattr(self, "root") and hasattr(self.root, "setWindowTitle"):
            proj_title = self._project_name or "Untitled"
            dirty_mark = "*" if not stack.is_clean else ""
            self.root.setWindowTitle(f"Mini-DAW — {proj_title}{dirty_mark}")

    def undo(self):
        if self._is_busy():
            self._set_status("Stop playback/recording before undoing")
            return
        desc = self._undo_stack.undo()
        if desc:
            self._set_status(f"Undid: {desc}")

    def redo(self):
        if self._is_busy():
            self._set_status("Stop playback/recording before redoing")
            return
        desc = self._undo_stack.redo()
        if desc:
            self._set_status(f"Redid: {desc}")

    def _get_recent_projects(self):
        if not hasattr(self, "_settings"):
            return []
        raw = self._settings.value("project/recent_files", [])
        if isinstance(raw, str):
            items = [raw] if raw else []
        elif isinstance(raw, (list, tuple)):
            items = [str(p) for p in raw if p]
        else:
            items = []
        seen = set()
        cleaned = []
        for p in items:
            ap = os.path.abspath(p)
            if ap not in seen:
                seen.add(ap)
                cleaned.append(ap)
        return cleaned[:10]

    def _record_recent_project(self, filepath):
        if not hasattr(self, "_settings") or not filepath:
            return
        ap = os.path.abspath(filepath)
        recent = [p for p in self._get_recent_projects() if p != ap]
        recent.insert(0, ap)
        self._settings.setValue("project/recent_files", recent[:10])

    def _clear_recent_projects(self):
        if hasattr(self, "_settings"):
            self._settings.setValue("project/recent_files", [])
        self._set_status("Cleared recent projects")

    def _populate_recent_projects_menu(self):
        if self._recent_menu is None:
            return
        self._recent_menu.clear()
        recent = self._get_recent_projects()
        if not recent:
            empty_act = QAction("(No Recent Projects)", self._recent_menu)
            empty_act.setEnabled(False)
            self._recent_menu.addAction(empty_act)
            return
        for path in recent:
            exists = os.path.isfile(path)
            label = os.path.basename(path) + ("" if exists else " (missing)")
            act = QAction(label, self._recent_menu)
            act.setToolTip(path)
            act.setEnabled(exists)
            act.triggered.connect(lambda _c=False, p=path: self.open_project_path(p))
            self._recent_menu.addAction(act)
        self._recent_menu.addSeparator()
        clear_act = QAction("Clear Recent Projects", self._recent_menu)
        clear_act.triggered.connect(self._clear_recent_projects)
        self._recent_menu.addAction(clear_act)

    def export_project_model(self):
        """Capture the current live mixer, FX, timeline, and export settings as a ProjectModel."""
        with self._seek_lock:
            playhead_sec = self._playhead_sec
        mix_name = self.nameBox.text().strip() if hasattr(self, "nameBox") else ""
        return capture_project_from_engine(
            channel_states=self.channel_states,
            master_volume=self._get_master_volume(),
            master_limiter_enabled=self._get_master_limiter_enabled(),
            master_limiter=getattr(self, "_master_limiter", None),
            playhead_sec=playhead_sec,
            sample_rate=self.rate,
            tempo=getattr(self, "_project_tempo", 120.0),
            name=getattr(self, "_project_name", "Untitled"),
            mix_name=mix_name,
            bounce_bitdepth=getattr(self, "bounce_bitdepth", 16),
            bounce_sample_format=getattr(self, "bounce_sample_format", "pcm"),
            bounce_dither=getattr(self, "bounce_dither", True),
            rec_bitdepth=getattr(self, "rec_bitdepth", 16),
            rec_sample_format=getattr(self, "rec_sample_format", "pcm"),
        )

    def import_project_model(self, project, resolved_paths=None):
        """Apply a ProjectModel onto the audio engine and synchronize all mixer/timeline UI widgets."""
        for key in list(getattr(self, "_effect_windows", {}).keys()):
            self._close_effect_window(*key)

        master_gain, lim_enabled = apply_project_to_engine(
            project,
            self.channel_states,
            master_limiter=getattr(self, "_master_limiter", None),
            resolved_paths=resolved_paths,
        )
        self._project_name = project.name or "Untitled"
        self._project_tempo = float(project.tempo)
        self.rate = int(project.sample_rate) if int(project.sample_rate) > 0 else self.rate

        # Export / Recording preferences
        self.bounce_bitdepth = int(project.export.bounce_bitdepth)
        self.bounce_sample_format = str(project.export.bounce_sample_format)
        self.bounce_dither = bool(project.export.bounce_dither)
        self.rec_bitdepth = int(project.export.rec_bitdepth)
        self.rec_sample_format = str(project.export.rec_sample_format)
        if hasattr(self, "nameBox"):
            self.nameBox.setText(project.export.mix_name or "")
        if hasattr(self, "_refresh_export_fmt_cb"):
            self._refresh_export_fmt_cb()
        if hasattr(self, "_refresh_rec_fmt_cb"):
            self._refresh_rec_fmt_cb()

        # Master controls
        self._apply_master_vol_ui(linear_to_db(master_gain))
        self._apply_master_limiter_ui(lim_enabled)

        # Per-channel controls, appearance, FX slots & waveforms
        for idx in range(len(self.channel_states)):
            ch = self.channel_states[idx]
            snap = ch.snapshot()
            self._apply_track_name_ui(idx, ch.get_name())
            self._apply_track_color_ui(idx, ch.get_color())
            self._apply_channel_vol_ui(idx, linear_to_db(snap.volume))
            self._apply_channel_pan_ui(idx, snap.pan)
            self._apply_channel_pad_ui(idx, "solo", snap.solo)
            self._apply_channel_pad_ui(idx, "mute", snap.mute)
            self._apply_channel_pad_ui(idx, "polarity", snap.polarity_invert)
            self._apply_channel_pad_ui(idx, "rec", snap.rec_armed)
            for fx_key in ("compressor", "chorus", "tremolo", "delay"):
                fx_en = bool(getattr(snap, f"{fx_key}_enabled", False))
                self._apply_effect_enabled_ui(idx, fx_key, fx_en, open_popup=False)
            self._restore_channel_file_ui(idx, snap.filepath)

        # Playhead position
        pos = max(0.0, float(project.timeline.playhead_sec))
        with self._seek_lock:
            self._playhead_sec = pos
            self._pending_seek_sec = None
        if hasattr(self, "timeline") and hasattr(self.timeline, "set_position"):
            self.timeline.set_position(pos)

    def _confirm_unsaved_changes(self):
        """Prompt to Save / Discard / Cancel when the project has unsaved changes. Returns True to proceed."""
        stack = getattr(self, "_undo_stack", None)
        if stack is None or stack.is_clean:
            return True
        proj_title = self._project_name or "Untitled"
        box = QMessageBox(self.root)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved Changes")
        box.setText(f"Save changes to '{proj_title}' before continuing?")
        box.setInformativeText("Your unsaved mixer settings and project changes will be lost if you don't save.")
        save_btn = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
        discard_btn = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(save_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is cancel_btn or clicked is None:
            return False
        if clicked is save_btn:
            return bool(self.save_project_current())
        return clicked is discard_btn

    def new_project(self):
        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback, recording, or bounce first.")
            return
        if not self._confirm_unsaved_changes():
            return
        default_proj = ProjectModel.create_default(name="Untitled", num_tracks=4, sample_rate=44100)
        self._project_path = None
        self.import_project_model(default_proj)
        self._undo_stack.clear()
        self._set_status("New project created")

    def save_project_current(self):
        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback, recording, or bounce before saving.")
            return False
        if not self._project_path:
            return self.save_project_as()
        try:
            proj = self.export_project_model()
            saved = save_project(proj, self._project_path, create_backup=True)
            self._project_path = saved
            self._project_name = proj.name
            self._record_recent_project(saved)
            self._undo_stack.set_clean()
            self._set_status(f"Saved project: {os.path.basename(saved)}")
            return True
        except Exception as exc:
            self._show_error("Save Project Error", f"Could not save project:\n{exc}")
            return False

    def save_project_as(self):
        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback, recording, or bounce before saving.")
            return False
        default_dir = os.path.dirname(self._project_path) if self._project_path else BASE_DIR
        default_name = (self._project_name or "Untitled") + PROJECT_EXTENSION
        dest, _ = QFileDialog.getSaveFileName(
            self.root,
            "Save Mini-DAW Project",
            os.path.join(default_dir, default_name),
            f"Mini-DAW Project (*{PROJECT_EXTENSION})",
        )
        if not dest:
            return False
        if not dest.lower().endswith(PROJECT_EXTENSION):
            dest += PROJECT_EXTENSION
        try:
            proj = self.export_project_model()
            stem = os.path.splitext(os.path.basename(dest))[0].strip()
            if stem:
                proj.name = stem
            saved = save_project(proj, dest, create_backup=True)
            self._project_path = saved
            self._project_name = proj.name
            self._record_recent_project(saved)
            self._undo_stack.set_clean()
            self._set_status(f"Saved project: {os.path.basename(saved)}")
            return True
        except Exception as exc:
            self._show_error("Save Project Error", f"Could not save project:\n{exc}")
            return False

    def open_project(self):
        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback, recording, or bounce before opening a project.")
            return
        start_dir = os.path.dirname(self._project_path) if self._project_path else BASE_DIR
        filepath, _ = QFileDialog.getOpenFileName(
            self.root,
            "Open Mini-DAW Project",
            start_dir,
            f"Mini-DAW Project (*{PROJECT_EXTENSION});;All files (*.*)",
        )
        if not filepath:
            return
        self.open_project_path(filepath)

    def open_project_path(self, filepath):
        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback, recording, or bounce before opening a project.")
            return False
        if not self._confirm_unsaved_changes():
            return False
        try:
            proj, missing = load_project(filepath)
        except Exception as exc:
            self._show_error("Open Project Error", f"Could not open project:\n{exc}")
            return False

        relinked = {}
        if missing:
            dlg = MissingAudioDialog(
                missing, default_dir=os.path.dirname(os.path.abspath(filepath)), parent=self.root
            )
            if dlg.exec() != dlg.DialogCode.Accepted:
                return False
            relinked = dlg.relinked_paths()

        self._project_path = os.path.abspath(filepath)
        self.import_project_model(proj, resolved_paths=relinked if relinked else None)
        self._record_recent_project(self._project_path)
        self._undo_stack.clear()
        if relinked:
            self._undo_stack.mark_dirty()
        self._set_status(f"Opened project: {os.path.basename(self._project_path)}")
        return True

    def collect_project_audio(self):
        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback, recording, or bounce first.")
            return
        if not self._project_path:
            if not self.save_project_as():
                return
        try:
            proj = self.export_project_model()
            res = collect_all_audio(proj, self._project_path)
            for ch_idx, new_path in res["relinked_paths"].items():
                self.channel_states[ch_idx].set_filepath(new_path)
                if ch_idx < len(self._ch_widgets):
                    self._ch_widgets[ch_idx]["file_well"].file_btn.setToolTip(new_path)
            self._undo_stack.set_clean()
            msg = (
                f"Collected audio into:\n{res['audio_dir']}\n\n"
                f"Copied: {res['copied']} file(s)\n"
                f"Already in project: {res['already_collected']} file(s)"
            )
            if res["missing"]:
                msg += f"\nMissing: {len(res['missing'])} file(s)"
            self._set_status(f"Collected {res['copied']} audio file(s) into project")
            self._show_info("Collect All Audio Complete", msg)
        except Exception as exc:
            self._show_error("Collect All Audio Error", f"Could not collect project audio:\n{exc}")

    def _on_autosave_tick(self):
        if self._closing or self._is_busy():
            return
        stack = getattr(self, "_undo_stack", None)
        if stack is None or stack.is_clean:
            return
        try:
            proj = self.export_project_model()
            write_autosave(proj, BASE_DIR, project_path=self._project_path)
        except Exception as exc:
            print(f"Autosave skipped: {exc}")

    # ---------- Playback (Multithreaded) ----------

    def _is_busy(self):
        with self._state_lock:
            return self.playing or self.recording or self.bouncing

    def _require_pyaudio(self, action_name):
        if pyaudio is None:
            detail = f"\n\nImport error: {_PYAUDIO_IMPORT_ERROR}" if _PYAUDIO_IMPORT_ERROR else ""
            self._show_error(
                "PyAudio Not Installed",
                f"Cannot start {action_name} because 'pyaudio' could not be loaded in this Python environment.{detail}\n\n"
                "Install PortAudio and PyAudio, e.g.:\n"
                "  brew install portaudio\n"
                "  pip install pyaudio\n\n"
                "(Note: Offline Bounce still works without PyAudio.)",
            )
            return False
        return True

    def press_play(self):
        if not self._require_pyaudio("playback"):
            return

        resumed = False
        already_playing = False
        busy = False
        with self._state_lock:
            if self.playing:
                if self.paused:
                    self.paused = False
                    self._pause_event.set()
                    resumed = True
                else:
                    already_playing = True
            elif self.recording or self.bouncing:
                busy = True

        if resumed:
            self._ui_call(self._set_pause_lit, False)
            self._ui_call(self._set_play_lit, True)
            return
        if already_playing:
            return
        if busy:
            self._show_info(
                "Mixer Busy",
                "Please stop recording or wait for bounce to finish before playing.",
            )
            return

        loaded = [ch.get_filepath() for ch in self.channel_states if ch.get_filepath()]
        if not loaded:
            self._show_info(
                "No Audio Loaded",
                "There's no audio file opened to play. Please load at least one .wav file.",
            )
            return

        with self._state_lock:
            if self.playing or self.recording or self.bouncing:
                return
            self.playing = True
            self.paused = False
            self._transport_gen += 1
            session_gen = self._transport_gen
            self._stop_event.clear()
            self._pause_event.set()
            t = threading.Thread(
                target=self._play_worker,
                args=(session_gen,),
                name="MixerPlayThread",
                daemon=True,
            )
            self._active_thread = t

        for ch in self.channel_states:
            ch.reset_effects()
        if hasattr(self, "_master_limiter"):
            self._master_limiter.reset()

        self._set_status("Playing...")
        self._ui_call(self._set_pause_lit, False)
        self._ui_call(self._set_play_lit, True)
        t.start()

    def press_pause(self):
        """Toggle pause / resume during playback without losing track position."""
        with self._state_lock:
            if not self.playing:
                return
            if self.paused:
                self.paused = False
                self._pause_event.set()
                resuming = True
            else:
                self.paused = True
                self._pause_event.clear()
                resuming = False

        if resuming:
            self._ui_call(self._set_pause_lit, False)
            self._ui_call(self._set_play_lit, True)
        else:
            self._reset_meter_peaks()
            self._ui_call(self._set_play_lit, False)
            self._ui_call(self._set_pause_lit, True)

    @staticmethod
    def _audible_delay_indices(snapshots, master_gain=1.0):
        """Return indices of loaded, audible channels with tail-producing FX (Delay or Chorus)."""
        return _audible_tail_indices(snapshots, master_gain=master_gain)

    def _play_worker(self, session_gen=None):
        pa = None
        stream = None
        wav_handles = [None] * 4
        readers = [None] * 4
        prefetch = None

        try:
            print("Now playing...")
            session_buffer = int(self.buffer)
            wav_handles, session_rate = open_channel_handles(
                self.channel_states, default_rate=self.rate
            )

            pa = pyaudio.PyAudio()
            stream, session_rate, out_fmt, out_frame_bytes = self._open_output_stream(
                pa, session_rate, frames_per_buffer=session_buffer
            )
            readers = build_channel_readers(wav_handles, session_rate)
            prefetch = PrefetchChannelReaders(readers, session_buffer, stop_event=self._stop_event)
            tail = TailTracker()
            buffer_pool = MixBufferPool(session_buffer)
            gain_smoother = MixGainSmoother()

            def _apply_seek(target_sec):
                nonlocal frames_played
                prefetch.seek(target_sec)
                for ch_s in self.channel_states:
                    ch_s.reset_effects()
                if hasattr(self, "_master_limiter"):
                    self._master_limiter.reset()
                gain_smoother.reset()
                frames_played = int(round(target_sec * session_rate))
                tail.reset()

            frames_played = 0
            last_ui_update = 0.0
            chunk_levels = [0.0, 0.0, 0.0, 0.0]
            master_levels = [0.0, 0.0]
            chunk_true_peaks = [0.0, 0.0, 0.0, 0.0]
            master_true_peaks = [0.0, 0.0]

            with self._seek_lock:
                start_sec = self._playhead_sec
                dur_sec = self._session_duration_sec
                self._pending_seek_sec = None
            if start_sec > 0.01 and (dur_sec <= 0.0 or start_sec < dur_sec - 0.05):
                _apply_seek(start_sec)
            else:
                with self._seek_lock:
                    self._playhead_sec = 0.0

            while not self._stop_event.is_set():
                with self._seek_lock:
                    req_seek = self._pending_seek_sec
                    self._pending_seek_sec = None
                if req_seek is not None:
                    _apply_seek(req_seek)

                if not self._pause_event.is_set():
                    elapsed = int(frames_played / float(session_rate))
                    self._set_status(f"Paused {format_timecode(elapsed)}")
                    self._reset_meter_peaks()
                    try:
                        stream.stop_stream()
                    except Exception:
                        pass
                    while not self._pause_event.is_set() and not self._stop_event.is_set():
                        with self._seek_lock:
                            req_seek = self._pending_seek_sec
                            self._pending_seek_sec = None
                        if req_seek is not None:
                            _apply_seek(req_seek)
                            self._set_status(f"Paused {format_timecode(req_seek)}")
                        self._pause_event.wait(timeout=0.05)
                    if self._stop_event.is_set():
                        break
                    # Drain any seek queued right before resume so we never play a stale chunk
                    with self._seek_lock:
                        req_seek = self._pending_seek_sec
                        self._pending_seek_sec = None
                    if req_seek is not None:
                        _apply_seek(req_seek)
                    try:
                        stream.start_stream()
                    except Exception:
                        pass
                    elapsed = int(frames_played / float(session_rate))
                    self._set_status(f"Playing {format_timecode(elapsed)}")
                    last_ui_update = time.monotonic()

                if tail.in_tail:
                    chunks = [[] for _ in readers]
                    any_data = False
                else:
                    chunks, any_data = prefetch.read()
                    if self._stop_event.is_set():
                        break
                snapshots = [ch.snapshot() for ch in self.channel_states]
                master_gain = self._get_master_volume()

                if not any_data:
                    if not tail.in_tail:
                        if not tail.begin(snapshots, session_rate, session_buffer, master_gain=master_gain):
                            print("Audio ended")
                            break
                    tail_chunk_len = tail.next_chunk_len(session_buffer)
                    if tail_chunk_len <= 0:
                        print("Audio ended")
                        break
                    tail_indices = _audible_tail_indices(snapshots, master_gain)
                    if not tail_indices:
                        print("Audio ended")
                        break
                    zero_chunk = buffer_pool.get_zero_chunk(tail_chunk_len)
                    for idx in tail_indices:
                        chunks[idx] = zero_chunk

                active_limiter = (
                    self._master_limiter
                    if self._get_master_limiter_enabled() and hasattr(self, "_master_limiter")
                    else None
                )
                pcm_bytes = mix_stereo_chunk(
                    chunks,
                    snapshots,
                    session_rate,
                    out_levels=chunk_levels,
                    master_gain=master_gain,
                    out_master_levels=master_levels,
                    out_peaks=chunk_true_peaks,
                    out_master_peaks=master_true_peaks,
                    master_limiter=active_limiter,
                    out_format=out_fmt,
                    clamp_float=True,
                    buffer_pool=buffer_pool,
                    gain_smoother=gain_smoother,
                )
                self._set_meter_peaks(
                    chunk_levels, master_levels, chunk_true_peaks, master_true_peaks
                )

                if pcm_bytes:
                    block_frames = len(pcm_bytes) // out_frame_bytes
                    stream.write(pcm_bytes)
                    frames_played += block_frames
                    with self._seek_lock:
                        if self._pending_seek_sec is None and not self._stop_event.is_set():
                            self._playhead_sec = frames_played / float(session_rate)

                    if tail.should_stop_after_block(
                        master_true_peaks[0], master_true_peaks[1], block_frames
                    ):
                        print("Audio ended")
                        break

                now = time.monotonic()
                if now - last_ui_update >= 0.25 and not self._stop_event.is_set():
                    elapsed = int(frames_played / float(session_rate))
                    self._set_status(f"Playing {format_timecode(elapsed)}")
                    last_ui_update = now

            if self._stop_event.is_set():
                with self._seek_lock:
                    self._playhead_sec = 0.0
                    self._pending_seek_sec = None
                self._ui_call(self.timeline.set_position, 0.0)
                self._set_status("Stopped")
            else:
                self._set_status("Playback finished")
                with self._seek_lock:
                    self._playhead_sec = 0.0
                self._ui_call(self.timeline.set_position, 0.0)

        except Exception as exc:
            print(f"Playback error: {exc}")
            self._set_status("Playback error")
            self._ui_call(self._show_error, "Playback Error", f"An error occurred during playback:\n{exc}")
        finally:
            self._reset_meter_peaks()
            if prefetch is not None:
                try:
                    prefetch.close()
                except Exception:
                    pass
            for wf in wav_handles:
                if wf is not None:
                    try:
                        wf.close()
                    except Exception:
                        pass
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass
            with self._state_lock:
                is_current = session_gen is None or session_gen == self._transport_gen
                if is_current:
                    self._ui_call(self._set_play_lit, False)
                    self._ui_call(self._set_pause_lit, False)
                self.playing = False
                self.paused = False
            self._pause_event.set()

    # ---------- Recording (Multithreaded, with Overdub Support) ----------

    def press_rec(self):
        if not self._require_pyaudio("recording"):
            return

        stopping = False
        busy = False
        with self._state_lock:
            if self.recording:
                self._stop_event.set()
                stopping = True
            elif self.playing or self.bouncing:
                busy = True

        if stopping:
            self._set_status("Stopping recording...")
            return
        if busy:
            self._show_info(
                "Mixer Busy",
                "Please stop playback or wait for bounce to finish before recording.",
            )
            return

        armed_indices = [idx for idx, ch in enumerate(self.channel_states) if ch.snapshot().rec_armed]
        if not armed_indices:
            self._show_info(
                "No Channel Armed",
                "Please arm at least one channel by clicking its '● Rec' pad before recording.",
            )
            return

        raw_name = self.nameBox.text().strip()
        if raw_name:
            base_name = sanitize_filename_stem(raw_name)
            if not base_name:
                self._show_error(
                    "Invalid Recording Name",
                    "Please enter a valid filename (avoid slashes or special path characters).",
                )
                return
        else:
            base_name = f"recording_{time.strftime('%Y%m%d_%H%M%S')}"

        with self._state_lock:
            if self.playing or self.recording or self.bouncing:
                return
            self.recording = True
            self._transport_gen += 1
            session_gen = self._transport_gen
            self._stop_event.clear()
            t = threading.Thread(
                target=self._rec_worker,
                args=(
                    armed_indices,
                    base_name,
                    self.rec_bitdepth,
                    self.rec_sample_format,
                    session_gen,
                ),
                name="MixerRecThread",
                # Async closeEvent waits up to 20s for recording finalization; daemon avoids
                # hanging process exit if audio/disk I/O wedges past the shutdown deadline.
                daemon=True,
            )
            self._active_thread = t

        for ch in self.channel_states:
            ch.reset_effects()
        if hasattr(self, "_master_limiter"):
            self._master_limiter.reset()

        self._set_status("Recording 00:00")
        self._ui_call(self._set_rec_lit, True)
        t.start()

    def _rec_worker(
        self, armed_indices, base_name, rec_bitdepth=16, rec_sample_format="pcm", session_gen=None
    ):
        pa = None
        in_stream = None
        out_stream = None
        overdub_monitor = None
        wav_handles = [None] * 4
        readers = [None] * 4
        recorder = None
        input_overflows = 0
        monitor_underruns = 0

        try:
            session_buffer = int(self.buffer)
            rec_sfmt = "float" if rec_sample_format == "float" else "pcm"
            rec_bd = 32 if rec_sfmt == "float" else (24 if int(rec_bitdepth) == 24 else 16)
            rec_tag = "32f" if rec_sfmt == "float" else f"{rec_bd}-bit"
            print(f"Recording started ({rec_tag}) on channel(s): {[i + 1 for i in armed_indices]}")
            session_rate = self.rate
            pa = pyaudio.PyAudio()
            in_stream, session_rate, cap_fmt, in_frame_bytes = self._open_input_stream(
                pa, session_rate, rec_bd, rec_sfmt, frames_per_buffer=session_buffer
            )
            recorder = StreamingWavRecorder(
                BASE_DIR, session_rate, cap_fmt, rec_bd, rec_sfmt
            )

            monitor_lost = False
            last_ui_update = 0.0
            try:
                wav_handles, _od_rate = open_channel_handles(
                    self.channel_states, skip_indices=armed_indices, default_rate=session_rate
                )
            except Exception as open_exc:
                print(f"Overdub backing track unavailable, recording without playback: {open_exc}")
                wav_handles = [None] * 4
                monitor_lost = True
                self._set_status("Monitoring unavailable — recording continues")
                last_ui_update = time.monotonic()

            has_overdub = any(wf is not None for wf in wav_handles)

            overdub_out_fmt = "pcm"
            overdub_rate = session_rate
            if has_overdub:
                out_stream, overdub_out_fmt, overdub_rate, last_od_exc = open_overdub_output_stream(
                    pa,
                    session_rate,
                    frames_per_buffer=session_buffer,
                    device_index=self._resolve_device_index(pa, "output"),
                    pa_module=pyaudio,
                )
                if out_stream is None:
                    print(f"Overdub monitor unavailable, recording without playback: {last_od_exc}")
                else:
                    try:
                        readers = build_channel_readers(wav_handles, overdub_rate)
                    except Exception as rdr_exc:
                        print(f"Overdub reader setup failed, recording without playback: {rdr_exc}")
                        try:
                            out_stream.stop_stream()
                            out_stream.close()
                        except Exception:
                            pass
                        out_stream = None
                        monitor_lost = True
                        self._set_status("Monitoring unavailable — recording continues")
                        last_ui_update = time.monotonic()
                    else:
                        def _on_monitor_lost(_exc):
                            nonlocal monitor_lost, last_ui_update
                            monitor_lost = True
                            self._set_status("Monitoring unavailable — recording continues")
                            last_ui_update = time.monotonic()

                        def _get_active_limiter():
                            return (
                                self._master_limiter
                                if self._get_master_limiter_enabled()
                                and hasattr(self, "_master_limiter")
                                else None
                            )

                        overdub_monitor = OverdubMonitor(
                            readers=readers,
                            out_stream=out_stream,
                            out_fmt=overdub_out_fmt,
                            overdub_rate=overdub_rate,
                            buffer_size=session_buffer,
                            channel_states=self.channel_states,
                            armed_indices=armed_indices,
                            get_master_volume=self._get_master_volume,
                            get_master_limiter=_get_active_limiter,
                            on_monitor_lost=_on_monitor_lost,
                        )
                        # Ownership of out_stream transferred to OverdubMonitor
                        out_stream = None

            frames_recorded = 0
            od_frames_scheduled = 0

            with self._rec_wave_lock:
                self._rec_wave_armed = list(armed_indices)
                self._rec_wave_peaks = []
                self._rec_wave_stride = 1
                self._rec_wave_accum = 0.0
                self._rec_wave_count = 0
                self._rec_wave_elapsed = 0.0
                self._rec_wave_active = True

            while not self._stop_event.is_set():
                try:
                    raw_in = in_stream.read(session_buffer, exception_on_overflow=True)
                except OSError as read_exc:
                    if is_input_overflow_error(read_exc, pyaudio):
                        input_overflows += 1
                        print(
                            f"Warning: microphone input overflow detected "
                            f"(count={input_overflows}): {read_exc}"
                        )
                        elapsed = int(frames_recorded / float(session_rate))
                        drop_lbl = "input drop" if input_overflows == 1 else "input drops"
                        self._set_status(
                            f"Recording {format_timecode(elapsed)} ({input_overflows} {drop_lbl})"
                        )
                        last_ui_update = time.monotonic()
                        if self._stop_event.is_set():
                            break
                        raw_in = in_stream.read(session_buffer, exception_on_overflow=False)
                    else:
                        raise

                recorder.write(raw_in)
                captured_frames = len(raw_in) // in_frame_bytes
                frames_recorded += captured_frames
                in_vu, in_pk = compute_input_meters(raw_in, cap_fmt)

                if overdub_monitor is not None and overdub_monitor.active and captured_frames > 0:
                    if overdub_rate == session_rate:
                        od_block = captured_frames
                    else:
                        target_od = int(round(frames_recorded * overdub_rate / float(session_rate)))
                        od_block = max(0, target_od - od_frames_scheduled)
                    if od_block > 0:
                        overdub_monitor.submit(od_block)
                        od_frames_scheduled += od_block

                if overdub_monitor is not None:
                    chunk_levels, master_levels, chunk_true_peaks, master_true_peaks = (
                        overdub_monitor.get_meters()
                    )
                else:
                    chunk_levels = [0.0, 0.0, 0.0, 0.0]
                    master_levels = [0.0, 0.0]
                    chunk_true_peaks = [0.0, 0.0, 0.0, 0.0]
                    master_true_peaks = [0.0, 0.0]

                for idx in armed_indices:
                    chunk_levels[idx] = in_vu
                    chunk_true_peaks[idx] = in_pk
                self._set_meter_peaks(
                    chunk_levels, master_levels, chunk_true_peaks, master_true_peaks
                )

                with self._rec_wave_lock:
                    # Uniform stride accumulation keeps live waveform linearly aligned with ruler
                    if in_pk > self._rec_wave_accum:
                        self._rec_wave_accum = in_pk
                    self._rec_wave_count += 1
                    if self._rec_wave_count >= self._rec_wave_stride:
                        self._rec_wave_peaks.append(self._rec_wave_accum)
                        self._rec_wave_accum = 0.0
                        self._rec_wave_count = 0
                        if len(self._rec_wave_peaks) >= 1200:
                            n_p = len(self._rec_wave_peaks)
                            compacted = [
                                max(self._rec_wave_peaks[k], self._rec_wave_peaks[k + 1])
                                for k in range(0, n_p - 1, 2)
                            ]
                            if n_p % 2 == 1:
                                self._rec_wave_accum = self._rec_wave_peaks[-1]
                                self._rec_wave_count = self._rec_wave_stride
                            self._rec_wave_peaks = compacted
                            self._rec_wave_stride *= 2
                    self._rec_wave_elapsed = frames_recorded / float(session_rate)

                now = time.monotonic()
                if now - last_ui_update >= 0.25:
                    elapsed = int(frames_recorded / float(session_rate))
                    is_mon_lost = monitor_lost or (
                        overdub_monitor is not None and overdub_monitor.monitor_lost
                    )
                    tags = []
                    if is_mon_lost:
                        tags.append("monitor off")
                    if input_overflows > 0:
                        drop_lbl = "input drop" if input_overflows == 1 else "input drops"
                        tags.append(f"{input_overflows} {drop_lbl}")
                    suffix = f" ({', '.join(tags)})" if tags else ""
                    self._set_status(f"Recording {format_timecode(elapsed)}{suffix}")
                    last_ui_update = now

            if overdub_monitor is not None:
                overdub_monitor.close()
                monitor_underruns = overdub_monitor.underruns
                overdub_monitor = None

            self._last_rec_overflows = input_overflows
            self._last_monitor_underruns = monitor_underruns

            if frames_recorded == 0:
                if recorder is not None:
                    recorder.abort()
                    recorder = None
                self._set_status("Recording cancelled")
            else:
                self._set_status("Saving recording...")
                out_targets = unique_recording_paths(BASE_DIR, base_name, armed_indices)
                out_paths = [out_path for _filename, out_path in out_targets]
                written = recorder.finish(out_paths)
                recorder = None
                if written == 0:
                    self._set_status("Recording cancelled")
                else:
                    saved_files = []
                    for idx, (filename, out_path) in zip(armed_indices, out_targets):
                        self.channel_states[idx].set_filepath(out_path)
                        well = self._ch_widgets[idx]["file_well"]
                        self._ui_call(well.set_file_text, filename)
                        self._ui_call(well.file_btn.setToolTip, out_path)
                        self._ui_call(
                            well.set_meta_text, format_audio_meta(session_rate, rec_bd, 1, rec_sfmt)
                        )
                        saved_files.append(filename)
                        print(f"Saved recording ({rec_tag}) to {out_path}")

                    with self._rec_wave_lock:
                        self._rec_wave_active = False
                    self._ui_call(self.timeline.update_live_recording, False)
                    self._update_session_duration()
                    for idx in armed_indices:
                        path = self.channel_states[idx].get_filepath()
                        if path:
                            self._load_channel_waveform_async(idx, path)
                    if hasattr(self, "_undo_stack"):
                        self._ui_call(self._undo_stack.mark_dirty)
                    drop_note = ""
                    if input_overflows > 0:
                        drop_lbl = "input drop" if input_overflows == 1 else "input drops"
                        drop_note = f" ({input_overflows} {drop_lbl} detected)"
                    self._set_status(f"Saved: {', '.join(saved_files)}{drop_note}")

        except Exception as exc:
            recovery_path = None
            if recorder is not None:
                try:
                    recovery_path = recorder.abort()
                except Exception:
                    recovery_path = getattr(recorder, "recovery_path", None)
                recorder = None
            print(f"Recording error: {exc}")
            if recovery_path and os.path.exists(recovery_path):
                print(f"Preserved recording for recovery: {recovery_path}")
                self._set_status("Recording interrupted — audio preserved")
                self._ui_call(
                    self._show_recording_recovery_dialog,
                    recovery_path,
                    str(exc),
                )
            else:
                self._set_status("Recording error")
                self._ui_call(
                    self._show_error,
                    "Recording Error",
                    f"An error occurred while recording:\n{exc}",
                )
        finally:
            if overdub_monitor is not None:
                try:
                    overdub_monitor.close()
                    monitor_underruns = overdub_monitor.underruns
                except Exception:
                    pass
                overdub_monitor = None
            self._last_rec_overflows = input_overflows
            self._last_monitor_underruns = monitor_underruns
            if recorder is not None:
                try:
                    recorder.abort()
                except Exception:
                    pass
            with self._rec_wave_lock:
                self._rec_wave_active = False
            self._ui_call(self.timeline.update_live_recording, False)
            self._reset_meter_peaks()
            for wf in wav_handles:
                if wf is not None:
                    try:
                        wf.close()
                    except Exception:
                        pass
            if in_stream is not None:
                try:
                    in_stream.stop_stream()
                    in_stream.close()
                except Exception:
                    pass
            if out_stream is not None:
                try:
                    out_stream.stop_stream()
                    out_stream.close()
                except Exception:
                    pass
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass
            with self._state_lock:
                is_current = session_gen is None or session_gen == self._transport_gen
                if is_current:
                    self._ui_call(self._set_rec_lit, False)
                self.recording = False

    # Backward-compatible alias
    rec = press_rec

    # ---------- Stop ----------

    def stop(self):
        with self._state_lock:
            active = self.playing or self.recording or self.bouncing
            self.paused = False
        if active:
            self._stop_event.set()
            self._pause_event.set()
            self._reset_meter_peaks()
            self._ui_call(self._set_pause_lit, False)
            print("Stopped")
            self._set_status("Stopping...")
        with self._seek_lock:
            self._playhead_sec = 0.0
            self._pending_seek_sec = None
        self._ui_call(self.timeline.set_position, 0.0)

    # ---------- Offline Bounce / Export (Multithreaded) ----------

    def bounce(self):
        loaded = [ch.get_filepath() for ch in self.channel_states if ch.get_filepath()]
        if not loaded:
            self._show_info("No Audio Loaded", "Load at least one .wav file before bouncing.")
            return

        if self._is_busy():
            self._show_info("Mixer Busy", "Please stop playback/recording before bouncing.")
            return

        raw_name = self.nameBox.text().strip()
        if raw_name:
            stem = sanitize_filename_stem(raw_name)
            if not stem:
                self._show_error(
                    "Invalid Mix Name",
                    "Please enter a valid filename (avoid slashes or special path characters).",
                )
                return
            out_path = os.path.join(BASE_DIR, f"{stem}.wav")
            if os.path.exists(out_path):
                reply = QMessageBox.question(
                    self.root,
                    "Overwrite File?",
                    f"'{os.path.basename(out_path)}' already exists.\nDo you want to overwrite it?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
        else:
            out_path, _ = QFileDialog.getSaveFileName(
                self.root,
                "Save Bounced Mix",
                os.path.join(BASE_DIR, "bounced_mix.wav"),
                "WAV files (*.wav)",
            )
            if not out_path:
                return
            if not out_path.lower().endswith(".wav"):
                out_path += ".wav"

        if self._closing:
            return

        # Prevent overwriting any currently loaded channel WAV (would truncate source before reading)
        loaded_now = [ch.get_filepath() for ch in self.channel_states if ch.get_filepath()]
        if not loaded_now:
            self._show_info("No Audio Loaded", "Load at least one .wav file before bouncing.")
            return
        out_real = os.path.realpath(out_path)
        if (
            os.path.realpath(os.path.dirname(os.path.abspath(out_path)) or ".")
            == os.path.realpath(BASE_DIR)
            and is_reserved_recovery_filename(out_path)
        ):
            self._show_error(
                "Invalid Bounce Destination",
                f"Cannot use the reserved '{RECOVERY_PREFIX}' recovery filename prefix in this folder.\n"
                "Choose a different output filename.",
            )
            return
        for lp in loaded_now:
            if os.path.realpath(lp) == out_real:
                self._show_error(
                    "Invalid Bounce Destination",
                    "Cannot overwrite a WAV file that is currently loaded in a channel.\n"
                    "Choose a different output filename.",
                )
                return

        busy_now = False
        with self._state_lock:
            if self.playing or self.recording or self.bouncing:
                busy_now = True
            else:
                self.bouncing = True
                self._stop_event.clear()

        if busy_now:
            self._show_info("Mixer Busy", "Please stop playback/recording before bouncing.")
            return

        self._set_status("Bouncing... 0%")
        self._ui_call(self._set_bounce_progress, 0.0, "Bouncing... 0%", "#48d18a")
        t = threading.Thread(
            target=self._bounce_worker,
            args=(out_path, self.bounce_bitdepth, self.bounce_dither, self.bounce_sample_format),
            name="MixerBounceThread",
            daemon=True,
        )
        with self._state_lock:
            self._active_thread = t
        t.start()

    def _bounce_worker(
        self, out_path, bounce_bit_depth=None, bounce_dither=None, bounce_sample_format=None
    ):
        sample_format = (
            bounce_sample_format
            if bounce_sample_format in ("pcm", "float")
            else getattr(self, "bounce_sample_format", "pcm")
        )
        if sample_format == "float":
            bit_depth = 32
        else:
            bit_depth = int(
                bounce_bit_depth
                if bounce_bit_depth is not None
                else getattr(self, "bounce_bitdepth", self.bitdepth)
            )
            if bit_depth not in (16, 24, 32):
                bit_depth = 16
        use_dither = (
            sample_format == "pcm"
            and bool(
                bounce_dither
                if bounce_dither is not None
                else getattr(self, "bounce_dither", bit_depth == 16)
            )
            and (bit_depth < 32)
        )

        try:
            limiter_on = self._get_master_limiter_enabled() and hasattr(self, "_master_limiter")
            active_limiter = self._master_limiter if limiter_on else None
            if sample_format == "float":
                dither_tag = (
                    "32-bit IEEE Float (Limited)" if limiter_on else "32-bit IEEE Float (Unclipped)"
                )
            else:
                dither_tag = "TPDF Dither" if use_dither else "No Dither"
                if limiter_on:
                    dither_tag += " · Limiter"
            print(f"Bouncing {bit_depth}-bit ({dither_tag}) audio to {out_path}...")

            def _progress_cb(frac, pct):
                self._set_status(f"Bouncing... {pct}%")
                self._ui_call(
                    self._set_bounce_progress,
                    frac,
                    f"Bouncing... {pct}%",
                    "#48d18a",
                )

            result = render_offline_bounce(
                self.channel_states,
                out_path,
                master_gain=self._get_master_volume(),
                bit_depth=bit_depth,
                sample_format=sample_format,
                use_dither=use_dither,
                master_limiter=active_limiter,
                default_rate=self.rate,
                stop_event=self._stop_event,
                on_progress=_progress_cb,
            )

            if result["cancelled"]:
                print("Bounce cancelled")
                self._ui_call(self._set_bounce_progress, 0.0, "Bounce cancelled", "#f5c542")
                self._set_status("Bounce cancelled")
            else:
                depth_label = "32f" if sample_format == "float" else f"{bit_depth}-bit"
                meta_txt = (
                    f"{format_audio_meta(result['session_rate'], bit_depth, 2, sample_format)}"
                    f" · {dither_tag}"
                )
                print(f"Bounce completed successfully ({meta_txt})")
                self._ui_call(
                    self._set_bounce_progress, 1.0, f"Bounce complete ({depth_label})", "#7ef2b8"
                )
                self._set_status(f"Bounced ({depth_label}): {os.path.basename(out_path)}")
                self._ui_call(
                    self._show_info,
                    "Bounce Complete",
                    f"Mix successfully exported to:\n{out_path}\n\nFormat: {meta_txt}",
                )

        except Exception as exc:
            print(f"Bounce error: {exc}")
            self._ui_call(self._set_bounce_progress, 0.0, "Bounce failed", "#fc8181")
            self._set_status("Bounce error")
            self._ui_call(self._show_error, "Bounce Error", f"Could not export mix:\n{exc}")
        finally:
            self._reset_meter_peaks()
            with self._state_lock:
                self.bouncing = False

    # ---------- Recording Recovery & Graceful Async Shutdown ----------

    def _show_recording_recovery_dialog(self, recovery_path, reason=None, from_startup=False):
        """Show a user-facing dialog when an interrupted recording has been preserved."""
        if self._closing or not recovery_path or not os.path.exists(recovery_path):
            return
        fname = os.path.basename(recovery_path)
        folder = os.path.dirname(os.path.abspath(recovery_path))
        box = QMessageBox(self.root)
        box.setIcon(QMessageBox.Icon.Warning)
        if from_startup:
            box.setWindowTitle("Recovered Recording Found")
            box.setText("An interrupted recording from a previous session was preserved.")
            box.setInformativeText(
                f"File: {fname}\nLocation: {folder}\n\n"
                "Choose 'Save Recording…' to move it to a permanent location, "
                "'Open Folder' to view it in Finder, or 'Close' to keep it where it is."
            )
        else:
            box.setWindowTitle("Recording Interrupted")
            detail = f"Reason: {reason}\n\n" if reason else ""
            box.setText("Recording stopped unexpectedly, but your captured audio was preserved.")
            box.setInformativeText(
                f"{detail}Recovered file: {fname}\nLocation: {folder}"
            )

        save_btn = box.addButton("Save Recording…", QMessageBox.ButtonRole.AcceptRole)
        open_btn = box.addButton("Open Folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton("Close", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(save_btn)
        box.exec()

        clicked = box.clickedButton()
        if clicked is save_btn:
            default_dest = default_recovered_save_path(recovery_path, BASE_DIR)
            dest, _ = QFileDialog.getSaveFileName(
                self.root,
                "Save Recovered Recording",
                default_dest,
                "WAV Audio (*.wav)",
            )
            if dest:
                if not dest.lower().endswith(".wav"):
                    dest += ".wav"
                try:
                    res = recover_recording_to_path(recovery_path, dest, return_details=True)
                    repaired = res["repaired"]
                    rec_frames = res["frames"]
                    archive_warn = res["archive_warning"]
                    self._set_status(f"Recovered recording saved: {os.path.basename(dest)}")
                    if archive_warn:
                        QMessageBox.warning(
                            self.root,
                            "Recording Saved (Archive Warning)",
                            f"Recording saved successfully to:\n{dest}\n\n"
                            f"The original interrupted recording could not be archived "
                            f"({archive_warn}).\nIt remains at:\n{recovery_path}",
                        )
                    else:
                        extra = (
                            f"\n\nReconstructed header ({rec_frames} frames); original interrupted file "
                            f"archived in {os.path.join(folder, 'Recovery Archive')}."
                            if repaired
                            else ""
                        )
                        self._show_info(
                            "Recording Recovered",
                            f"Recovered audio saved to:\n{dest}{extra}",
                        )
                except Exception as exc:
                    self._show_error(
                        "Recovery Save Error",
                        f"Could not save recovered recording:\n{exc}\n\n"
                        f"Original file remains at:\n{recovery_path}",
                    )
        elif clicked is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _check_pending_recoveries(self):
        """Detect unrecovered recordings left on disk from an earlier crash/interruption."""
        if self._closing or self._is_busy():
            return
        recovered = find_recoverable_recordings(BASE_DIR)
        if recovered:
            self._show_recording_recovery_dialog(recovered[0], from_startup=True)

    def _begin_async_close_if_recording(self):
        """Defer window close asynchronously while a recording finishes saving to disk."""
        with self._state_lock:
            t = self._active_thread
            is_rec = self.recording
        if not (is_rec and t is not None and t.is_alive()):
            return False

        if self._awaiting_rec_shutdown:
            return True

        self._awaiting_rec_shutdown = True
        self._stop_event.set()
        self._pause_event.set()
        self._set_status("Saving recording before exit…")

        dlg = QProgressDialog("Saving recording before closing…", None, 0, 0, self.root)
        dlg.setWindowTitle("Saving Recording")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setCancelButton(None)
        dlg.setMinimumDuration(0)
        dlg.show()
        self._shutdown_progress_dlg = dlg

        deadline = time.monotonic() + 20.0
        timer = QTimer(self.root)
        timer.setInterval(50)

        def _poll_recording_exit():
            if not t.is_alive() or time.monotonic() >= deadline:
                timer.stop()
                if self._shutdown_progress_dlg is not None:
                    self._shutdown_progress_dlg.close()
                    self._shutdown_progress_dlg = None
                self._shutdown_poll_timer = None
                self._awaiting_rec_shutdown = False
                self.root._close_handled = True
                # Already waited asynchronously up to 20s; never block the GUI thread again.
                self._shutdown_resources(skip_blocking_join=True)
                self.root.close()

        timer.timeout.connect(_poll_recording_exit)
        self._shutdown_poll_timer = timer
        timer.start()
        return True

    def _shutdown_resources(self, skip_blocking_join=False):
        if self._closing:
            return
        self._closing = True
        if self._shutdown_poll_timer is not None:
            self._shutdown_poll_timer.stop()
            self._shutdown_poll_timer = None
        if self._shutdown_progress_dlg is not None:
            self._shutdown_progress_dlg.close()
            self._shutdown_progress_dlg = None
        self._set_name_focus_filter(False)
        if hasattr(self, "_autosave_timer") and self._autosave_timer is not None:
            self._autosave_timer.stop()
        self._meter_timer.stop()
        self._ui_bridge.shutdown()
        self._stop_event.set()
        self._pause_event.set()

        for popup in list(self._effect_windows.values()):
            try:
                popup.close()
            except Exception:
                pass
        self._effect_windows.clear()

        if not skip_blocking_join:
            with self._state_lock:
                t = self._active_thread
            if t is not None and t.is_alive():
                t.join(timeout=1.5)

    def on_close(self):
        if self._begin_async_close_if_recording():
            return
        if not self._confirm_unsaved_changes():
            return
        self.root._close_handled = True
        self._shutdown_resources()
        self.root.close()


def Main():
    Window()
    return 0


if __name__ == "__main__":
    Main()
