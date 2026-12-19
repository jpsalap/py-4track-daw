"""PySide6 dialogs for Mini-DAW v2.3 project management (Missing Audio File Recovery)."""
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from project.serializer import search_folder_for_missing


class MissingAudioDialog(QDialog):
    """Interactive dialog allowing users to locate or folder-search missing project audio files."""

    def __init__(self, missing_refs, default_dir="", parent=None):
        super().__init__(parent)
        self._missing_refs = list(missing_refs)
        self._default_dir = default_dir or os.path.expanduser("~")
        self._relinked = {}  # {track_index: resolved_abs_path}
        self._status_labels = {}

        self.setWindowTitle("Missing Audio Files")
        self.setMinimumWidth(560)
        self.setModal(True)

        self.setStyleSheet(
            """
            QDialog {
                background-color: #1b2d3e;
                color: #f0f6fc;
            }
            QLabel.hdr {
                color: #ffd166;
                font-size: 13px;
                font-weight: 700;
            }
            QLabel.sub {
                color: #b7cde0;
                font-size: 11px;
            }
            QFrame.rowCard {
                background-color: #14222f;
                border: 1px solid #35526d;
                border-radius: 5px;
            }
            QPushButton {
                background-color: #24405a;
                color: #f0f6fc;
                border: 1px solid #486b8a;
                border-radius: 4px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #2d5375;
            }
            QPushButton#primaryBtn {
                background-color: #245994;
                border: 1px solid #63b3ed;
                font-weight: 700;
            }
            QPushButton#primaryBtn:hover {
                background-color: #2d6cb3;
            }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        hdr = QLabel("Some audio files referenced by this project could not be found.", self)
        hdr.setProperty("class", "hdr")
        hdr.setWordWrap(True)
        root.addWidget(hdr)

        sub = QLabel(
            "Locate individual .wav files, search a folder to auto-match by filename, "
            "or continue opening the project with missing tracks left empty.",
            self,
        )
        sub.setProperty("class", "sub")
        sub.setWordWrap(True)
        root.addWidget(sub)

        for ref in self._missing_refs:
            card = QFrame(self)
            card.setProperty("class", "rowCard")
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 8, 10, 8)
            row.setSpacing(8)

            info_col = QVBoxLayout()
            info_col.setSpacing(2)
            t_lbl = QLabel(f"Channel {ref.track_index + 1} · {ref.track_name}", card)
            t_lbl.setStyleSheet("font-weight: 700; color: #f0f6fc; font-size: 11px;")
            expected_name = os.path.basename((ref.expected_source or "").replace("/", os.sep)) or ref.expected_source
            st_lbl = QLabel(f"Missing: {expected_name}", card)
            st_lbl.setStyleSheet("color: #fc8181; font-size: 10px;")
            st_lbl.setToolTip(ref.expected_source or ref.fallback_abs or "")
            info_col.addWidget(t_lbl)
            info_col.addWidget(st_lbl)
            row.addLayout(info_col, 1)

            loc_btn = QPushButton("Locate…", card)
            loc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            loc_btn.clicked.connect(lambda _c=False, r=ref: self._locate_one(r))
            row.addWidget(loc_btn)

            self._status_labels[ref.track_index] = st_lbl
            root.addWidget(card)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        search_btn = QPushButton("Search Folder…", self)
        search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        search_btn.clicked.connect(self._search_folder)
        btn_row.addWidget(search_btn)

        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel Open", self)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        ok_btn = QPushButton("Continue", self)
        ok_btn.setObjectName("primaryBtn")
        ok_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(ok_btn)

        root.addLayout(btn_row)

    def relinked_paths(self):
        return dict(self._relinked)

    def _mark_found(self, track_index, path):
        self._relinked[track_index] = path
        lbl = self._status_labels.get(track_index)
        if lbl is not None:
            lbl.setText(f"Relinked: {os.path.basename(path)}")
            lbl.setStyleSheet("color: #7ef2b8; font-size: 10px;")
            lbl.setToolTip(path)

    def _locate_one(self, ref):
        filepath, _ = QFileDialog.getOpenFileName(
            self,
            f"Locate Audio for Channel {ref.track_index + 1} ({ref.track_name})",
            self._default_dir,
            "WAV files (*.wav);;All files (*.*)",
        )
        if filepath and os.path.isfile(filepath):
            self._default_dir = os.path.dirname(filepath)
            self._mark_found(ref.track_index, filepath)

    def _search_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Folder to Search for Missing Audio",
            self._default_dir,
        )
        if not folder:
            return
        self._default_dir = folder
        unresolved = [r for r in self._missing_refs if r.track_index not in self._relinked]
        matches = search_folder_for_missing(unresolved, folder)
        for t_idx, path in matches.items():
            self._mark_found(t_idx, path)
