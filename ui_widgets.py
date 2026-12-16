#!/usr/bin/env python3
"""Macra Downloader's look: colours, icons and the custom-drawn widgets (segment bar, speed graph, cards)."""

import sys
from collections import deque
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QSizePolicy, QSpinBox, QStyle, QStyleOptionButton,
    QToolButton, QVBoxLayout, QWidget,
)

# ----- icons: a small subset of Font Awesome Free Solid (SIL OFL 1.1) in assets/icons.ttf ----------------
GLYPHS = {'plus': 0x2b, 'magnet': 0xf076, 'folder-open': 0xf07c, 'folder': 0xf07b, 'file': 0xf15b,
          'film': 0xf008, 'music': 0xf001, 'file-zipper': 0xf1c6, 'file-image': 0xf1c5, 'file-lines': 0xf15c,
          'box': 0xf466, 'compact-disc': 0xf51f, 'play': 0xf04b, 'pause': 0xf04c, 'xmark': 0xf00d,
          'trash': 0xf1f8, 'rotate-right': 0xf2f9, 'ellipsis-vertical': 0xf142, 'check': 0xf00c, 'triangle-exclamation': 0xf071,
          'clock': 0xf017, 'gauge-high': 0xf625, 'bolt': 0xf0e7, 'broom': 0xf51a, 'clipboard': 0xf328,
          'arrow-down': 0xf063, 'circle-info': 0xf05a, 'globe': 0xf0ac, 'chevron-up': 0xf077,
          'chevron-down': 0xf078}
#: Used when the font file is missing, so every button still says something.
FALLBACK = {'play': '▶', 'pause': '||', 'xmark': '×', 'plus': '+', 'ellipsis-vertical': '⋮',
            'check': '✓', 'rotate-right': '↻', 'arrow-down': '↓'}
_family = None


def icon_font(px):
    global _family
    if _family is None:
        base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
        fid = QFontDatabase.addApplicationFont(str(base / 'assets' / 'icons.ttf'))
        families = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
        _family = families[0] if families else ''
    font = QFont(_family) if _family else QFont()
    font.setPixelSize(px)
    return font


def glyph(name):
    icon_font(12)
    return chr(GLYPHS[name]) if _family else FALLBACK.get(name, '•')


def icon(name, color, px=16, disabled=None):
    result = QIcon()
    for mode, c in ((QIcon.Normal, color), (QIcon.Disabled, disabled or color)):
        pm = QPixmap(px * 2, px * 2)            # drawn at double size for sharp high-DPI screens
        pm.setDevicePixelRatio(2)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(icon_font(px - 2))
        p.setPen(QColor(c))
        p.drawText(QRectF(0, 0, px, px), Qt.AlignCenter, glyph(name))
        p.end()
        result.addPixmap(pm, mode)
    return result


_KINDS = (
    ('film', '.mp4 .mkv .webm .avi .mov .m4v .ts'), ('music', '.mp3 .m4a .flac .wav .ogg .opus .aac'),
    ('file-zipper', '.zip .rar .7z .tar .gz .xz .bz2 .zst .tgz'), ('compact-disc', '.iso .img'),
    ('box', '.deb .rpm .exe .msi .apk .appimage .dmg'), ('file-image', '.jpg .jpeg .png .gif .webp .svg .bmp'),
    ('file-lines', '.pdf .doc .docx .odt .xls .xlsx .ods .ppt .pptx .txt .csv .epub'),
)


def kind_icon(name, torrent=False, media=False):
    ext = Path(name or '').suffix.lower()
    for key, exts in _KINDS:
        if ext and ext in exts.split():
            return key
    return 'magnet' if torrent else 'film' if media else 'file'


# ----- colours -----------------------------------------------------------------------------------------
def _rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def luma(h):
    r, g, b = _rgb(h)
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255


def mix(a, b, t):
    """Blend colour a toward colour b by t (0..1)."""
    return '#%02x%02x%02x' % tuple(round(x + (y - x) * t) for x, y in zip(_rgb(a), _rgb(b)))


MACRA = dict(bg='#07111a', panel='#0c1a26', base='#050c13', fg='#dcebf3', muted='#86a0b0', border='#1b3a4c',
             button='#0f2230', hover='#143243', accent='#22d3ee', accent_fg='#03131a', accent_hover='#67e3f5',
             track='#12293a', ok='#34d399', warn='#fbbf24', bad='#fb7185')
