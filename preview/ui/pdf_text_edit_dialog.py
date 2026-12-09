"""Dialog for editing existing PDF text content while preserving style and colors by default."""

from typing import Dict, Any, Tuple
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QDoubleSpinBox,
    QPushButton, QColorDialog, QFrame
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor


class PdfTextEditDialog(QDialog):
    """Modal dialog pre-populated with the clicked PDF span's text, font style, and colors."""

    def __init__(self, span_info: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Edit PDF Text")
        self.setMinimumWidth(400)
        self._span = dict(span_info)

        orig_color = tuple(span_info.get("color", (0, 0, 0)))
        orig_bg = tuple(span_info.get("bg_color", (255, 255, 255)))
        self._orig_size = float(span_info.get("size", 12.0))
        self._orig_bold = bool(span_info.get("is_bold", False))
        self._orig_italic = bool(span_info.get("is_italic", False))
        self._orig_color = QColor(*orig_color)
        self._orig_bg = QColor(*orig_bg)

        self._text_color = QColor(self._orig_color)
        self._bg_color = QColor(self._orig_bg)

        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        font_label = self._span.get("font", "Helvetica")
        info_lbl = QLabel(
            f"Detected style: <b>{font_label}</b> · {self._orig_size:.1f} pt"
            + (" · Bold" if self._orig_bold else "")
            + (" · Italic" if self._orig_italic else "")
        )
        info_lbl.setStyleSheet("font-size: 11px; color: #98989d;")
        layout.addWidget(info_lbl)

        self.text_input = QLineEdit(self._span.get("text", ""))
        self.text_input.selectAll()
        layout.addWidget(self.text_input)

        # Style controls (pre-filled with detected style & colors by default)
        style_frame = QFrame()
        style_lay = QHBoxLayout(style_frame)
        style_lay.setContentsMargins(0, 0, 0, 0)
        style_lay.setSpacing(8)

        style_lay.addWidget(QLabel("Size:"))
        self.size_spin = QDoubleSpinBox()
        self.size_spin.setRange(4.0, 144.0)
        self.size_spin.setDecimals(1)
        self.size_spin.setValue(self._orig_size)
        style_lay.addWidget(self.size_spin)

        self.bold_btn = QPushButton("B")
        self.bold_btn.setCheckable(True)
        self.bold_btn.setChecked(self._orig_bold)
        self.bold_btn.setFixedWidth(30)
        self.bold_btn.setStyleSheet("font-weight: 700;")
        style_lay.addWidget(self.bold_btn)

        self.italic_btn = QPushButton("I")
        self.italic_btn.setCheckable(True)
        self.italic_btn.setChecked(self._orig_italic)
        self.italic_btn.setFixedWidth(30)
        self.italic_btn.setStyleSheet("font-style: italic;")
        style_lay.addWidget(self.italic_btn)

        style_lay.addWidget(QLabel("Text:"))
        self.text_color_btn = QPushButton()
        self.text_color_btn.setFixedSize(26, 24)
        self.text_color_btn.setToolTip("Text Color")
        self.text_color_btn.clicked.connect(self._pick_text_color)
        style_lay.addWidget(self.text_color_btn)

        style_lay.addWidget(QLabel("Bg:"))
        self.bg_color_btn = QPushButton()
        self.bg_color_btn.setFixedSize(26, 24)
        self.bg_color_btn.setToolTip("Background Fill Color")
        self.bg_color_btn.clicked.connect(self._pick_bg_color)
        style_lay.addWidget(self.bg_color_btn)

        style_lay.addStretch()
        layout.addWidget(style_frame)

        self._sync_color_buttons()

        # Action buttons
        btn_row = QHBoxLayout()
        reset_btn = QPushButton("Reset Style")
        reset_btn.clicked.connect(self._reset_style)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        apply_btn = QPushButton("Apply")
        apply_btn.setDefault(True)
        apply_btn.clicked.connect(self.accept)
        btn_row.addWidget(apply_btn)

        layout.addLayout(btn_row)
        self.text_input.setFocus()

    def _sync_color_buttons(self):
        self.text_color_btn.setStyleSheet(
            f"background-color: {self._text_color.name()}; border: 1px solid #666; border-radius: 4px;"
        )
        self.bg_color_btn.setStyleSheet(
            f"background-color: {self._bg_color.name()}; border: 1px solid #666; border-radius: 4px;"
        )

    def _pick_text_color(self):
        c = QColorDialog.getColor(self._text_color, self, "Select Text Color")
        if c.isValid():
            self._text_color = c
            self._sync_color_buttons()

    def _pick_bg_color(self):
        c = QColorDialog.getColor(self._bg_color, self, "Select Background Color")
        if c.isValid():
            self._bg_color = c
            self._sync_color_buttons()

    def _reset_style(self):
        self.size_spin.setValue(self._orig_size)
        self.bold_btn.setChecked(self._orig_bold)
        self.italic_btn.setChecked(self._orig_italic)
        self._text_color = QColor(self._orig_color)
        self._bg_color = QColor(self._orig_bg)
        self._sync_color_buttons()

    def get_result(self) -> Dict[str, Any]:
        """Returns the edited text and style/color values."""
        tc = self._text_color
        bc = self._bg_color
        return {
            "text": self.text_input.text(),
            "font_size": float(self.size_spin.value()),
            "is_bold": self.bold_btn.isChecked(),
            "is_italic": self.italic_btn.isChecked(),
            "text_color": (tc.red(), tc.green(), tc.blue()),
            "bg_color": (bc.red(), bc.green(), bc.blue()),
        }