LIGHT = dict(bg='#eef3f7', panel='#ffffff', base='#ffffff', fg='#10222e', muted='#536875', border='#c3d1da',
             button='#f5f8fa', hover='#dff1f7', accent='#0e7490', accent_fg='#ffffff', accent_hover='#155e75',
             track='#d9e4ea', ok='#15803d', warn='#a15c00', bad='#be123c')


def desktop_scheme(c):
    """The same roles, taken from the desktop's own (GTK) theme colours."""
    bg, fg = c['theme_bg_color'], c['theme_fg_color']
    if luma(bg) >= 0.4:
        return dict(LIGHT)
    accent = c.get('theme_selected_bg_color', '#3daee9')
    bright = accent if luma(accent) > 0.5 else mix(accent, '#ffffff', 0.45)    # readable on the dark background
    return dict(bg=bg, panel=mix(bg, fg, 0.05), base=c.get('theme_base_color', mix(bg, '#000000', 0.25)), fg=fg,
                muted=mix(fg, bg, 0.35), border=c.get('borders', mix(bg, fg, 0.22)), button=mix(bg, fg, 0.08),
                hover=mix(bg, accent, 0.28), accent=bright, accent_fg='#03131a', accent_hover=mix(bright, '#ffffff', 0.3),
                track=mix(bg, fg, 0.13), ok='#34d399', warn='#fbbf24', bad='#fb7185')


def palette(s):
    p = QPalette()
    for role, key in ((QPalette.Window, 'bg'), (QPalette.WindowText, 'fg'), (QPalette.Base, 'base'),
                      (QPalette.AlternateBase, 'panel'), (QPalette.Text, 'fg'), (QPalette.Button, 'button'),
                      (QPalette.ButtonText, 'fg'), (QPalette.Highlight, 'accent'),
                      (QPalette.HighlightedText, 'accent_fg'), (QPalette.ToolTipBase, 'panel'),
                      (QPalette.ToolTipText, 'fg'), (QPalette.PlaceholderText, 'muted'), (QPalette.Link, 'accent')):
        p.setColor(role, QColor(s[key]))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        p.setColor(QPalette.Disabled, role, QColor(s['muted']))
    return p


QSS = """
QWidget {{ color: {fg}; font-family: 'Segoe UI', 'Noto Sans', 'Ubuntu', sans-serif; font-size: 13px; }}
QMainWindow, QDialog, QMessageBox, #root, #list {{ background: {bg}; }}
QScrollArea {{ background: {bg}; border: none; }}
#panel, #card {{ background: {panel}; border: 1px solid {border}; border-radius: 4px; }}
#card:hover {{ border-color: {accent}; }}
#banner {{ background: {hover}; border: 1px solid {accent}; border-radius: 4px; }}
#brand {{ font-family: 'Orbitron', 'Segoe UI', sans-serif; font-size: 15px; font-weight: 600; }}
#speed {{ font-family: 'Orbitron', 'Segoe UI', sans-serif; font-size: 24px; color: {accent}; }}
#name {{ font-size: 14px; font-weight: 600; }}
#muted, #info {{ color: {muted}; }}
QLineEdit, QSpinBox, QComboBox {{ background: {base}; border: 1px solid {border}; border-radius: 3px; padding: 5px 8px;
    selection-background-color: {accent}; selection-color: {accent_fg}; }}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{ border-color: {accent}; }}
QLineEdit#url {{ font-size: 15px; padding: 9px 12px; }}
QComboBox {{ padding-right: 26px; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: none; }}
QSpinBox {{ padding-right: 24px; }}
QSpinBox::up-button, QSpinBox::down-button {{ border: none; background: transparent; width: 22px; }}
QSpinBox::up-arrow, QSpinBox::down-arrow {{ image: none; }}
QComboBox QAbstractItemView {{ background: {panel}; border: 1px solid {border}; selection-background-color: {accent};
    selection-color: {accent_fg}; }}
QPushButton, QToolButton {{ background: {button}; border: 1px solid {border}; border-radius: 3px; padding: 6px 12px; }}
QPushButton:hover, QToolButton:hover {{ background: {hover}; border-color: {accent}; }}
QPushButton:focus, QToolButton:focus {{ border-color: {accent}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {track}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {muted}; background: {bg}; }}
QPushButton#primary {{ background: {accent}; color: {accent_fg}; border-color: {accent}; font-weight: 600; font-size: 14px;
    padding: 9px 20px; }}
QPushButton#primary:hover {{ background: {accent_hover}; }}
QPushButton#primary:focus {{ border-color: {fg}; }}
QPushButton#tab {{ background: transparent; border: none; border-bottom: 1px solid transparent; border-radius: 0;
    color: {muted}; padding: 6px 10px; }}
QPushButton#tab:hover {{ color: {fg}; }}
QPushButton#tab:focus {{ border-bottom-color: {muted}; }}
QPushButton#tab:checked {{ color: {accent}; border-bottom-color: {accent}; }}
QToolButton#act {{ padding: 6px; }}
QMenuBar {{ background: {bg}; border-bottom: 1px solid {border}; }}
QMenuBar::item {{ padding: 5px 9px; background: transparent; }}
QMenuBar::item:selected {{ background: {hover}; }}
QMenu {{ background: {panel}; border: 1px solid {border}; padding: 4px 0; }}
QMenu::item {{ padding: 6px 24px 6px 20px; }}
QMenu::item:selected {{ background: {accent}; color: {accent_fg}; }}
QMenu::item:disabled {{ color: {muted}; }}
QMenu::separator {{ height: 1px; background: {border}; margin: 4px 0; }}
QStatusBar {{ background: {bg}; border-top: 1px solid {border}; color: {muted}; }}
QStatusBar::item {{ border: none; }}
QCheckBox::indicator {{ border: 1px solid {muted}; background: {base}; width: 14px; height: 14px; border-radius: 2px; }}
QCheckBox::indicator:checked {{ background: {accent}; border-color: {accent}; }}
QScrollBar:vertical {{ background: {bg}; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {border}; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {muted}; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background: none; height: 0; }}
QToolTip {{ background: {panel}; color: {fg}; border: 1px solid {border}; }}
"""


# ----- widgets -----------------------------------------------------------------------------------------
def _draw_glyph(widget, name, rect, px, color=None):
    p = QPainter(widget)
    p.setFont(icon_font(px))
    p.setPen(color or widget.palette().color(QPalette.Text))
    p.drawText(QRectF(rect), Qt.AlignCenter, glyph(name))
    p.end()


# A styled Qt control loses its arrows and tick; these draw them with the icon font.
class ComboBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        _draw_glyph(self, 'chevron-down', QRectF(self.width() - 24, 0, 20, self.height()), 9)


class SpinBox(QSpinBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        half = self.height() / 2
        _draw_glyph(self, 'chevron-up', QRectF(self.width() - 22, 3, 18, half - 3), 8)
        _draw_glyph(self, 'chevron-down', QRectF(self.width() - 22, half, 18, half - 3), 8)


class CheckBox(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            box = QStyleOptionButton()
            self.initStyleOption(box)
            rect = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, box, self)
            _draw_glyph(self, 'check', rect, 10, self.palette().color(QPalette.HighlightedText))


class SegmentBar(QWidget):
    """Progress as blocks. With several connections each block is one piece of the file, filling up by itself."""
    BLOCKS = 48

    def __init__(self):
        super().__init__()
        self.setFixedHeight(10)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.fractions = [0.0]          # one entry per piece, 0..1
        self.busy = False               # running, but the size is unknown
        self.color, self.track = '#22d3ee', '#12293a'
        self._step = 0
        self._timer = QTimer(self)
        self._timer.setInterval(90)
        self._timer.timeout.connect(self._advance)

    def set_state(self, fractions, busy, color, track):
        self.fractions, self.color, self.track = fractions or [0.0], color, track
        if busy != self.busy:
            self.busy = busy
            self._timer.start() if busy else self._timer.stop()
        self.update()

    def _advance(self):
        self._step += 1
        if self.isVisible():
            self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setPen(Qt.NoPen)
        pieces = self.fractions
        n = len(pieces) if len(pieces) > 1 and not self.busy else self.BLOCKS
        w, h = self.width(), self.height()
        done = pieces[0] * n
        for i in range(n):
            left, right = round(i * w / n), round((i + 1) * w / n) - 2
            width = max(1, right - left)
            p.fillRect(left, 0, width, h, QColor(self.track))
            if self.busy:
                part = 1.0 if (i - self._step) % n < 8 else 0.0
            elif len(pieces) > 1:
                part = pieces[i]
            else:
                part = min(1.0, max(0.0, done - i))
            if part > 0:
                p.fillRect(QRectF(left, 0, width * min(1.0, part), h), QColor(self.color))
        p.end()


class SpeedGraph(QWidget):
    """The last two minutes of total speed."""
    POINTS = 120

    def __init__(self):
        super().__init__()
        self.setMinimumSize(160, 56)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName('Speed over the last two minutes')
        self.values = deque([0.0] * self.POINTS, maxlen=self.POINTS)
        self.color, self.grid = '#22d3ee', '#1b3a4c'

    def add(self, value):
        self.values.append(max(0.0, value))
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor(self.grid), 1))
        for i in range(0, 5):
            y = round(i * (h - 1) / 4) + 0.5
            p.drawLine(QPointF(0, y), QPointF(w, y))
        top = max(self.values)
        if top > 0:
            p.setRenderHint(QPainter.Antialiasing)
            step = w / (self.POINTS - 1)
            line = [QPointF(i * step, h - 2 - v / top * (h - 6)) for i, v in enumerate(self.values)]
            fill = QColor(self.color)
            fill.setAlpha(38)
            p.setPen(Qt.NoPen)
            p.setBrush(fill)
            p.drawPolygon(QPolygonF([QPointF(0, h)] + line + [QPointF(w, h)]))
            p.setPen(QPen(QColor(self.color), 1.5))
            p.drawPolyline(QPolygonF(line))
        p.end()


class ElidedLabel(QLabel):
    """A one-line label that shortens its text in the middle instead of making the window wider."""

    def __init__(self, text=''):
        super().__init__()
        self._full = ''
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setTextFormat(Qt.PlainText)
        self.setText(text)

    def setText(self, text):
        if text != self._full:
            self._full = text
            self._fit()

    def fullText(self):
        return self._full

    def _fit(self):
        super().setText(self.fontMetrics().elidedText(self._full, Qt.ElideMiddle, max(20, self.width())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class DownloadCard(QFrame):
    """One download: kind icon, name, segment bar, details, and its buttons."""

    def __init__(self, on_action):
        super().__init__()
        self.setObjectName('card')
        self.on_action = on_action
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 10, 10, 10)
        row.setSpacing(12)
        self.kind = QLabel()
        self.kind.setFixedWidth(26)
        self.kind.setAlignment(Qt.AlignCenter)
        row.addWidget(self.kind)

        middle = QVBoxLayout()
        middle.setSpacing(6)
        top = QHBoxLayout()
        self.name = ElidedLabel()
        self.name.setObjectName('name')
        self.percent = QLabel()
        top.addWidget(self.name, 1)
        top.addWidget(self.percent)
        middle.addLayout(top)
        self.bar = SegmentBar()
        middle.addWidget(self.bar)
        self.info = ElidedLabel()
        self.info.setObjectName('info')
        middle.addWidget(self.info)
        row.addLayout(middle, 1)

        self.buttons = {}
        for key in ('toggle', 'open', 'folder', 'more', 'remove'):
            b = QToolButton()
            b.setObjectName('act')
            b.setIconSize(QSize(16, 16))
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self.on_action(k))
            row.addWidget(b)
            self.buttons[key] = b
        self._drawn = {}
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda _pos: self.on_action('more'))

    def mouseDoubleClickEvent(self, _event):
        self.on_action('open')

    def set_button(self, key, glyph_name, tip, scheme, enabled=True, visible=True):
        b = self.buttons[key]
        b.setVisible(visible)
        b.setEnabled(enabled)
        look = (glyph_name, tip, scheme['fg'])
        if self._drawn.get(key) != look:        # icons are only redrawn when they change
            self._drawn[key] = look
            b.setIcon(icon(glyph_name, scheme['fg'], 16, scheme['border']))
            b.setToolTip(tip)
            b.setAccessibleName(tip)

    def set_kind(self, glyph_name, color):
        if self._drawn.get('kind') != (glyph_name, color):
            self._drawn['kind'] = (glyph_name, color)
            self.kind.setPixmap(icon(glyph_name, color, 24).pixmap(24, 24))
