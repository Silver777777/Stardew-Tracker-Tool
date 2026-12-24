from __future__ import annotations

import html
import re
import sys
import threading
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from analytics import (
    AnalyticsOptions,
    FarmAnalyticsSummary,
    analyze_report,
    evaluate_harvest_rng,
    load_economics,
)
from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QAction,
    QBrush,
    QCloseEvent,
    QColor,
    QCursor,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QSystemTrayIcon,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    QMessageBox,
    QSpinBox,
    QCheckBox,
)

from history import (
    CropSnapshotRow,
    HistoryStore,
    PeriodStats,
    SnapshotSummary,
    compute_period_stats,
    compute_snapshot_diff,
    export_crop_rows_csv,
    export_snapshots_csv,
    format_diff_summary,
)
from parser import (
    CropGroup,
    SaveReport,
    find_save_files,
    get_default_save_dirs,
    group_crops,
    parse_with_retry,
)
from watcher import SaveWatcher

ROLE_PROGRESS = Qt.ItemDataRole.UserRole + 1
ROLE_TILES = Qt.ItemDataRole.UserRole + 2
ROLE_CROP_KEY = Qt.ItemDataRole.UserRole + 3
ROLE_LABEL = Qt.ItemDataRole.UserRole + 4
ROLE_SNAPSHOT_ID = Qt.ItemDataRole.UserRole + 5

STYLES_PATH = Path(__file__).resolve().parent / "styles.qss"

# Palette matching styles.qss
COLOR_WHITE = QColor("#f1f5f9")
COLOR_SUBTLE = QColor("#cbd5e1")
COLOR_DIM = QColor("#8b95a5")
COLOR_CYAN = QColor("#56d4dd")
COLOR_GREEN = QColor("#3ddc84")
COLOR_YELLOW = QColor("#facc15")
COLOR_RED = QColor("#f87171")
COLOR_MAGENTA = QColor("#c084fc")
COLOR_GOLD = QColor("#e5b95c")

STATUS_FILTERS = (
    "All",
    "Ready Now",
    "Dry / Unwatered",
    "Wither Risk",
    "Fertilized",
    "Unfertilized",
    "Dead",
)


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def _format_mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return "unknown"


def _progress_data(group: CropGroup) -> Tuple[float, str, str]:
    """Return (ratio, label, status) for the progress delegate."""
    if group.dead:
        return (-1.0, "DEAD", "dead")
    if group.days_left is None or group.days_left == 0 or group.total_days <= 0:
        return (1.0, "100%", "ready")
    ratio = max(0.0, min(1.0, (group.total_days - group.days_left) / group.total_days))
    pct = int(round(ratio * 100))
    return (ratio, f"{pct}%", "growing")


def _format_tile_area(tiles: Tuple[Tuple[int, int], ...]) -> str:
    if not tiles:
        return "-"
    if len(tiles) == 1:
        x, y = tiles[0]
        return f"({x}, {y})"
    if len(tiles) <= 3:
        return ", ".join(f"({x}, {y})" for x, y in tiles)
    xs = [t[0] for t in tiles]
    ys = [t[1] for t in tiles]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    if min_x == max_x and min_y == max_y:
        return f"({min_x}, {min_y})"
    box_area = (max_x - min_x + 1) * (max_y - min_y + 1)
    if box_area > max(25, len(tiles) * 4):
        return f"X:{min_x}–{max_x}, Y:{min_y}–{max_y} (scattered)"
    return f"X:{min_x}–{max_x}, Y:{min_y}–{max_y}"


def _notes_plain_and_color(group: CropGroup) -> Tuple[str, QColor]:
    parts: List[str] = []
    if group.regrow_days > 0 and not group.dead:
        parts.append(f"regrow/{group.regrow_days}d")
    if group.wither_risk:
        parts.append("WITHER RISK!")
    if group.fert_breakdown:
        parts.append(" | ".join(f"{cnt} {fname}" for fname, cnt in group.fert_breakdown))
    else:
        parts.append("no fertilizer")

    text = ", ".join(parts)
    if group.wither_risk:
        color = COLOR_RED
    elif group.fert_breakdown:
        color = COLOR_MAGENTA
    else:
        color = COLOR_DIM
    return text, color


def _matches_filter(group: CropGroup, query: str, status: str) -> bool:
    if status == "Ready Now" and (group.dead or group.days_left != 0):
        return False
    elif status == "Dry / Unwatered" and group.dry_count <= 0:
        return False
    elif status == "Wither Risk" and not group.wither_risk:
        return False
    elif status == "Fertilized" and group.fert_count <= 0:
        return False
    elif status == "Unfertilized" and (group.dead or group.fert_count > 0):
        return False
    elif status == "Dead" and not group.dead:
        return False

    if query:
        area_text = _format_tile_area(group.tiles)
        haystack = " ".join(
            [
                group.crop_name,
                group.location_label,
                group.harvest_date,
                area_text,
                " ".join(fname for fname, _ in group.fert_breakdown),
                "wither risk" if group.wither_risk else "",
                "dead" if group.dead else "",
                "ready now" if (not group.dead and group.days_left == 0) else "",
                f"regrow/{group.regrow_days}d" if group.regrow_days > 0 else "",
            ]
        ).lower()
        if query not in haystack:
            return False

    return True


def _days_item_and_sort(group: CropGroup) -> Tuple[str, QColor, bool, Tuple[int, int, str]]:
    if group.dead:
        return ("DEAD", COLOR_RED, True, (2, 9999, group.crop_name.lower()))
    if group.days_left == 0:
        return ("READY NOW", COLOR_GREEN, True, (0, 0, group.crop_name.lower()))
    d = group.days_left or 0
    suffix = "day" if d == 1 else "days"
    return (f"{d} {suffix}", COLOR_CYAN, False, (1, d, group.crop_name.lower()))

def _safe_filename_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._") or "stardew"


def _matches_history_crop_filter(
    cr: CropSnapshotRow,
    loc_filter: str,
    query: str,
) -> bool:
    if loc_filter != "All Locations" and cr.location_label != loc_filter:
        return False
    if not query:
        return True
    haystack = " ".join(
        [
            cr.location_label,
            cr.crop_name,
            cr.harvest_date,
            cr.fert_summary or "no fertilizer",
            "dead" if cr.dead else "",
            "ready" if (not cr.dead and cr.days_left == 0) else "",
            "wither risk" if cr.wither_risk else "",
        ]
    ).lower()
    return query in haystack


def _format_history_period_html(
    stats: PeriodStats,
    is_all_time: bool,
    total_count: int,
) -> str:
    if stats.days_count == 0:
        msg = (
            "No snapshots recorded yet."
            if total_count == 0
            else "No recorded days match the selected Year / Season filter."
        )
        return f"<span style='color:#8b95a5'>{msg}</span>"

    days_word = "day" if stats.days_count == 1 else "days"
    count_part = (
        f"<b>{stats.days_count} {days_word}</b>"
        if is_all_time
        else f"<b>{stats.days_count} of {total_count} {days_word}</b>"
    )
    span_part = (
        html.escape(stats.first_date)
        if stats.days_count == 1
        else f"{html.escape(stats.first_date)} → {html.escape(stats.last_date)}"
    )
    fert_part = (
        f"<span style='color:#c084fc'><b>{stats.avg_fert_pct:.1f}%</b></span>"
        if stats.avg_fert_pct is not None
        else "<span style='color:#8b95a5'>—</span>"
    )
    dry_color = "#facc15" if stats.dry_days > 0 else "#3ddc84"

    if stats.net_living_delta is None or stats.net_ready_delta is None:
        delta_part = "<span style='color:#8b95a5'>— (need 2+ days)</span>"
    else:
        def _fmt_d(val: int) -> str:
            color = "#3ddc84" if val > 0 else ("#facc15" if val < 0 else "#9ca3af")
            return f"<span style='color:{color}'><b>{val:+d}</b></span>"

        delta_part = f"{_fmt_d(stats.net_living_delta)} living / {_fmt_d(stats.net_ready_delta)} ready"

    return (
        f"{count_part} <span style='color:#7c8799'>({span_part})</span>  •  "
        f"Peak living: <b>{stats.peak_living}</b>  •  "
        f"Avg fert: {fert_part}  •  "
        f"Dry days: <span style='color:{dry_color}'><b>{stats.dry_days}</b></span>  •  "
        f"Net Δ: {delta_part}"
    )

def _create_app_icon() -> QIcon:
    """Build a crisp sprout badge icon in code so no external .ico is needed."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    bg_path = QPainterPath()
    bg_path.addRoundedRect(QRectF(3.0, 3.0, 58.0, 58.0), 14.0, 14.0)
    painter.fillPath(bg_path, QColor("#141923"))
    painter.setPen(QPen(QColor("#e5b95c"), 3.5))
    painter.drawPath(bg_path)

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#2b364a"))
    painter.drawRoundedRect(QRectF(14.0, 44.0, 36.0, 8.0), 4.0, 4.0)

    painter.setPen(
        QPen(
            QColor("#3ddc84"),
            5.0,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
        )
    )
    painter.drawLine(32, 46, 32, 26)

    left_leaf = QPainterPath()
    left_leaf.moveTo(31.0, 31.0)
    left_leaf.cubicTo(19.0, 31.0, 14.0, 21.0, 20.0, 16.0)
    left_leaf.cubicTo(28.0, 14.0, 32.0, 22.0, 31.0, 31.0)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#3ddc84"))
    painter.drawPath(left_leaf)

    right_leaf = QPainterPath()
    right_leaf.moveTo(33.0, 29.0)
    right_leaf.cubicTo(45.0, 29.0, 50.0, 19.0, 44.0, 14.0)
    right_leaf.cubicTo(36.0, 12.0, 32.0, 20.0, 33.0, 29.0)
    painter.setBrush(QColor("#56d4dd"))
    painter.drawPath(right_leaf)

    painter.end()
    return QIcon(pixmap)


class _SortableItem(QTableWidgetItem):
    def __init__(
        self,
        text: str = "",
        sort_key: Any = None,
        color: Optional[QColor] = None,
        bold: bool = False,
        align: Optional[Qt.AlignmentFlag] = None,
        tooltip: Optional[str] = None,
    ) -> None:
        super().__init__(text)
        self._sort_key = text.lower() if sort_key is None else sort_key
        if color is not None:
            self.setForeground(QBrush(color))
        if bold:
            font = self.font()
            font.setBold(True)
            self.setFont(font)
        if align is not None:
            self.setTextAlignment(align)
        if tooltip:
            self.setToolTip(tooltip)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _SortableItem):
            a, b = self._sort_key, other._sort_key
            if type(a) is type(b):
                return a < b
            return str(a) < str(b)
        return super().__lt__(other)


class _SortableTreeItem(QTreeWidgetItem):
    def __init__(self) -> None:
        super().__init__()
        self._sort_keys: Dict[int, Any] = {}

    def set_cell(
        self,
        col: int,
        text: str,
        sort_key: Any = None,
        color: Optional[QColor] = None,
        bold: bool = False,
        align: Optional[Qt.AlignmentFlag] = None,
        tooltip: Optional[str] = None,
    ) -> None:
        self.setText(col, text)
        self._sort_keys[col] = text.lower() if sort_key is None else sort_key
        if color is not None:
            self.setForeground(col, QBrush(color))
        if bold:
            font = self.font(col)
            font.setBold(True)
            self.setFont(col, font)
        if align is not None:
            self.setTextAlignment(col, align)
        if tooltip:
            self.setToolTip(col, tooltip)

    def __lt__(self, other: QTreeWidgetItem) -> bool:
        tree = self.treeWidget()
        col = tree.header().sortIndicatorSection() if tree is not None else 0
        if col < 0:
            col = 0
        if isinstance(other, _SortableTreeItem):
            a = self._sort_keys.get(col, self.text(col).lower())
            b = other._sort_keys.get(col, other.text(col).lower())
            if type(a) is type(b):
                return a < b
            return str(a) < str(b)
        return self.text(col).lower() < other.text(col).lower()


from PySide6.QtCore import QEvent, QObject, QPointF, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QToolButton


class _DotsMenuButton(QToolButton):
    def paintEvent(self, event: Any) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        color = QColor("#f8fafc") if (self.isDown() or self.underMouse()) else QColor("#cbd5e1")
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        for dy in (-4.8, 0.0, 4.8):
            painter.drawEllipse(QPointF(cx, cy + dy), 1.6, 1.6)
        painter.end()


class _RowMenuButtonHelper(QObject):
    """Shows a hover-only floating 3-dot menu trigger on the right edge of rows."""

    def __init__(self, view: QAbstractItemView, callback: Any) -> None:
        super().__init__(view)
        self._view = view
        self._callback = callback
        self._menu_open = False

        vp = view.viewport()
        view.setMouseTracking(True)
        vp.setMouseTracking(True)

        btn = _DotsMenuButton(vp)
        btn.setObjectName("row-menu-btn")
        btn.setText("")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setAutoRaise(True)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setToolTip("Actions")
        btn.setStyleSheet(
            "QToolButton {"
            "  background-color: rgba(23, 31, 44, 235);"
            "  border: 1px solid #334155;"
            "  border-radius: 5px;"
            "  padding: 0px;"
            "}"
            "QToolButton:hover {"
            "  background-color: #2b384d;"
            "  border-color: #56d4dd;"
            "}"
            "QToolButton:pressed {"
            "  background-color: #1e293b;"
            "}"
        )
        btn.hide()
        btn.clicked.connect(self._on_clicked)
        self._btn = btn

        vp.installEventFilter(self)
        btn.installEventFilter(self)

        view.verticalScrollBar().valueChanged.connect(self._schedule_refresh)
        view.horizontalScrollBar().valueChanged.connect(self._schedule_refresh)
        model = view.model()
        if model is not None:
            model.modelReset.connect(self._schedule_refresh)
            model.layoutChanged.connect(self._schedule_refresh)
            model.rowsRemoved.connect(self._schedule_refresh)
            model.rowsInserted.connect(self._schedule_refresh)
        if isinstance(view, QTreeWidget):
            view.itemExpanded.connect(self._schedule_refresh)
            view.itemCollapsed.connect(self._schedule_refresh)

    def _is_alive(self) -> bool:
        try:
            _ = self._view.viewport()
            _ = self._btn.isVisible()
            return True
        except RuntimeError:
            return False

    def _schedule_refresh(self, *_args: Any) -> None:
        if self._menu_open or not self._is_alive():
            return
        QTimer.singleShot(0, self._refresh_under_cursor)

    def _cursor_inside_vp(self) -> bool:
        try:
            vp = self._view.viewport()
            if not vp.isVisible():
                return False
            return vp.rect().contains(vp.mapFromGlobal(QCursor.pos()))
        except RuntimeError:
            return False

    def _refresh_under_cursor(self) -> None:
        if self._menu_open or not self._is_alive():
            return
        if not self._cursor_inside_vp():
            try:
                self._btn.hide()
            except RuntimeError:
                pass
            return
        self._update_for_pos(self._view.viewport().mapFromGlobal(QCursor.pos()))

    def _row_geometry(self, pos: QPoint) -> Optional[Tuple[int, int]]:
        vp = self._view.viewport()
        if isinstance(self._view, QTreeWidget):
            item = self._view.itemAt(pos)
            if item is None:
                return None
            r = self._view.visualItemRect(item)
            if r.height() <= 0 or r.bottom() < 0 or r.top() > vp.height():
                return None
            return (r.top(), r.height())
        if isinstance(self._view, QTableWidget):
            row = self._view.rowAt(pos.y())
            if row < 0:
                return None
            top = self._view.rowViewportPosition(row)
            h = self._view.rowHeight(row)
            if h <= 0 or top + h < 0 or top > vp.height():
                return None
            return (top, h)
        return None

    def _update_for_pos(self, pos: QPoint) -> None:
        geom = self._row_geometry(pos)
        if geom is None:
            self._btn.hide()
            return
        top, h = geom
        vp = self._view.viewport()
        bw = 24
        bh = max(18, min(24, h - 4))
        self._btn.setFixedSize(bw, bh)
        x = max(0, vp.width() - bw - 6)
        y = top + (h - bh) // 2
        self._btn.move(x, y)
        if not self._btn.isVisible():
            self._btn.show()
        self._btn.raise_()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if not self._is_alive():
            return False
        try:
            etype = event.type()
            vp = self._view.viewport()
        except RuntimeError:
            return False
        if obj is vp:
            if etype in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
                if not self._menu_open:
                    pos = event.position().toPoint() if hasattr(event, "position") else vp.mapFromGlobal(QCursor.pos())
                    self._update_for_pos(pos)
            elif etype == QEvent.Type.Leave:
                if not self._menu_open and not self._cursor_inside_vp():
                    self._btn.hide()
            elif etype == QEvent.Type.Resize:
                self._schedule_refresh()
        elif obj is self._btn:
            if etype == QEvent.Type.Leave:
                if not self._menu_open and not self._cursor_inside_vp():
                    self._btn.hide()
        return False

    def _find_row_pos(self) -> Optional[QPoint]:
        vp = self._view.viewport()
        cy = self._btn.geometry().center().y()
        if isinstance(self._view, QTableWidget):
            row = self._view.rowAt(cy)
            if row < 0:
                return None
            for c in range(self._view.columnCount()):
                if not self._view.isColumnHidden(c) and self._view.item(row, c) is not None:
                    cx = self._view.columnViewportPosition(c) + 4
                    if 0 <= cx < vp.width():
                        return QPoint(cx, cy)
            return QPoint(min(10, max(0, vp.width() - 1)), cy)
        if isinstance(self._view, QTreeWidget):
            pt = QPoint(min(10, max(0, vp.width() - 1)), cy)
            return pt if self._view.itemAt(pt) is not None else None
        return None

    def _on_clicked(self) -> None:
        row_pos = self._find_row_pos()
        if row_pos is None:
            self._btn.hide()
            return
        self._menu_open = True
        try:
            menu_pos = self._btn.mapToGlobal(QPoint(0, self._btn.height()))
            self._callback(row_pos, menu_pos)
        finally:
            self._menu_open = False
            self._refresh_under_cursor()


class _CropTreeWidget(QTreeWidget):
    def drawBranches(self, painter: QPainter, rect: QRect, index: Any) -> None:
        super().drawBranches(painter, rect, index)
        model = self.model()
        if model is None:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = rect.center().x() + 0.5
        cy = rect.center().y() + 0.5

        if model.hasChildren(index):
            expanded = self.isExpanded(index)
            color = COLOR_GOLD if expanded else QColor("#9ca3af")
            pen = QPen(
                color,
                1.8,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            path = QPainterPath()
            if expanded:
                path.moveTo(cx - 4.0, cy - 2.0)
                path.lineTo(cx, cy + 2.5)
                path.lineTo(cx + 4.0, cy - 2.0)
            else:
                path.moveTo(cx - 2.0, cy - 4.0)
                path.lineTo(cx + 2.5, cy)
                path.lineTo(cx - 2.0, cy + 4.0)
            painter.drawPath(path)
        elif index.parent().isValid():
            painter.setPen(QPen(QColor("#334155"), 1.0))
            line_x = rect.left() + self.indentation() * 0.5
            painter.drawLine(int(line_x), rect.top(), int(line_x), rect.bottom())
            painter.drawLine(int(line_x), int(cy), rect.right() - 4, int(cy))

        painter.restore()


class _ProgressBarDelegate(QStyledItemDelegate):
    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: Any,
    ) -> None:
        data = index.data(ROLE_PROGRESS)
        if data is None:
            super().paint(painter, option, index)
            return

        ratio, label, status = data
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        style = option.widget.style() if option.widget else QApplication.style()
        style.drawPrimitive(
            QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, option.widget
        )

        rect = QRectF(option.rect).adjusted(6.0, 5.0, -6.0, -5.0)
        radius = 5.0
        track_path = QPainterPath()
        track_path.addRoundedRect(rect, radius, radius)

        if status == "dead":
            painter.fillPath(track_path, QColor("#3a1b20"))
            painter.setPen(QPen(QColor("#7f1d1d"), 1.0))
            painter.drawPath(track_path)
            text_color = COLOR_RED
        else:
            painter.fillPath(track_path, QColor("#0f141d"))
            fill_color = QColor("#1f7a52") if status == "ready" else QColor("#1c6d82")
            border_color = QColor("#2ea873") if status == "ready" else QColor("#2c415c")

            clamped = max(0.0, min(1.0, float(ratio)))
            if clamped > 0.0:
                fill_width = rect.width() * clamped
                painter.save()
                painter.setClipPath(track_path)
                painter.fillRect(
                    QRectF(rect.x(), rect.y(), fill_width, rect.height()),
                    fill_color,
                )
                painter.restore()

            painter.setPen(QPen(border_color, 1.0))
            painter.drawPath(track_path)
            text_color = COLOR_WHITE

        font = option.font
        font.setBold(True)
        font.setPointSize(max(8, font.pointSize() - 1))
        painter.setFont(font)
        painter.setPen(text_color)
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), str(label))
        painter.restore()


class _NoChainTableWidget(QTableWidget):
    """QTableWidget that stops wheel scrolling from chaining to a parent QScrollArea
    when the table itself has scrollable content on that axis."""

    def wheelEvent(self, event: QWheelEvent) -> None:
        vbar = self.verticalScrollBar()
        hbar = self.horizontalScrollBar()
        can_vscroll = vbar.maximum() > vbar.minimum()
        can_hscroll = hbar.maximum() > hbar.minimum()

        angle = event.angleDelta()
        pixel = event.pixelDelta()
        has_v = angle.y() != 0 or pixel.y() != 0
        has_h = angle.x() != 0 or pixel.x() != 0
        if event.modifiers() & Qt.KeyboardModifier.AltModifier:
            wants_v = False
            wants_h = has_v or has_h
        else:
            wants_v = has_v
            wants_h = has_h

        # If QScrollBar already handled & ignored the event at its boundary,
        # don't forward it back into the scrollbar—just stop propagation.
        if (vbar.underMouse() and can_vscroll and wants_v) or (
            hbar.underMouse() and can_hscroll and wants_h
        ):
            event.accept()
            return

        super().wheelEvent(event)
        if (can_vscroll and wants_v) or (can_hscroll and wants_h):
            event.accept()


class _KpiCard(QFrame):
    def __init__(self, title: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setProperty("kpiCard", True)
        self.setProperty("variant", "")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(2)

        self.title_lbl = QLabel(title)
        self.title_lbl.setObjectName("kpi-title")

        self.value_lbl = QLabel("—")
        self.value_lbl.setObjectName("kpi-value")
        self.value_lbl.setProperty("accent", "")

        self.sub_lbl = QLabel("")
        self.sub_lbl.setObjectName("kpi-sub")

        layout.addWidget(self.title_lbl)
        layout.addWidget(self.value_lbl)
        layout.addWidget(self.sub_lbl)

    def update_card(
        self,
        value: str,
        subtitle: str,
        variant: str = "",
        accent: str = "",
    ) -> None:
        self.value_lbl.setText(value)
        self.sub_lbl.setText(subtitle)
        if self.property("variant") != variant:
            self.setProperty("variant", variant)
            _repolish(self)
        if self.value_lbl.property("accent") != accent:
            self.value_lbl.setProperty("accent", accent)
            _repolish(self.value_lbl)


class _ReportSignals(QObject):
    loaded = Signal(int, int, object, bool, object)  # gen, seq, report, auto_reloaded, old_report
    failed = Signal(int, int, str, str, bool)  # gen, seq, title, err_msg, auto_reloaded


class _ChevronComboBox(QComboBox):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setItemDelegate(QStyledItemDelegate(self))

    def paintEvent(self, event: Any) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        color = QColor("#e5e7eb") if (self.underMouse() or self.hasFocus()) else QColor("#9ca3af")
        pen = QPen(
            color,
            1.8,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx = self.width() - 14.0
        cy = self.height() / 2.0
        path = QPainterPath()
        path.moveTo(cx - 4.0, cy - 2.0)
        path.lineTo(cx, cy + 2.5)
        path.lineTo(cx + 4.0, cy - 2.0)
        painter.drawPath(path)
        painter.end()


from ui.map_view import FarmMapDialog


class _TilesDialog(QDialog):
    def __init__(
        self,
        title: str,
        tiles: Tuple[Tuple[int, int], ...],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Tile Coordinates — {title}")
        self.resize(440, 320)
        self._tiles = tiles

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        area = _format_tile_area(tiles)
        info = QLabel(
            f"<b>{html.escape(title)}</b><br>"
            f"<span style='color:#9ca3af'>{len(tiles)} tile{'s' if len(tiles) != 1 else ''}  •  "
            f"Area: <span style='color:#56d4dd'>{html.escape(area)}</span></span>"
        )
        info.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(info)

        text_box = QPlainTextEdit()
        text_box.setReadOnly(True)
        coords = [f"({x}, {y})" for x, y in tiles]
        lines = [", ".join(coords[i : i + 5]) for i in range(0, len(coords), 5)]
        text_box.setPlainText("\n".join(lines))
        layout.addWidget(text_box, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        copy_btn = QPushButton("Copy All")
        copy_btn.setObjectName("primary-btn")
        copy_btn.clicked.connect(self._copy_all)
        btn_row.addWidget(copy_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)

        layout.addLayout(btn_row)

    def _copy_all(self) -> None:
        text = ", ".join(f"({x}, {y})" for x, y in self._tiles)
        QApplication.clipboard().setText(text)
        parent = self.parent()
        if isinstance(parent, QMainWindow):
            parent.statusBar().showMessage(
                f"Copied {len(self._tiles)} coordinates to clipboard", 3000
            )


class StardewTrackerMainWindow(QMainWindow):
    def __init__(self, initial_save: Optional[Path] = None) -> None:
        super().__init__()
        self._app_icon = _create_app_icon()
        self.setWindowIcon(self._app_icon)
        self.setWindowTitle("Stardew Crop Tracker")
        self.resize(1220, 820)
        self.setMinimumSize(920, 600)

        self._signals = _ReportSignals(self)
        self._signals.loaded.connect(self._on_report_loaded)
        self._signals.failed.connect(self._on_report_failed)

        self._state_lock = threading.Lock()
        self._generation = 0
        self._parse_seq = 0
        self._latest_applied_seq = 0
        self._closing = False
        self._force_quit = False
        self._cleaned_up = False
        self._tray_hint_shown = False
        self._checked_old_mtimes: Dict[str, int] = {}

        self._save_path: Optional[Path] = None
        self._watcher: Optional[SaveWatcher] = None
        self._progress_delegate = _ProgressBarDelegate(self)
        self._tray_icon: Optional[QSystemTrayIcon] = None
        self._tray_status_action: Optional[QAction] = None
        self._tray_menu: Optional[QMenu] = None

        self._farm_groups: List[CropGroup] = []
        self._expanded_crops: Set[str] = set()
        self._sort_state: Dict[str, Tuple[int, Qt.SortOrder]] = {
            "schedule": (-1, Qt.SortOrder.AscendingOrder),
            "farm": (-1, Qt.SortOrder.AscendingOrder),
            "history": (-1, Qt.SortOrder.AscendingOrder),
            "history_crops": (-1, Qt.SortOrder.AscendingOrder),
            "analytics": (-1, Qt.SortOrder.AscendingOrder),
            "forecast": (-1, Qt.SortOrder.AscendingOrder),
        }

        self._history = HistoryStore()
        self._current_save_key: Optional[str] = None
        self._current_farm_label: str = ""
        self._current_is_old_backup: bool = False
        self._latest_report_date: Optional[Tuple[int, str, int]] = None
        self._history_snapshots: List[SnapshotSummary] = []
        self._history_filtered_snapshots: List[SnapshotSummary] = []
        self._history_prev_map: Dict[int, Optional[SnapshotSummary]] = {}
        self._history_selected_snap: Optional[SnapshotSummary] = None
        self._history_selected_crop_rows: List[CropSnapshotRow] = []
        self._history_filtered_crop_rows: List[CropSnapshotRow] = []
        docs_dir = Path.home() / "Documents"
        self._last_export_dir: Path = docs_dir if docs_dir.is_dir() else Path.home()

        self._build_ui()
        self._setup_shortcuts()
        self._setup_tray()

        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._cleanup)

        self._init_saves(initial_save)
        self.tabs.setFocus()

    # ===== UI Construction =====

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root-widget")
        self.setCentralWidget(root)

        main_layout = QVBoxLayout(root)
        main_layout.setContentsMargins(14, 14, 14, 10)
        main_layout.setSpacing(10)

        main_layout.addWidget(self._build_header())
        main_layout.addWidget(self._build_alert_banner())

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_summary_tab(), "Summary  (Ctrl+1)")
        self.tabs.addTab(self._build_farm_tab(), "Crops  (Ctrl+2)")
        self.tabs.addTab(self._build_analytics_tab(), "Profit && Analytics  (Ctrl+3)")
        self.tabs.addTab(self._build_history_tab(), "History  (Ctrl+4)")
        main_layout.addWidget(self.tabs, stretch=1)

        status = QStatusBar()
        self.setStatusBar(status)
        self._shortcuts_hint = QLabel(
            "Ctrl+1/2/3/4 Tabs  •  F5 / Ctrl+R Refresh  •  Ctrl+O Browse  •  X Hide to Tray  •  Ctrl+Q Quit"
        )
        self._shortcuts_hint.setStyleSheet("color: #6b7280; padding-right: 6px;")
        status.addPermanentWidget(self._shortcuts_hint)
        status.showMessage("Ready")

    def _build_header(self) -> QFrame:
        card = QFrame()
        card.setObjectName("header-card")
        outer = QVBoxLayout(card)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        self.farm_title_lbl = QLabel("Stardew Crop Tracker")
        self.farm_title_lbl.setObjectName("farm-title")
        top_row.addWidget(self.farm_title_lbl)

        self.live_badge = QLabel("INITIALIZING")
        self.live_badge.setObjectName("live-badge")
        self.live_badge.setProperty("state", "loading")
        top_row.addWidget(self.live_badge)

        top_row.addStretch(1)

        self.save_combo = _ChevronComboBox()
        self.save_combo.setMinimumWidth(260)
        self.save_combo.setMaximumWidth(380)
        self.save_combo.setToolTip("Select a Stardew Valley save file")
        self.save_combo.currentIndexChanged.connect(self._on_save_combo_changed)
        top_row.addWidget(self.save_combo)

        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.setToolTip("Open any save file or '_old' backup (Ctrl+O)")
        self.browse_btn.clicked.connect(self._on_browse_clicked)
        top_row.addWidget(self.browse_btn)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setObjectName("primary-btn")
        self.refresh_btn.setToolTip("Reload current save file (F5 / Ctrl+R)")
        self.refresh_btn.clicked.connect(self._on_refresh_clicked)
        top_row.addWidget(self.refresh_btn)

        outer.addLayout(top_row)

        self.meta_lbl = QLabel("Loading save file...")
        self.meta_lbl.setObjectName("meta-line")
        self.meta_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.meta_lbl.setWordWrap(True)
        outer.addWidget(self.meta_lbl)

        return card

    def _build_alert_banner(self) -> QFrame:
        self.alert_banner = QFrame()
        self.alert_banner.setObjectName("alert-banner")
        self.alert_banner.setProperty("oldBackup", False)
        layout = QVBoxLayout(self.alert_banner)
        layout.setContentsMargins(12, 8, 12, 8)

        self.alert_lbl = QLabel("Waiting for save data...")
        self.alert_lbl.setObjectName("alert-text")
        self.alert_lbl.setProperty("oldBackup", False)
        self.alert_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.alert_lbl.setWordWrap(True)
        layout.addWidget(self.alert_lbl)
        return self.alert_banner

    def _build_summary_tab(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget()
        content.setObjectName("summary-content")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)
        self.kpi_living = _KpiCard("Living Crops")
        self.kpi_ready = _KpiCard("Ready Now")
        self.kpi_fert = _KpiCard("Fertilized")
        self.kpi_dry = _KpiCard("Dry (Unwatered)")
        self.kpi_wither = _KpiCard("Wither Risk")
        for card in (
            self.kpi_living,
            self.kpi_ready,
            self.kpi_fert,
            self.kpi_dry,
            self.kpi_wither,
        ):
            kpi_row.addWidget(card)
        layout.addLayout(kpi_row)

        fert_box = QFrame()
        fert_box.setObjectName("info-box")
        fert_layout = QVBoxLayout(fert_box)
        fert_layout.setContentsMargins(12, 9, 12, 9)
        self.fert_summary_lbl = QLabel("No fertilizers loaded yet.")
        self.fert_summary_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.fert_summary_lbl.setWordWrap(True)
        fert_layout.addWidget(self.fert_summary_lbl)
        layout.addWidget(fert_box)

        self.empty_tiles_box = QFrame()
        self.empty_tiles_box.setObjectName("empty-tiles-box")
        empty_layout = QVBoxLayout(self.empty_tiles_box)
        empty_layout.setContentsMargins(12, 9, 12, 9)
        self.empty_tiles_lbl = QLabel("")
        self.empty_tiles_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.empty_tiles_lbl.setWordWrap(True)
        empty_layout.addWidget(self.empty_tiles_lbl)
        self.empty_tiles_box.setVisible(False)
        layout.addWidget(self.empty_tiles_box)

        sched_title = QLabel("Upcoming Harvests")
        sched_title.setObjectName("section-title")
        layout.addWidget(sched_title)

        self.schedule_table = self._make_table(
            "schedule",
            ["Harvest Date", "Days Left", "Total Qty", "Crops Breakdown"],
            stretch_col=3,
        )
        self.schedule_table.setMinimumHeight(220)
        layout.addWidget(self.schedule_table, stretch=1)

        scroll.setWidget(content)
        return scroll

    def _build_farm_tab(self) -> QWidget:
        tab = QWidget()
        tab.setObjectName("farm-tab")
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        controls = QHBoxLayout()
        controls.setSpacing(8)

        self.farm_loc_combo = _ChevronComboBox()
        self.farm_loc_combo.setMinimumWidth(155)
        self.farm_loc_combo.addItem("All Locations")
        self.farm_loc_combo.currentTextChanged.connect(self._render_farm_table)
        self.farm_loc_combo.setVisible(False)
        controls.addWidget(self.farm_loc_combo)

        self._farm_search_timer = QTimer(self)
        self._farm_search_timer.setSingleShot(True)
        self._farm_search_timer.setInterval(150)
        self._farm_search_timer.timeout.connect(self._render_farm_table)

        self.farm_search = QLineEdit()
        self.farm_search.setPlaceholderText("Search crop, location, fertilizer, or coords...")
        self.farm_search.setClearButtonEnabled(True)
        self.farm_search.textChanged.connect(lambda _t: self._farm_search_timer.start())
        controls.addWidget(self.farm_search, stretch=1)

        self.farm_status_combo = _ChevronComboBox()
        self.farm_status_combo.addItems(list(STATUS_FILTERS))
        self.farm_status_combo.currentTextChanged.connect(self._render_farm_table)
        controls.addWidget(self.farm_status_combo)

        self.expand_all_btn = QPushButton("Expand All")
        self.expand_all_btn.clicked.connect(self.farm_tree_expand_all)
        controls.addWidget(self.expand_all_btn)

        self.collapse_all_btn = QPushButton("Collapse All")
        self.collapse_all_btn.clicked.connect(self.farm_tree_collapse_all)
        controls.addWidget(self.collapse_all_btn)

        self.farm_count_lbl = QLabel("0 crops")
        self.farm_count_lbl.setObjectName("count-label")
        self.farm_count_lbl.setMinimumWidth(140)
        self.farm_count_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        controls.addWidget(self.farm_count_lbl)

        layout.addLayout(controls)

        headers = [
            "Crop / Batch",
            "Qty",
            "Progress",
            "Days Left",
            "Harvest Date",
            "Fert.",
            "Dry",
            "Coords",
            "Notes / Fertilizer",
        ]
        tree = _CropTreeWidget()
        tree.setColumnCount(len(headers))
        tree.setHeaderLabels(headers)
        tree.setAlternatingRowColors(True)
        tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tree.setSortingEnabled(False)
        tree.setUniformRowHeights(True)
        tree.setIndentation(22)
        tree.setRootIsDecorated(True)
        tree.setAnimated(False)

        header = tree.header()
        header.setMinimumSectionSize(52)
        header.setHighlightSections(False)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        header.setStretchLastSection(True)

        fixed_widths = {0: 210, 2: 125, 7: 130}
        for col in range(len(headers)):
            if col == 8:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
            elif col in fixed_widths:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                tree.setColumnWidth(col, fixed_widths[col])
            else:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        tree.setItemDelegateForColumn(2, self._progress_delegate)
        header.sectionClicked.connect(self._on_farm_header_clicked)
        tree.itemExpanded.connect(self._on_farm_item_expanded)
        tree.itemCollapsed.connect(self._on_farm_item_collapsed)
        tree.itemSelectionChanged.connect(self._on_farm_selection_changed)
        tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tree.customContextMenuRequested.connect(self._on_farm_context_menu)

        self.farm_tree = tree
        self._farm_menu_btn = _RowMenuButtonHelper(self.farm_tree, self._on_farm_context_menu)
        layout.addWidget(self.farm_tree, stretch=1)
        return tab

    def _build_history_tab(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        tab = QWidget()
        tab.setObjectName("history-tab")
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        top_row = QHBoxLayout()
        self.history_farm_lbl = QLabel("History snapshots will appear here once a save is loaded.")
        self.history_farm_lbl.setObjectName("meta-line")
        self.history_farm_lbl.setTextFormat(Qt.TextFormat.RichText)
        top_row.addWidget(self.history_farm_lbl)
        top_row.addStretch(1)
        layout.addLayout(top_row)

        controls = QHBoxLayout()
        controls.setSpacing(8)

        self.history_year_combo = _ChevronComboBox()
        self.history_year_combo.setMinimumWidth(115)
        self.history_year_combo.addItem("All Years", None)
        self.history_year_combo.currentIndexChanged.connect(
            lambda _idx: self._populate_history_table()
        )
        controls.addWidget(self.history_year_combo)

        self.history_season_combo = _ChevronComboBox()
        self.history_season_combo.setMinimumWidth(130)
        self.history_season_combo.addItem("All Seasons", None)
        for season_key in ("spring", "summer", "fall", "winter"):
            self.history_season_combo.addItem(season_key.title(), season_key)
        self.history_season_combo.currentIndexChanged.connect(
            lambda _idx: self._populate_history_table()
        )
        controls.addWidget(self.history_season_combo)

        self.history_all_time_btn = QPushButton("All Time")
        self.history_all_time_btn.setToolTip("Reset filters to show all recorded days")
        self.history_all_time_btn.setEnabled(False)
        self.history_all_time_btn.clicked.connect(self._reset_history_filters)
        controls.addWidget(self.history_all_time_btn)

        self.history_export_btn = QPushButton("Export CSV")
        self.history_export_btn.setObjectName("menu-btn")
        self.history_export_btn.setToolTip("Export filtered history days or selected day crops to CSV")
        self.history_export_btn.setEnabled(False)
        export_menu = QMenu(self.history_export_btn)
        self._export_days_action = export_menu.addAction("Days Summary (Filtered)...")
        self._export_days_action.setEnabled(False)
        self._export_days_action.triggered.connect(self._export_history_days_csv)
        self._export_crops_action = export_menu.addAction("Selected Day Crops...")
        self._export_crops_action.setEnabled(False)
        self._export_crops_action.triggered.connect(self._export_history_crops_csv)
        self.history_export_btn.setMenu(export_menu)
        controls.addWidget(self.history_export_btn)

        self.history_compare_btn = QPushButton("Compare Days...")
        self.history_compare_btn.setToolTip("Compare any two recorded days (Day A vs Day B)")
        self.history_compare_btn.setEnabled(False)
        self.history_compare_btn.clicked.connect(self._open_compare_days_dialog)
        controls.addWidget(self.history_compare_btn)

        controls.addStretch(1)

        self.history_count_lbl = QLabel("0 days")
        self.history_count_lbl.setObjectName("count-label")
        self.history_count_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        controls.addWidget(self.history_count_lbl)
        layout.addLayout(controls)

        period_box = QFrame()
        period_box.setObjectName("info-box")
        period_layout = QVBoxLayout(period_box)
        period_layout.setContentsMargins(12, 8, 12, 8)
        self.history_period_lbl = QLabel("<span style='color:#8b95a5'>No snapshots recorded yet.</span>")
        self.history_period_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.history_period_lbl.setWordWrap(True)
        period_layout.addWidget(self.history_period_lbl)
        layout.addWidget(period_box)

        self.history_splitter = QSplitter(Qt.Orientation.Vertical)
        self.history_splitter.setChildrenCollapsible(False)
        self.history_splitter.setHandleWidth(6)

        self.history_table = self._make_table(
            "history",
            [
                "Date",
                "Living",
                "Ready",
                "Fertilized",
                "Dry",
                "Dead",
                "Wither Risk",
                "Changes vs Prev Day",
            ],
            stretch_col=7,
            fixed_widths={0: 150, 3: 140},
        )
        self.history_table.setMinimumHeight(110)
        self.history_table.itemSelectionChanged.connect(self._on_history_selection_changed)
        self.history_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.history_table.customContextMenuRequested.connect(self._on_history_context_menu)
        self._history_menu_btn = _RowMenuButtonHelper(self.history_table, self._on_history_context_menu)
        self.history_splitter.addWidget(self.history_table)

        detail_panel = QWidget()
        detail_layout = QVBoxLayout(detail_panel)
        detail_layout.setContentsMargins(0, 2, 0, 0)
        detail_layout.setSpacing(8)

        self.history_detail_title = QLabel("Day Details")
        self.history_detail_title.setObjectName("section-title")
        detail_layout.addWidget(self.history_detail_title)

        diff_box = QFrame()
        diff_box.setObjectName("info-box")
        diff_layout = QVBoxLayout(diff_box)
        diff_layout.setContentsMargins(12, 9, 12, 9)
        self.history_diff_lbl = QLabel("Select a day above to view details and changes.")
        self.history_diff_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.history_diff_lbl.setWordWrap(True)
        diff_layout.addWidget(self.history_diff_lbl)
        detail_layout.addWidget(diff_box)

        crop_controls = QHBoxLayout()
        crop_controls.setSpacing(8)

        self.history_crops_loc_combo = _ChevronComboBox()
        self.history_crops_loc_combo.setMinimumWidth(150)
        self.history_crops_loc_combo.addItem("All Locations")
        self.history_crops_loc_combo.currentTextChanged.connect(self._render_history_crops_table)
        crop_controls.addWidget(self.history_crops_loc_combo)

        self.history_crops_search = QLineEdit()
        self.history_crops_search.setPlaceholderText("Search crop, status, or fertilizer...")
        self.history_crops_search.setClearButtonEnabled(True)
        self._history_crops_search_timer = QTimer(self)
        self._history_crops_search_timer.setSingleShot(True)
        self._history_crops_search_timer.setInterval(150)
        self._history_crops_search_timer.timeout.connect(self._render_history_crops_table)
        self.history_crops_search.textChanged.connect(lambda _t: self._history_crops_search_timer.start())
        crop_controls.addWidget(self.history_crops_search, stretch=1)

        self.history_crops_count_lbl = QLabel("0 rows")
        self.history_crops_count_lbl.setObjectName("count-label")
        self.history_crops_count_lbl.setMinimumWidth(100)
        self.history_crops_count_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        crop_controls.addWidget(self.history_crops_count_lbl)
        detail_layout.addLayout(crop_controls)

        self.history_crops_table = self._make_table(
            "history_crops",
            [
                "Location",
                "Crop",
                "Qty",
                "Status / Harvest",
                "Fert.",
                "Dry",
                "Fertilizer Details",
            ],
            stretch_col=6,
            fixed_widths={0: 135, 1: 150, 3: 155},
        )
        self.history_crops_table.setMinimumHeight(110)
        detail_layout.addWidget(self.history_crops_table, stretch=1)

        self.history_splitter.addWidget(detail_panel)
        self.history_splitter.setStretchFactor(0, 2)
        self.history_splitter.setStretchFactor(1, 3)
        self.history_splitter.setSizes([200, 310])

        layout.addWidget(self.history_splitter, stretch=1)
        scroll.setWidget(tab)
        return scroll
    
    def _render_history_tab(
        self,
        farm_label: str,
        is_old_backup: bool = False,
        *,
        preferred_snapshot_id: Optional[int] = None,
    ) -> None:
        note = " <span style='color:#f87171'>('_old' backup is not recorded)</span>" if is_old_backup else ""
        self.history_farm_lbl.setText(
            f"Recorded daily 6:00 AM snapshots for <b>{html.escape(farm_label)}</b>{note}"
        )

        if not self._current_save_key:
            self._history_snapshots = []
            self._history_filtered_snapshots = []
            self._history_prev_map = {}
            self._history_selected_snap = None
            self._history_selected_crop_rows = []
            self._history_filtered_crop_rows = []
            self.history_year_combo.blockSignals(True)
            self.history_year_combo.clear()
            self.history_year_combo.addItem("All Years", None)
            self.history_year_combo.blockSignals(False)
            self.history_crops_loc_combo.blockSignals(True)
            self.history_crops_loc_combo.clear()
            self.history_crops_loc_combo.addItem("All Locations")
            self.history_crops_loc_combo.blockSignals(False)
            self.history_all_time_btn.setEnabled(False)
            self.history_table.blockSignals(True)
            self.history_table.setRowCount(0)
            self.history_table.blockSignals(False)
            self.history_crops_table.setRowCount(0)
            self.history_count_lbl.setText("0 days")
            self.history_crops_count_lbl.setText("0 rows")
            self.history_period_lbl.setText("<span style='color:#8b95a5'>No snapshots recorded yet.</span>")
            self.history_detail_title.setText("Day Details")
            self.history_diff_lbl.setText(
                "<span style='color:#8b95a5'>Select a day above to view details and changes.</span>"
            )
            self._update_history_export_state()
            return

        try:
            snapshots = self._history.get_snapshots(self._current_save_key)
        except Exception as exc:
            self.statusBar().showMessage(f"Failed to read history: {exc}", 5000)
            return

        self._history_snapshots = snapshots
        self._history_prev_map = {}
        for idx, snap in enumerate(snapshots):
            self._history_prev_map[snap.id] = snapshots[idx - 1] if idx > 0 else None

        prev_year = self.history_year_combo.currentData()
        years = sorted({s.year for s in snapshots})
        self.history_year_combo.blockSignals(True)
        self.history_year_combo.clear()
        self.history_year_combo.addItem("All Years", None)
        for y in years:
            self.history_year_combo.addItem(f"Year {y}", y)
        y_idx = self.history_year_combo.findData(prev_year) if prev_year is not None else 0
        self.history_year_combo.setCurrentIndex(y_idx if y_idx >= 0 else 0)
        self.history_year_combo.blockSignals(False)

        self._populate_history_table(preferred_snapshot_id=preferred_snapshot_id)

    def _reset_history_filters(self) -> None:
        self.history_year_combo.blockSignals(True)
        self.history_season_combo.blockSignals(True)
        self.history_year_combo.setCurrentIndex(0)
        self.history_season_combo.setCurrentIndex(0)
        self.history_year_combo.blockSignals(False)
        self.history_season_combo.blockSignals(False)
        self._populate_history_table()

    def _populate_history_table(self, *, preferred_snapshot_id: Optional[int] = None) -> None:
        sel_year = self.history_year_combo.currentData()
        sel_season = self.history_season_combo.currentData()
        is_all_time = sel_year is None and sel_season is None
        self.history_all_time_btn.setEnabled(not is_all_time)

        filtered = [
            s
            for s in self._history_snapshots
            if (sel_year is None or s.year == sel_year)
            and (sel_season is None or s.season == sel_season)
        ]
        self._history_filtered_snapshots = list(filtered)

        target_selected_id = preferred_snapshot_id
        if target_selected_id is None:
            selected = self.history_table.selectedItems()
            if selected:
                item0 = self.history_table.item(selected[0].row(), 0)
                if item0 is not None:
                    val = item0.data(ROLE_SNAPSHOT_ID)
                    if isinstance(val, int):
                        target_selected_id = val

        tbl = self.history_table
        tbl.blockSignals(True)
        tbl.setRowCount(0)

        def fmt_with_delta(val: int, delta: Optional[int]) -> str:
            if delta is None or delta == 0:
                return str(val)
            return f"{val} ({delta:+d})"

        latest_id = self._history_snapshots[-1].id if self._history_snapshots else None

        # Newest matching day on top by default
        for row_idx, snap in enumerate(reversed(filtered)):
            prev_snap = self._history_prev_map[snap.id]
            diff = compute_snapshot_diff(prev_snap, snap)
            summary_text = format_diff_summary(diff)
            fert_text = f"{snap.fert_count}/{snap.living_count} ({snap.fert_pct:.1f}%)"

            date_item = _SortableItem(
                snap.date_label,
                sort_key=snap.sort_key,
                color=COLOR_WHITE,
                bold=(snap.id == latest_id),
            )
            date_item.setData(ROLE_SNAPSHOT_ID, snap.id)

            tbl.insertRow(row_idx)
            tbl.setItem(row_idx, 0, date_item)
            tbl.setItem(
                row_idx,
                1,
                _SortableItem(
                    fmt_with_delta(snap.living_count, diff.living_delta if diff else None),
                    sort_key=snap.living_count,
                    color=COLOR_WHITE,
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                row_idx,
                2,
                _SortableItem(
                    fmt_with_delta(snap.ready_count, diff.ready_delta if diff else None),
                    sort_key=snap.ready_count,
                    color=COLOR_GREEN if snap.ready_count else COLOR_DIM,
                    bold=bool(snap.ready_count),
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                row_idx,
                3,
                _SortableItem(
                    fert_text,
                    sort_key=snap.fert_pct,
                    color=COLOR_MAGENTA if snap.fert_count else COLOR_DIM,
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                row_idx,
                4,
                _SortableItem(
                    str(snap.dry_count),
                    sort_key=snap.dry_count,
                    color=COLOR_YELLOW if snap.dry_count else COLOR_DIM,
                    bold=bool(snap.dry_count),
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                row_idx,
                5,
                _SortableItem(
                    fmt_with_delta(snap.dead_count, diff.dead_delta if diff else None),
                    sort_key=snap.dead_count,
                    color=COLOR_RED if snap.dead_count else COLOR_DIM,
                    bold=bool(snap.dead_count),
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                row_idx,
                6,
                _SortableItem(
                    str(snap.wither_risk),
                    sort_key=snap.wither_risk,
                    color=COLOR_RED if snap.wither_risk else COLOR_DIM,
                    bold=bool(snap.wither_risk),
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            if diff is None:
                summary_color = COLOR_DIM
            elif diff.dead_delta > 0 or diff.wither_delta > 0:
                summary_color = COLOR_RED
            elif diff.dry_delta > 0 or diff.days_elapsed > 1:
                summary_color = COLOR_YELLOW
            else:
                summary_color = COLOR_CYAN

            tbl.setItem(
                row_idx,
                7,
                _SortableItem(
                    summary_text,
                    sort_key=summary_text.lower(),
                    color=summary_color,
                    tooltip=summary_text if diff is not None else None,
                ),
            )

        self._apply_saved_sort("history", tbl)

        target_row = 0 if tbl.rowCount() > 0 else -1
        if target_selected_id is not None:
            for r in range(tbl.rowCount()):
                it = tbl.item(r, 0)
                if it is not None and it.data(ROLE_SNAPSHOT_ID) == target_selected_id:
                    target_row = r
                    break

        if target_row >= 0:
            tbl.selectRow(target_row)
        tbl.blockSignals(False)

        total = len(self._history_snapshots)
        shown = len(filtered)
        if shown == 0:
            self.history_count_lbl.setText(
                f"0 of {total} day{'s' if total != 1 else ''}" if total else "0 days"
            )
        elif is_all_time:
            self.history_count_lbl.setText(f"{shown} day{'s' if shown != 1 else ''}")
        else:
            self.history_count_lbl.setText(f"{shown} of {total} day{'s' if total != 1 else ''}")

        stats = compute_period_stats(filtered)
        self.history_period_lbl.setText(_format_history_period_html(stats, is_all_time, total))

        self._on_history_selection_changed()
        if shown == 0 and total > 0:
            self.history_diff_lbl.setText(
                "<span style='color:#8b95a5'>No recorded days match the selected Year / Season filter.</span>"
            )

    def _on_history_selection_changed(self) -> None:
        selected = self.history_table.selectedItems()
        if not selected:
            self._history_selected_snap = None
            self._history_selected_crop_rows = []
            self._history_filtered_crop_rows = []
            self.history_detail_title.setText("Day Details")
            self.history_diff_lbl.setText(
                "<span style='color:#8b95a5'>Select a day above to view details and changes.</span>"
            )
            self.history_crops_loc_combo.blockSignals(True)
            self.history_crops_loc_combo.clear()
            self.history_crops_loc_combo.addItem("All Locations")
            self.history_crops_loc_combo.blockSignals(False)
            self.history_crops_table.setRowCount(0)
            self.history_crops_count_lbl.setText("0 rows")
            self._update_history_export_state()
            return

        item0 = self.history_table.item(selected[0].row(), 0)
        snap_id = item0.data(ROLE_SNAPSHOT_ID) if item0 is not None else None
        snap = next((s for s in self._history_snapshots if s.id == snap_id), None)
        if snap is None:
            return

        prev_snap = self._history_prev_map.get(snap.id)
        diff = compute_snapshot_diff(prev_snap, snap)
        self.history_detail_title.setText(f"Details — {snap.date_label}")

        if prev_snap is None or diff is None:
            self.history_diff_lbl.setText(
                "<span style='color:#9ca3af'>First recorded snapshot for this farm. "
                "Keep playing and sleep in-game to compare future days automatically.</span>"
            )
        else:
            gap_html = ""
            if diff.days_elapsed > 1:
                missed = diff.days_elapsed - 1
                day_word = "day" if missed == 1 else "days"
                gap_html = (
                    f" <span style='color:#facc15'>({diff.days_elapsed} days later — "
                    f"{missed} {day_word} not recorded)</span>"
                )
            lines: List[str] = [
                f"<b>Compared to {html.escape(prev_snap.date_label)}</b>{gap_html}<b>:</b>  "
                f"Living <b>{diff.living_delta:+d}</b>  •  "
                f"Ready <b>{diff.ready_delta:+d}</b>  •  "
                f"Fertilized <b>{diff.fert_delta:+d}</b>  •  "
                f"Dry <b>{diff.dry_delta:+d}</b>  •  "
                f"Dead <b>{diff.dead_delta:+d}</b>  •  "
                f"Wither <b>{diff.wither_delta:+d}</b>"
            ]
            if diff.crop_deltas:
                crops_html = ", ".join(
                    f"<span style='color:{'#3ddc84' if d > 0 else '#facc15'}'>{d:+d}</span> {html.escape(name)}"
                    for name, d in diff.crop_deltas
                )
                lines.append(f"<b>Living crops:</b> {crops_html}")
            if diff.dead_crop_deltas:
                dead_html = ", ".join(
                    f"<span style='color:#f87171'>{d:+d}</span> {html.escape(name)}"
                    for name, d in diff.dead_crop_deltas
                )
                lines.append(f"<b>Dead crops:</b> {dead_html}")
            if diff.fert_deltas:
                fert_html = ", ".join(
                    f"<span style='color:#c084fc'>{d:+d}</span> {html.escape(name)}"
                    for name, d in diff.fert_deltas
                )
                lines.append(f"<b>Fertilizers:</b> {fert_html}")
            self.history_diff_lbl.setText("<br>".join(lines))

        try:
            rows = self._history.get_snapshot_crops(snap.id)
        except Exception as exc:
            self.statusBar().showMessage(f"Failed to load crop rows: {exc}", 5000)
            return

        self._history_selected_snap = snap
        self._history_selected_crop_rows = rows

        prev_loc = self.history_crops_loc_combo.currentText()
        locs = sorted({cr.location_label for cr in rows})
        self.history_crops_loc_combo.blockSignals(True)
        self.history_crops_loc_combo.clear()
        self.history_crops_loc_combo.addItem("All Locations")
        for loc in locs:
            self.history_crops_loc_combo.addItem(loc)
        l_idx = self.history_crops_loc_combo.findText(prev_loc)
        self.history_crops_loc_combo.setCurrentIndex(l_idx if l_idx >= 0 else 0)
        self.history_crops_loc_combo.blockSignals(False)

        self._render_history_crops_table()

    def _render_history_crops_table(self) -> None:
        loc_filter = self.history_crops_loc_combo.currentText()
        query = self.history_crops_search.text().strip().lower()
        all_rows = self._history_selected_crop_rows
        filtered = [
            cr for cr in all_rows if _matches_history_crop_filter(cr, loc_filter, query)
        ]
        self._history_filtered_crop_rows = filtered

        tbl = self.history_crops_table
        tbl.setRowCount(0)
        for r_idx, cr in enumerate(filtered):
            if cr.dead:
                status_text = "DEAD"
                status_color = COLOR_RED
                status_sort = (2, 9999, cr.crop_name.lower())
                status_bold = True
            elif cr.days_left == 0:
                status_text = f"{cr.harvest_date} — READY"
                status_color = COLOR_GREEN
                status_sort = (0, 0, cr.crop_name.lower())
                status_bold = True
            else:
                d = cr.days_left or 0
                status_text = f"{cr.harvest_date} ({d}d left)"
                status_color = COLOR_CYAN
                status_sort = (1, d, cr.crop_name.lower())
                status_bold = False

            fert_details = cr.fert_summary if cr.fert_summary else "no fertilizer"
            if cr.wither_risk:
                fert_details = f"WITHER RISK! • {fert_details}"

            tbl.insertRow(r_idx)
            tbl.setItem(r_idx, 0, _SortableItem(cr.location_label, color=COLOR_CYAN))
            tbl.setItem(r_idx, 1, _SortableItem(cr.crop_name, color=COLOR_WHITE, bold=True))
            tbl.setItem(
                r_idx,
                2,
                _SortableItem(
                    str(cr.qty),
                    sort_key=cr.qty,
                    color=COLOR_WHITE if not cr.dead else COLOR_RED,
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                r_idx,
                3,
                _SortableItem(status_text, sort_key=status_sort, color=status_color, bold=status_bold),
            )
            tbl.setItem(
                r_idx,
                4,
                _SortableItem(
                    str(cr.fert_count),
                    sort_key=cr.fert_count,
                    color=COLOR_MAGENTA if cr.fert_count else COLOR_DIM,
                    bold=bool(cr.fert_count),
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                r_idx,
                5,
                _SortableItem(
                    str(cr.dry_count),
                    sort_key=cr.dry_count,
                    color=COLOR_YELLOW if cr.dry_count else COLOR_DIM,
                    bold=bool(cr.dry_count),
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                r_idx,
                6,
                _SortableItem(
                    fert_details,
                    sort_key=fert_details.lower(),
                    color=COLOR_RED if cr.wither_risk else (COLOR_MAGENTA if cr.fert_summary else COLOR_DIM),
                    bold=cr.wither_risk,
                ),
            )

        self._apply_saved_sort("history_crops", tbl)

        total = len(all_rows)
        shown = len(filtered)
        if total == 0:
            self.history_crops_count_lbl.setText("0 rows")
        elif shown == total:
            self.history_crops_count_lbl.setText(f"{total} row{'s' if total != 1 else ''}")
        else:
            self.history_crops_count_lbl.setText(f"{shown} of {total} rows")

        self._update_history_export_state()

    def _update_history_export_state(self) -> None:
        has_days = bool(self._history_filtered_snapshots)
        has_crops = self._history_selected_snap is not None and bool(self._history_filtered_crop_rows)
        self._export_days_action.setEnabled(has_days)
        self._export_crops_action.setEnabled(has_crops)
        crop_filtered = (
            self.history_crops_loc_combo.currentText() != "All Locations"
            or bool(self.history_crops_search.text().strip())
        )
        self._export_crops_action.setText(
            "Selected Day Crops (Filtered)..." if crop_filtered else "Selected Day Crops..."
        )
        self.history_export_btn.setEnabled(has_days or has_crops)
        if hasattr(self, "history_compare_btn"):
            self.history_compare_btn.setEnabled(len(self._history_snapshots) >= 2)

    def _on_history_context_menu(self, pos: QPoint, menu_pos: Optional[QPoint] = None) -> None:
        item = self.history_table.itemAt(pos)
        if item is None:
            return
        row = item.row()
        self.history_table.selectRow(row)
        item0 = self.history_table.item(row, 0)
        snap_id = item0.data(ROLE_SNAPSHOT_ID) if item0 is not None else None
        snap = next((s for s in self._history_snapshots if s.id == snap_id), None)
        if snap is None:
            return

        menu = QMenu(self)
        delete_action = menu.addAction(f"Delete Snapshot ({snap.date_label})...")
        global_pos = menu_pos if menu_pos is not None else self.history_table.viewport().mapToGlobal(pos)
        chosen = menu.exec(global_pos)
        if chosen == delete_action:
            self._confirm_delete_snapshot(snap)

    def _confirm_delete_snapshot(self, snap: SnapshotSummary) -> None:
        target_save_key = self._current_save_key
        extra_note = ""
        if self._latest_report_date == (snap.year, snap.season, snap.day):
            extra_note = (
                "\n\nNote: This matches the day currently loaded from your save file. "
                "Refreshing or reloading the save will record it again."
            )
        reply = QMessageBox.warning(
            self,
            "Delete Snapshot",
            f"Delete snapshot for {snap.date_label}?\n\n"
            "This permanently removes this day and its crop/fertilizer records from history.db. "
            "Neighboring day diffs will be recalculated automatically."
            f"{extra_note}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        fallback_id: Optional[int] = None
        tbl = self.history_table
        current_row = -1
        for r in range(tbl.rowCount()):
            it = tbl.item(r, 0)
            if it is not None and it.data(ROLE_SNAPSHOT_ID) == snap.id:
                current_row = r
                break
        if current_row >= 0:
            if current_row + 1 < tbl.rowCount():
                fb_item = tbl.item(current_row + 1, 0)
            elif current_row - 1 >= 0:
                fb_item = tbl.item(current_row - 1, 0)
            else:
                fb_item = None
            if fb_item is not None and isinstance(fb_item.data(ROLE_SNAPSHOT_ID), int):
                fallback_id = int(fb_item.data(ROLE_SNAPSHOT_ID))

        try:
            deleted = self._history.delete_snapshot(snap.id)
        except Exception as exc:
            QMessageBox.critical(self, "Delete Failed", f"Could not delete snapshot:\n{exc}")
            return

        if not deleted:
            self.statusBar().showMessage(f"Snapshot for {snap.date_label} was already removed.", 4000)
            return

        if self._current_save_key == target_save_key:
            self._render_history_tab(
                self._current_farm_label,
                is_old_backup=self._current_is_old_backup,
                preferred_snapshot_id=fallback_id,
            )
        self.statusBar().showMessage(f"Deleted snapshot: {snap.date_label}", 4000)

    def _open_compare_days_dialog(self) -> None:
        snaps = sorted(self._history_snapshots, key=lambda s: s.sort_key)
        if len(snaps) < 2:
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("Compare Two Days")
        dlg.resize(680, 480)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        pick_row = QHBoxLayout()
        pick_row.setSpacing(8)
        cb_a = _ChevronComboBox()
        cb_b = _ChevronComboBox()
        for sn in snaps:
            cb_a.addItem(sn.date_label, sn.id)
            cb_b.addItem(sn.date_label, sn.id)

        # Default: Day A = older, Day B = newer (selected or latest)
        sel_id = self._history_selected_snap.id if self._history_selected_snap is not None else snaps[-1].id
        idx_b = cb_b.findData(sel_id)
        if idx_b <= 0:
            idx_b = len(snaps) - 1
        idx_a = max(0, idx_b - 1)
        cb_a.setCurrentIndex(idx_a)
        cb_b.setCurrentIndex(idx_b)

        swap_btn = QPushButton("⇄")
        swap_btn.setFixedWidth(36)
        swap_btn.setToolTip("Swap Day A and Day B")

        pick_row.addWidget(QLabel("Day A:"))
        pick_row.addWidget(cb_a, 1)
        pick_row.addWidget(swap_btn)
        pick_row.addWidget(QLabel("Day B:"))
        pick_row.addWidget(cb_b, 1)
        layout.addLayout(pick_row)

        summ_box = QFrame()
        summ_box.setObjectName("info-box")
        summ_l = QVBoxLayout(summ_box)
        summ_l.setContentsMargins(12, 9, 12, 9)
        summ_lbl = QLabel("")
        summ_lbl.setTextFormat(Qt.TextFormat.RichText)
        summ_lbl.setWordWrap(True)
        summ_l.addWidget(summ_lbl)
        layout.addWidget(summ_box)

        tbl = QTableWidget(0, 4)
        tbl.setHorizontalHeaderLabels(["Metric / Crop", "Day A", "Day B", "Delta"])
        tbl.setAlternatingRowColors(True)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.verticalHeader().setVisible(False)
        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 3):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(tbl, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        snap_by_id = {sn.id: sn for sn in snaps}

        def _refresh() -> None:
            a = snap_by_id.get(cb_a.currentData())
            b = snap_by_id.get(cb_b.currentData())
            if a is None or b is None:
                return
            diff = compute_snapshot_diff(a, b)
            gap = abs(diff.days_elapsed)
            gap_txt = f" ({gap}d span)" if gap != 1 else " (1d span)"

            money_d = b.money - a.money
            earned_d = b.total_money_earned - a.total_money_earned
            ev_d = b.crop_ev - a.crop_ev
            lvl_d = b.farming_level - a.farming_level
            water_a = ((a.living_count - a.dry_count) / a.living_count * 100.0) if a.living_count else 0.0
            water_b = ((b.living_count - b.dry_count) / b.living_count * 100.0) if b.living_count else 0.0
            water_d = water_b - water_a
            fert_d_pct = b.fert_pct - a.fert_pct

            # Smart headline
            bits = []
            if earned_d > 0:
                bits.append(f"earned <b style='color:#3ddc84'>+{earned_d:,}g</b>")
            if ev_d != 0:
                c = "#3ddc84" if ev_d > 0 else "#facc15"
                bits.append(f"crop value <b style='color:{c}'>{ev_d:+,.0f}g</b>")
            if diff.living_delta != 0:
                bits.append(f"<b>{diff.living_delta:+d}</b> living crops")
            if diff.dead_delta > 0:
                bits.append(f"<b style='color:#f87171'>+{diff.dead_delta}</b> dead")
            if lvl_d > 0:
                bits.append(f"Farming Lv <b style='color:#3ddc84'>+{lvl_d}</b>")
            headline = ", ".join(bits) if bits else "no major changes recorded"

            summ_lbl.setText(
                f"<b>{html.escape(a.date_label)}</b> → <b>{html.escape(b.date_label)}</b>"
                f"<span style='color:#56d4dd'>{gap_txt}</span><br>"
                f"<span style='color:#cbd5e1'>Summary: {headline}</span>"
            )

            rows = []
            # Financial & value (always shown if either day has data)
            if a.money or b.money:
                rows.append(("Money", f"{a.money:,}g", f"{b.money:,}g", f"{money_d:+,}g", money_d, COLOR_GREEN if money_d > 0 else COLOR_YELLOW))
            if a.total_money_earned or b.total_money_earned:
                rows.append(("Total Earned", f"{a.total_money_earned:,}g", f"{b.total_money_earned:,}g", f"{earned_d:+,}g", earned_d, COLOR_GREEN if earned_d > 0 else COLOR_DIM))
            if a.crop_ev or b.crop_ev:
                rows.append(("Crop Value (EV)", f"{a.crop_ev:,.0f}g", f"{b.crop_ev:,.0f}g", f"{ev_d:+,.0f}g", ev_d, COLOR_GREEN if ev_d > 0 else COLOR_YELLOW))

            # Core farm state
            rows.append(("Living Crops", str(a.living_count), str(b.living_count), f"{diff.living_delta:+d}", diff.living_delta, COLOR_GREEN if diff.living_delta > 0 else COLOR_YELLOW))
            rows.append(("Ready Now", str(a.ready_count), str(b.ready_count), f"{diff.ready_delta:+d}", diff.ready_delta, COLOR_GREEN if diff.ready_delta > 0 else COLOR_DIM))
            if a.living_count or b.living_count:
                rows.append(("Fertilized %", f"{a.fert_pct:.0f}%", f"{b.fert_pct:.0f}%", f"{fert_d_pct:+.0f}%", fert_d_pct, COLOR_MAGENTA if fert_d_pct != 0 else COLOR_DIM))
                rows.append(("Watered %", f"{water_a:.0f}%", f"{water_b:.0f}%", f"{water_d:+.0f}%", water_d, COLOR_GREEN if water_d > 0 else (COLOR_YELLOW if water_d < 0 else COLOR_DIM)))
            if a.dead_count or b.dead_count:
                rows.append(("Dead Crops", str(a.dead_count), str(b.dead_count), f"{diff.dead_delta:+d}", diff.dead_delta, COLOR_RED if diff.dead_delta > 0 else COLOR_GREEN))
            if lvl_d != 0:
                rows.append(("Farming Level", str(a.farming_level), str(b.farming_level), f"{lvl_d:+d}", lvl_d, COLOR_GREEN if lvl_d > 0 else COLOR_DIM))

            # Machines delta (only changed ones)
            m_keys = sorted(set((a.machines or {}).keys()) | set((b.machines or {}).keys()))
            for mk in m_keys:
                va_m = (a.machines or {}).get(mk, 0)
                vb_m = (b.machines or {}).get(mk, 0)
                if vb_m != va_m:
                    rows.append((f"Machine: {mk}", str(va_m), str(vb_m), f"{vb_m - va_m:+d}", vb_m - va_m, COLOR_CYAN))

            # Crop deltas
            for name, d in diff.crop_deltas:
                cnt_a = sum(v for (_loc, _cn), v in a.living_by_crop.items() if (_cn if _loc == "Farm" else f"{_loc} • {_cn}") == name)
                cnt_b = sum(v for (_loc, _cn), v in b.living_by_crop.items() if (_cn if _loc == "Farm" else f"{_loc} • {_cn}") == name)
                rows.append((f"Crop: {name}", str(cnt_a), str(cnt_b), f"{d:+d}", d, COLOR_GREEN if d > 0 else COLOR_YELLOW))

            tbl.setRowCount(len(rows))
            for r_i, (lab, va, vb, d_txt, d_val, col) in enumerate(rows):
                tbl.setItem(r_i, 0, _SortableItem(lab, r_i, COLOR_WHITE))
                tbl.setItem(r_i, 1, _SortableItem(va, va, COLOR_SUBTLE, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
                tbl.setItem(r_i, 2, _SortableItem(vb, vb, COLOR_WHITE, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
                tbl.setItem(r_i, 3, _SortableItem(d_txt, d_val, col if d_val != 0 else COLOR_DIM, bold=(d_val != 0), align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))

        def _swap() -> None:
            ia, ib = cb_a.currentIndex(), cb_b.currentIndex()
            cb_a.blockSignals(True); cb_b.blockSignals(True)
            cb_a.setCurrentIndex(ib); cb_b.setCurrentIndex(ia)
            cb_a.blockSignals(False); cb_b.blockSignals(False)
            _refresh()

        cb_a.currentIndexChanged.connect(lambda _: _refresh())
        cb_b.currentIndexChanged.connect(lambda _: _refresh())
        swap_btn.clicked.connect(_swap)
        _refresh()
        dlg.exec()

    def _export_history_days_csv(self) -> None:
        snapshots = self._history_filtered_snapshots
        if not snapshots:
            return
        sel_year = self.history_year_combo.currentData()
        sel_season = self.history_season_combo.currentData()
        scope_parts: List[str] = []
        if sel_year is not None:
            scope_parts.append(f"y{sel_year}")
        if sel_season is not None:
            scope_parts.append(str(sel_season))
        scope = "_".join(scope_parts) if scope_parts else "all_time"
        default_name = f"{_safe_filename_slug(self._current_save_key or 'history')}_{scope}.csv"

        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Export Filtered Days Summary to CSV",
            str(self._last_export_dir / default_name),
            "CSV Files (*.csv);;All Files (*)",
        )
        if not chosen:
            return

        out_path = Path(chosen)
        self._last_export_dir = out_path.parent
        try:
            count = export_snapshots_csv(out_path, snapshots, self._history_prev_map)
        except OSError as exc:
            QMessageBox.warning(self, "Export Failed", f"Could not write CSV file:\n{exc}")
            return

        self.statusBar().showMessage(f"Exported {count} day(s) to {out_path.name}", 5000)

    def _export_history_crops_csv(self) -> None:
        snap = self._history_selected_snap
        rows = self._history_filtered_crop_rows
        if snap is None or not rows:
            return
        crop_filtered = (
            self.history_crops_loc_combo.currentText() != "All Locations"
            or bool(self.history_crops_search.text().strip())
        )
        suffix = "_crops_filtered" if crop_filtered else "_crops"
        default_name = (
            f"{_safe_filename_slug(self._current_save_key or 'history')}"
            f"_{snap.season}{snap.day}_y{snap.year}{suffix}.csv"
        )

        chosen, _ = QFileDialog.getSaveFileName(
            self,
            f"Export Crops for {snap.date_label} to CSV",
            str(self._last_export_dir / default_name),
            "CSV Files (*.csv);;All Files (*)",
        )
        if not chosen:
            return

        out_path = Path(chosen)
        self._last_export_dir = out_path.parent
        try:
            count = export_crop_rows_csv(out_path, snap, rows)
        except OSError as exc:
            QMessageBox.warning(self, "Export Failed", f"Could not write CSV file:\n{exc}")
            return

        self.statusBar().showMessage(
            f"Exported {count} crop row(s) for {snap.date_label} to {out_path.name}", 5000
        )
    def _build_analytics_tab(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget()
        content.setObjectName("analytics-tab")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        controls_card = QFrame()
        controls_card.setObjectName("info-box")
        cl = QHBoxLayout(controls_card)
        cl.setContentsMargins(12, 8, 12, 8)
        cl.setSpacing(12)

        cl.addWidget(QLabel("Buff:"))
        self.an_buff_combo = _ChevronComboBox()
        for b in range(5):
            self.an_buff_combo.addItem(f"+{b} Farming", b)
        self.an_buff_combo.currentIndexChanged.connect(self._render_analytics_tab)
        cl.addWidget(self.an_buff_combo)

        self.an_tiller_chk = QCheckBox("Tiller (+10%)")
        self.an_artisan_chk = QCheckBox("Artisan (+40%)")
        self.an_botanist_chk = QCheckBox("Botanist (Iridium Forage)")
        self.an_fert_cost_chk = QCheckBox("Include Fertilizer Cost")
        self.an_fert_cost_chk.setChecked(True)
        self.an_regrow_sunk_chk = QCheckBox("Regrow Seed Sunk (0g)")
        for chk in (
            self.an_tiller_chk,
            self.an_artisan_chk,
            self.an_botanist_chk,
            self.an_fert_cost_chk,
            self.an_regrow_sunk_chk,
        ):
            chk.toggled.connect(self._render_analytics_tab)
            cl.addWidget(chk)
        cl.addStretch(1)
        layout.addWidget(controls_card)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)
        self.kpi_an_ev = _KpiCard("Gross EV (Best)")
        self.kpi_an_net = _KpiCard("Net Profit / ROI")
        self.kpi_an_ready = _KpiCard("Ready Today EV")
        self.kpi_an_uplift = _KpiCard("Artisan Uplift")
        self.kpi_an_luck = _KpiCard("Daily Luck")
        for c in (self.kpi_an_ev, self.kpi_an_net, self.kpi_an_ready, self.kpi_an_uplift, self.kpi_an_luck):
            kpi_row.addWidget(c, 1)
        layout.addLayout(kpi_row)

        self.an_machines_lbl = QLabel("")
        self.an_machines_lbl.setWordWrap(True)
        layout.addWidget(self.an_machines_lbl)

        p_title = QLabel("Crop Profitability & Processing Comparison (Raw vs Keg vs Jar vs Dehydrator)")
        p_title.setObjectName("section-title")
        layout.addWidget(p_title)
        self.an_profit_table = self._make_table(
            "analytics",
            [
                "Location", "Crop", "Qty", "Cost Basis", "Raw EV",
                "Keg EV", "Jar EV", "Dehydrator EV", "Best Strategy",
                "Net Profit", "ROI %", "Quality % (N/S/G/I)",
            ],
            stretch_col=5,
        )
        self.an_profit_table.setMinimumHeight(240)
        layout.addWidget(self.an_profit_table)

        f_title = QLabel("Harvest Value Forecast")
        f_title.setObjectName("section-title")
        layout.addWidget(f_title)
        self.an_forecast_table = self._make_table(
            "forecast",
            ["Window", "Tiles", "Cost Basis", "Raw EV", "Best EV", "Net (Best)"],
            stretch_col=0,
        )
        self.an_forecast_table.setMinimumHeight(140)
        layout.addWidget(self.an_forecast_table)

        layout.addStretch(1)
        scroll.setWidget(content)
        return scroll

    def _current_analytics_opts(self) -> AnalyticsOptions:
        rep = self._latest_report
        return AnalyticsOptions(
            farming_level=rep.farming_level if rep else 0,
            foraging_level=rep.foraging_level if rep else 0,
            food_buff=int(self.an_buff_combo.currentData() or 0),
            has_tiller=self.an_tiller_chk.isChecked(),
            has_artisan=self.an_artisan_chk.isChecked(),
            has_botanist=self.an_botanist_chk.isChecked(),
            include_fertilizer_cost=self.an_fert_cost_chk.isChecked(),
            regrow_seed_is_sunk=self.an_regrow_sunk_chk.isChecked(),
        )

    def _sync_analytics_controls_from_report(self, report: SaveReport) -> None:
        for chk, val in (
            (self.an_tiller_chk, report.has_tiller),
            (self.an_artisan_chk, report.has_artisan),
            (self.an_botanist_chk, report.has_botanist),
        ):
            chk.blockSignals(True)
            chk.setChecked(val)
            chk.blockSignals(False)

    def _render_analytics_tab(self) -> None:
        rep = self._latest_report
        if rep is None:
            return
        summary = analyze_report(rep, self._current_analytics_opts())

        self.kpi_an_ev.update_card(f"{summary.total_best_ev:,.0f}g", f"Raw: {summary.total_raw_ev:,.0f}g")
        roi_txt = f"{summary.overall_roi_pct:+.1f}% ROI" if summary.overall_roi_pct is not None else "No seed cost"
        self.kpi_an_net.update_card(
            f"{summary.total_net_best:,.0f}g",
            roi_txt,
            variant="ok" if summary.total_net_best >= 0 else "danger",
            accent="ok" if summary.total_net_best >= 0 else "danger",
        )
        self.kpi_an_ready.update_card(
            f"{summary.ready_best_ev:,.0f}g",
            f"{summary.ready_tiles} tiles ready (Raw: {summary.ready_raw_ev:,.0f}g)",
            variant="ok" if summary.ready_tiles else "",
            accent="ok" if summary.ready_tiles else "",
        )
        self.kpi_an_uplift.update_card(
            f"+{summary.artisan_uplift:,.0f}g",
            "processing vs raw",
            variant="fert",
            accent="fert",
        )
        self.kpi_an_luck.update_card(
            f"{summary.daily_luck:+.3f}",
            f"{summary.daily_luck_tier} (no effect on crop quality)",
        )

        if summary.artisan_machines:
            m_parts = [f"<b>{html.escape(k)}:</b> {v}" for k, v in sorted(summary.artisan_machines.items())]
            extra = f" • Empty fert tiles cost: <b>{summary.empty_fert_cost:,.0f}g</b>" if summary.empty_fert_cost > 0 else ""
            self.an_machines_lbl.setText("<b>Detected Machines:</b> " + "  •  ".join(m_parts) + extra)
        else:
            self.an_machines_lbl.setText("<span style='color:#8b95a5'>No Keg / Preserves Jar / Dehydrator / Cask detected.</span>")

        # جدول الربحية
        self.an_profit_table.setRowCount(len(summary.rows))
        for r_idx, row in enumerate(summary.rows):
            qp = row.avg_probs
            vals = [
                (row.location_label, row.location_label),
                (row.crop_name, row.crop_name),
                (str(row.qty), row.qty),
                (f"{row.cost_basis:,.0f}g", row.cost_basis),
                (f"{row.raw_ev:,.0f}g", row.raw_ev),
                (f"{row.keg_ev:,.0f}g" if row.keg_ev is not None else "—", row.keg_ev or -1.0),
                (f"{row.jar_ev:,.0f}g" if row.jar_ev is not None else "—", row.jar_ev or -1.0),
                (f"{row.dehydrator_ev:,.0f}g" if row.dehydrator_ev is not None else "—", row.dehydrator_ev or -1.0),
                (row.best_strategy, row.best_strategy),
                (f"{row.net_profit:,.0f}g", row.net_profit),
                (f"{row.roi_pct:+.1f}%" if row.roi_pct is not None else "—", row.roi_pct if row.roi_pct is not None else -1e9),
                (f"{qp.normal*100:.0f}/{qp.silver*100:.0f}/{qp.gold*100:.0f}/{qp.iridium*100:.0f}%", qp.gold + qp.iridium),
            ]
            for c_idx, (txt, sort_val) in enumerate(vals):
                self.an_profit_table.setItem(r_idx, c_idx, _SortableItem(txt, sort_val))

        self.an_forecast_table.setRowCount(len(summary.forecasts))
        for r_idx, b in enumerate(summary.forecasts):
            vals = [
                (b.label, r_idx),
                (str(b.tile_count), b.tile_count),
                (f"{b.cost_basis:,.0f}g", b.cost_basis),
                (f"{b.raw_ev:,.0f}g", b.raw_ev),
                (f"{b.best_ev:,.0f}g", b.best_ev),
                (f"{b.net_best:,.0f}g", b.net_best),
            ]
            for c_idx, (txt, sort_val) in enumerate(vals):
                self.an_forecast_table.setItem(r_idx, c_idx, _SortableItem(txt, sort_val))
        self._apply_saved_sort("forecast", self.an_forecast_table)

    def _on_log_harvest_clicked(self) -> None:
        rep = self._latest_report
        if rep is None or self._current_save_key is None:
            return
        crop = self.rng_crop_combo.currentText()
        fert_raw = self.rng_fert_combo.currentText()
        fert = None if fert_raw == "None" else fert_raw
        opts = self._current_analytics_opts()
        res = evaluate_harvest_rng(
            crop, fert,
            self.rng_n.value(), self.rng_s.value(), self.rng_g.value(), self.rng_i.value(),
            opts,
        )
        if res.total_rolled_items <= 0:
            self.rng_result_lbl.setText("<span style='color:#facc15'>Enter at least 1 harvested crop.</span>")
            return
        self._history.record_harvest_log(
            self._current_save_key, rep.farm_label, rep.player_name, rep.version,
            year=rep.year, season=rep.season, day=rep.day,
            crop_name=crop, fertilizer=fert_raw, farming_level=opts.effective_farming_level,
            n_normal=self.rng_n.value(), n_silver=self.rng_s.value(),
            n_gold=self.rng_g.value(), n_iridium=self.rng_i.value(),
            expected_val=res.expected_value, realized_val=res.realized_value,
            z_score=res.z_score, rng_score=res.rng_score,
        )
        color = "#3ddc84" if res.rng_score >= 60 else ("#f87171" if res.rng_score < 40 else "#56d4dd")
        self.rng_result_lbl.setText(
            f"<b>{html.escape(crop)}</b> ({res.total_rolled_items} crops) — "
            f"Expected: <b>{res.expected_value:,.0f}g</b> • Realized: <b>{res.realized_value:,.0f}g</b> "
            f"({res.value_delta:+,.0f}g / {res.value_delta_pct:+.1f}%) • "
            f"Z: <b>{res.z_score:+.2f}</b> • RNG Score: <b style='color:{color}'>{res.rng_score:.1f}/100 ({res.verdict})</b>"
        )

    def _make_table(
        self,
        table_key: str,
        headers: List[str],
        stretch_col: int,
        progress_col: Optional[int] = None,
        fixed_widths: Optional[Dict[int, int]] = None,
    ) -> QTableWidget:
        tbl = _NoChainTableWidget(0, len(headers))
        tbl.setHorizontalHeaderLabels(headers)
        tbl.setAlternatingRowColors(True)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.setSortingEnabled(False)
        tbl.setShowGrid(True)

        vheader = tbl.verticalHeader()
        vheader.setVisible(False)
        vheader.setDefaultSectionSize(30)

        header = tbl.horizontalHeader()
        header.setMinimumSectionSize(55)
        header.setHighlightSections(False)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        header.setStretchLastSection(True)

        fixed_widths = fixed_widths or {}
        for col in range(len(headers)):
            if col == stretch_col:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
            elif col in fixed_widths:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                tbl.setColumnWidth(col, fixed_widths[col])
            else:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        if progress_col is not None:
            tbl.setItemDelegateForColumn(progress_col, self._progress_delegate)

        header.sectionClicked.connect(lambda col, k=table_key, t=tbl: self._on_header_clicked(k, t, col))
        return tbl

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+1"), self, activated=lambda: self.tabs.setCurrentIndex(0))
        QShortcut(QKeySequence("Ctrl+2"), self, activated=lambda: self.tabs.setCurrentIndex(1))
        QShortcut(QKeySequence("Ctrl+3"), self, activated=lambda: self.tabs.setCurrentIndex(2))
        QShortcut(QKeySequence("Ctrl+4"), self, activated=lambda: self.tabs.setCurrentIndex(3))
        QShortcut(QKeySequence("F5"), self, activated=self._on_refresh_clicked)
        QShortcut(QKeySequence("Ctrl+R"), self, activated=self._on_refresh_clicked)
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self._on_browse_clicked)
        QShortcut(QKeySequence("Ctrl+Q"), self, activated=self._quit_app)

    # ===== System Tray =====

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        tray = QSystemTrayIcon(self._app_icon, self)
        tray.setToolTip("Stardew Crop Tracker")

        menu = QMenu(self)

        open_action = QAction("Open Tracker", self)
        open_font = open_action.font()
        open_font.setBold(True)
        open_action.setFont(open_font)
        open_action.triggered.connect(self._restore_window)
        menu.addAction(open_action)

        history_action = QAction("Open History Tab", self)
        history_action.triggered.connect(self._open_history_from_tray)
        menu.addAction(history_action)

        refresh_action = QAction("Refresh Now", self)
        refresh_action.triggered.connect(self._on_refresh_clicked)
        menu.addAction(refresh_action)

        menu.addSeparator()

        self._tray_status_action = QAction("No save loaded", self)
        self._tray_status_action.setEnabled(False)
        menu.addAction(self._tray_status_action)

        menu.addSeparator()

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit_app)
        menu.addAction(quit_action)

        if sys.platform == "win32":
            menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.FramelessWindowHint)
            menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._tray_menu = menu
        if sys.platform != "win32":
            tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray_icon = tray

        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)

    def _update_tray_info(self, report: SaveReport) -> None:
        if self._tray_icon is None:
            return
        season_title = report.season.title()
        date_str = f"{season_title} {report.day}, Year {report.year}"
        watching_str = "Live Watching" if self._watcher is not None else "Watch Paused"
        tip = (
            f"Stardew Crop Tracker — {report.farm_label}\n"
            f"{date_str} • {report.ready_count} ready • {report.dry_count} dry ({watching_str})"
        )
        self._tray_icon.setToolTip(tip[:127])
        if self._tray_status_action is not None:
            self._tray_status_action.setText(f"{report.farm_label} — {date_str}")

    @Slot(QSystemTrayIcon.ActivationReason)
    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_window()
        elif reason == QSystemTrayIcon.ActivationReason.Context and sys.platform == "win32":
            pos = QCursor.pos()
            QTimer.singleShot(0, lambda p=pos: self._show_tray_menu(p))

    def _show_tray_menu(self, cursor_pos: QPoint) -> None:
        if self._cleaned_up or self._tray_menu is None:
            return
        menu = self._tray_menu
        if menu.isVisible():
            menu.close()
            return

        menu.ensurePolished()
        menu_size = menu.sizeHint()

        screen = QApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            geom = screen.geometry()
            x = cursor_pos.x()
            x = max(avail.left() + 6, min(x, avail.right() - menu_size.width() - 6))
            if avail.bottom() < geom.bottom():
                # Anchor cleanly above bottom taskbar so closing ^ overflow leaves no floating gap
                y = avail.bottom() - menu_size.height() - 6
            else:
                y = max(
                    avail.top() + 6,
                    min(
                        cursor_pos.y() - menu_size.height(),
                        avail.bottom() - menu_size.height() - 6,
                    ),
                )
            target_pos = QPoint(x, y)
        else:
            target_pos = cursor_pos

        hwnd = None
        user32 = None
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.PostMessageW.restype = wintypes.BOOL
            hwnd = int(self.winId())
            user32.SetForegroundWindow(hwnd)

        menu.exec(target_pos)

        if user32 is not None and hwnd is not None and not self._cleaned_up:
            user32.PostMessageW(hwnd, 0x0000, 0, 0)

    @Slot()
    def _restore_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @Slot()
    def _open_history_from_tray(self) -> None:
        self._restore_window()
        self.tabs.setCurrentIndex(3)

    @Slot()
    def _quit_app(self) -> None:
        self._force_quit = True
        self.close()
        self._cleanup()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # ===== Save Selection & Watcher Management =====

    def _init_saves(self, initial_save: Optional[Path]) -> None:
        saves = find_save_files()
        if initial_save is not None:
            resolved_initial = initial_save.resolve()
            if all(p.resolve() != resolved_initial for p in saves):
                saves.insert(0, initial_save)
            target = initial_save
        else:
            _ls = Path(__file__).resolve().parent.parent / "data" / "last_save.txt"
            _saved = Path(_ls.read_text(encoding="utf-8").strip()) if _ls.is_file() else None
            if _saved is not None and _saved.is_file():
                if all(p.resolve() != _saved.resolve() for p in saves):
                    saves.insert(0, _saved)
                target = _saved
            elif saves:
                target = saves[0]
            else:
                target = None

        self._populate_save_combo(saves, target)
        if target is not None:
            self._switch_save(target)
        else:
            self._set_live_badge("NO SAVE", "error")
            self.meta_lbl.setText(
                "<span style='color:#facc15'>No Stardew Valley saves were auto-detected.</span> "
                "Click <b>Browse...</b> to choose a save file."
            )
            self.alert_lbl.setText("Waiting for a save file to be selected.")
            self.refresh_btn.setEnabled(False)
            self.statusBar().showMessage("No save files found — use Browse... to open one.")

    def _populate_save_combo(self, saves: List[Path], selected: Optional[Path]) -> None:
        self.save_combo.blockSignals(True)
        self.save_combo.clear()
        selected_idx = -1
        target_res = selected.resolve() if selected is not None else None
        for idx, sp in enumerate(saves):
            label = f"{sp.name}  —  {_format_mtime(sp)}"
            self.save_combo.addItem(label, sp)
            if target_res is not None and sp.resolve() == target_res:
                selected_idx = idx
        if selected_idx >= 0:
            self.save_combo.setCurrentIndex(selected_idx)
        self.save_combo.blockSignals(False)

    def _stop_watcher(self) -> None:
        if self._watcher is not None:
            try:
                self._watcher.stop()
            except Exception:
                pass
            self._watcher = None

    def _clear_displayed_data(self, loading_label: str = "Loading...") -> None:
        self._farm_groups = []
        self._expanded_crops.clear()
        self._current_save_key = None
        self._current_farm_label = ""
        self._current_is_old_backup = False
        self._latest_report_date = None
        self._latest_report = None

        self.setWindowTitle("Stardew Crop Tracker")
        self.farm_title_lbl.setText("Stardew Crop Tracker")
        self.meta_lbl.setText(html.escape(loading_label))
        self.alert_lbl.setText("Waiting for save data...")
        if bool(self.alert_banner.property("oldBackup")):
            self.alert_banner.setProperty("oldBackup", False)
            self.alert_lbl.setProperty("oldBackup", False)
            _repolish(self.alert_banner)
            _repolish(self.alert_lbl)

        for card in (
            self.kpi_living,
            self.kpi_ready,
            self.kpi_fert,
            self.kpi_dry,
            self.kpi_wither,
        ):
            card.update_card("—", "")

        self.fert_summary_lbl.setText(
            "<span style='color:#8b95a5'>No fertilizers loaded yet.</span>"
        )
        self.empty_tiles_box.setVisible(False)
        self.empty_tiles_lbl.setText("")

        self.schedule_table.setRowCount(0)

        self.farm_tree.blockSignals(True)
        self.farm_tree.clear()
        self.farm_tree.blockSignals(False)
        self.farm_count_lbl.setText("0 crops")

        self.farm_loc_combo.blockSignals(True)
        self.farm_loc_combo.clear()
        self.farm_loc_combo.addItem("All Locations")
        self.farm_loc_combo.setVisible(False)
        self.farm_loc_combo.blockSignals(False)

        self.history_season_combo.blockSignals(True)
        self.history_season_combo.setCurrentIndex(0)
        self.history_season_combo.blockSignals(False)
        self._render_history_tab("—")
        self.history_farm_lbl.setText(
            "History snapshots will appear here once a save is loaded."
        )

        if self._tray_icon is not None:
            self._tray_icon.setToolTip("Stardew Crop Tracker")
        if self._tray_status_action is not None:
            self._tray_status_action.setText(loading_label)

    def _switch_save(self, save_path: Path) -> None:
        self._stop_watcher()
        with self._state_lock:
            self._generation += 1
            self._latest_applied_seq = 0
            self._save_path = save_path
            self._latest_report_date = None
            gen = self._generation

        self._clear_displayed_data(f"Loading {save_path.name}...")
        self.refresh_btn.setEnabled(True)
        self._set_live_badge("LOADING", "loading")
        self.statusBar().showMessage(f"Loading {save_path.name}...")

        try:
            watcher = SaveWatcher(save_path, lambda g=gen, p=save_path: self._on_file_changed(g, p))
            watcher.start()
            self._watcher = watcher
        except Exception as exc:
            self.statusBar().showMessage(f"Loaded without live watch: {exc}", 5000)

        self._trigger_async_parse(auto_reloaded=False)

    def _trigger_async_parse(self, auto_reloaded: bool) -> None:
        with self._state_lock:
            if self._closing or self._save_path is None:
                return
            self._parse_seq += 1
            gen = self._generation
            seq = self._parse_seq
            target = self._save_path

        thread = threading.Thread(
            target=self._parse_worker,
            args=(gen, seq, target, auto_reloaded),
            daemon=True,
        )
        thread.start()

    def _on_file_changed(self, gen: int, target: Path) -> None:
        with self._state_lock:
            if self._closing or gen != self._generation:
                return
            self._parse_seq += 1
            seq = self._parse_seq
        self._parse_worker(gen, seq, target, auto_reloaded=True)

    def _parse_worker(self, gen: int, seq: int, target: Path, auto_reloaded: bool) -> None:
        try:
            report = parse_with_retry(target)
        except Exception as exc:
            with self._state_lock:
                if self._closing or gen != self._generation:
                    return
            title = "Auto-refresh failed" if auto_reloaded else "Failed to read save"
            try:
                self._signals.failed.emit(gen, seq, title, str(exc), auto_reloaded)
            except RuntimeError:
                pass
            return

        old_report: Optional[SaveReport] = None
        if not report.is_old_backup:
            old_path = target.with_name(f"{target.name}_old")
            try:
                if old_path.is_file():
                    old_key = str(old_path.resolve())
                    old_mtime = old_path.stat().st_mtime_ns
                    with self._state_lock:
                        already_checked = self._checked_old_mtimes.get(old_key) == old_mtime
                    if not already_checked:
                        old_report = parse_with_retry(old_path, retries=2, delay=0.15)
            except Exception:
                old_report = None

        with self._state_lock:
            if self._closing or gen != self._generation:
                return
        try:
            self._signals.loaded.emit(gen, seq, report, auto_reloaded, old_report)
        except RuntimeError:
            pass

    # ===== Slots =====

    @Slot(int)
    def _on_save_combo_changed(self, index: int) -> None:
        if index < 0:
            return
        sp = self.save_combo.itemData(index)
        if isinstance(sp, Path):
            if self._save_path is None or sp.resolve() != self._save_path.resolve():
                _ls = Path(__file__).resolve().parent.parent / "data" / "last_save.txt"
                _ls.parent.mkdir(parents=True, exist_ok=True)
                _ls.write_text(str(sp.resolve()), encoding="utf-8")
                self._switch_save(sp)

    @Slot()
    def _on_browse_clicked(self) -> None:
        dirs = get_default_save_dirs()
        start_dir = (
            str(self._save_path.parent)
            if self._save_path is not None and self._save_path.parent.is_dir()
            else (str(dirs[0]) if dirs else str(Path.home()))
        )
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select Stardew Valley Save File",
            start_dir,
            "All Files (*)",
        )
        if not chosen:
            return

        new_path = Path(chosen)
        if not new_path.is_file():
            self.statusBar().showMessage(f"Invalid file: {new_path}", 4000)
            return

        existing: List[Path] = []
        found = False
        for i in range(self.save_combo.count()):
            data = self.save_combo.itemData(i)
            if isinstance(data, Path):
                existing.append(data)
                if data.resolve() == new_path.resolve():
                    found = True
        if not found:
            existing.insert(0, new_path)

        self._populate_save_combo(existing, new_path)
        _ls = Path(__file__).resolve().parent.parent / "data" / "last_save.txt"
        _ls.parent.mkdir(parents=True, exist_ok=True)
        _ls.write_text(str(new_path.resolve()), encoding="utf-8")
        self._switch_save(new_path)

    @Slot()
    def _on_refresh_clicked(self) -> None:
        if self._save_path is None:
            return
        self._set_live_badge("REFRESHING", "loading")
        self._trigger_async_parse(auto_reloaded=False)

    @Slot(int, int, object, bool, object)
    def _on_report_loaded(
        self,
        gen: int,
        seq: int,
        report: SaveReport,
        auto_reloaded: bool,
        old_report: Optional[SaveReport] = None,
    ) -> None:
        with self._state_lock:
            if self._closing or gen != self._generation or seq < self._latest_applied_seq:
                return
            self._latest_applied_seq = seq
        self._apply_report(report, auto_reloaded=auto_reloaded, old_report=old_report)

    @Slot(int, int, str, str, bool)
    def _on_report_failed(
        self,
        gen: int,
        seq: int,
        title: str,
        err_msg: str,
        auto_reloaded: bool,
    ) -> None:
        with self._state_lock:
            if self._closing or gen != self._generation or seq < self._latest_applied_seq:
                return
        self._set_live_badge("ERROR", "error")
        if not auto_reloaded:
            self.meta_lbl.setText(
                f"<span style='color:#f87171'><b>{html.escape(title)}:</b> {html.escape(err_msg)}</span>"
            )
        self.statusBar().showMessage(f"{title}: {err_msg}", 6000)

    def _rerender_table_for_key(self, key: str) -> None:
        if key == "schedule":
            self._render_schedule_table()
        elif key == "farm":
            self._render_farm_table()
        elif key == "history":
            self._populate_history_table()
        elif key == "history_crops":
            self._render_history_crops_table()
        elif key in ("analytics", "forecast"):
            self._render_analytics_tab()
    
    def _on_header_clicked(self, key: str, table: QTableWidget, col: int) -> None:
        cur_col, cur_order = self._sort_state[key]
        if cur_col != col:
            self._sort_state[key] = (col, Qt.SortOrder.AscendingOrder)
            table.horizontalHeader().setSortIndicator(col, Qt.SortOrder.AscendingOrder)
            table.sortItems(col, Qt.SortOrder.AscendingOrder)
        elif cur_order == Qt.SortOrder.AscendingOrder:
            self._sort_state[key] = (col, Qt.SortOrder.DescendingOrder)
            table.horizontalHeader().setSortIndicator(col, Qt.SortOrder.DescendingOrder)
            table.sortItems(col, Qt.SortOrder.DescendingOrder)
        else:
            # 3rd click: reset back to default natural order
            self._sort_state[key] = (-1, Qt.SortOrder.AscendingOrder)
            table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
            self._rerender_table_for_key(key)

    def _on_farm_header_clicked(self, col: int) -> None:
        cur_col, cur_order = self._sort_state["farm"]
        if cur_col != col:
            self._sort_state["farm"] = (col, Qt.SortOrder.AscendingOrder)
            self.farm_tree.header().setSortIndicator(col, Qt.SortOrder.AscendingOrder)
            self.farm_tree.sortItems(col, Qt.SortOrder.AscendingOrder)
        elif cur_order == Qt.SortOrder.AscendingOrder:
            self._sort_state["farm"] = (col, Qt.SortOrder.DescendingOrder)
            self.farm_tree.header().setSortIndicator(col, Qt.SortOrder.DescendingOrder)
            self.farm_tree.sortItems(col, Qt.SortOrder.DescendingOrder)
        else:
            # 3rd click: reset back to default natural order
            self._sort_state["farm"] = (-1, Qt.SortOrder.AscendingOrder)
            self.farm_tree.header().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
            self._render_farm_table()

    @Slot()
    def farm_tree_expand_all(self) -> None:
        self.farm_tree.expandAll()

    @Slot()
    def farm_tree_collapse_all(self) -> None:
        self.farm_tree.collapseAll()

    def _on_farm_item_expanded(self, item: QTreeWidgetItem) -> None:
        key = item.data(0, ROLE_CROP_KEY)
        if isinstance(key, str):
            self._expanded_crops.add(key)

    def _on_farm_item_collapsed(self, item: QTreeWidgetItem) -> None:
        key = item.data(0, ROLE_CROP_KEY)
        if isinstance(key, str):
            self._expanded_crops.discard(key)

    def _on_farm_selection_changed(self) -> None:
        selected = self.farm_tree.selectedItems()
        if not selected:
            return
        item = selected[0]
        label = item.data(0, ROLE_LABEL) or item.text(0)
        tiles = item.data(0, ROLE_TILES) or ()
        if tiles:
            self.statusBar().showMessage(
                f"Selected {label}  —  {len(tiles)} tile{'s' if len(tiles) != 1 else ''}: "
                f"{_format_tile_area(tiles)}",
                7000,
            )

    def _show_tiles_context_menu(
        self,
        global_pos: QPoint,
        label: str,
        tiles: Tuple[Tuple[int, int], ...],
    ) -> None:
        menu = QMenu(self)

        locations_action = menu.addAction(f"Locations ({len(tiles)} tile{'s' if len(tiles) != 1 else ''})...")
        locations_action.setEnabled(bool(tiles))

        copy_action = menu.addAction("Copy Coordinates")
        copy_action.setEnabled(bool(tiles))

        menu.addSeparator()

        map_action = menu.addAction("Show on Map...")
        map_action.setEnabled(bool(tiles) and self._latest_report is not None)

        chosen = menu.exec(global_pos)
        if chosen == locations_action and tiles:
            dlg = _TilesDialog(label, tiles, self)
            dlg.exec()
        elif chosen == map_action and tiles and self._latest_report is not None:
            dlg = FarmMapDialog(
                self._latest_report,
                highlight_tiles=tiles,
                highlight_label=label,
                parent=self,
            )
            dlg.exec()
        elif chosen == copy_action and tiles:
            text = ", ".join(f"({x}, {y})" for x, y in tiles)
            QApplication.clipboard().setText(text)
            self.statusBar().showMessage(
                f"Copied {len(tiles)} coordinate{'s' if len(tiles) != 1 else ''} for {label}",
                3500,
            )

    def _on_farm_context_menu(self, pos: QPoint, menu_pos: Optional[QPoint] = None) -> None:
        item = self.farm_tree.itemAt(pos)
        if item is None:
            return
        self.farm_tree.setCurrentItem(item)
        label = item.data(0, ROLE_LABEL) or item.text(0)
        tiles = item.data(0, ROLE_TILES) or ()
        global_pos = menu_pos if menu_pos is not None else self.farm_tree.viewport().mapToGlobal(pos)
        self._show_tiles_context_menu(
            global_pos,
            str(label),
            tuple(tiles),
        )

    def _set_live_badge(self, text: str, state: str) -> None:
        self.live_badge.setText(text)
        if self.live_badge.property("state") != state:
            self.live_badge.setProperty("state", state)
            _repolish(self.live_badge)

    # ===== Data Rendering =====

    def _apply_report(
        self,
        report: SaveReport,
        auto_reloaded: bool = False,
        old_report: Optional[SaveReport] = None,
    ) -> None:
        season_title = report.season.title()
        self.setWindowTitle(f"Stardew Crop Tracker — {report.farm_label}")
        self.farm_title_lbl.setText(
            f"{report.farm_label}  ({report.player_name})  •  v{report.version}"
        )

        watching = self._watcher is not None
        self._set_live_badge("LIVE WATCHING" if watching else "WATCH PAUSED", "ok" if watching else "error")

        self.meta_lbl.setText(
            f"Save Date: <b style='color:#56d4dd'>{html.escape(season_title)} {report.day}, Year {report.year}</b> "
            f"<span style='color:#7c8799'>(6:00 AM wake-up state)</span>  •  "
            f"{html.escape(report.save_path.name)} ({html.escape(report.mtime_str)})  •  "
            f"<span style='color:#3ddc84'>{report.parse_ms:.0f} ms (lxml)</span>"
        )

        is_old = report.is_old_backup
        alert_lines: List[str] = []
        if is_old:
            alert_lines.append(
                "<b style='color:#f87171'>⚠ You opened an '_old' backup file — it is 1 day behind your main save!</b>"
            )
        alert_lines.append(
            f"<b>SAVE TIMING ALERT:</b> Shows <b>{html.escape(season_title)} {report.day} at 6:00 AM</b> "
            "(everything saved up to the end of yesterday). Work done today before sleeping is not shown yet."
        )
        self.alert_lbl.setText("<br>".join(alert_lines))
        if self.alert_banner.property("oldBackup") != is_old:
            self.alert_banner.setProperty("oldBackup", is_old)
            self.alert_lbl.setProperty("oldBackup", is_old)
            _repolish(self.alert_banner)
            _repolish(self.alert_lbl)

        living_cnt = len(report.living_crops)
        ready_cnt = report.ready_count
        fert_cnt = report.fertilized_count
        fert_pct = (fert_cnt / living_cnt * 100.0) if living_cnt else 0.0
        dry_cnt = report.dry_count
        wither_cnt = report.wither_risk_count
        dead_cnt = report.dead_count

        self.kpi_living.update_card(str(living_cnt), f"{dead_cnt} dead")
        self.kpi_ready.update_card(
            str(ready_cnt),
            "harvest today",
            variant="ok" if ready_cnt else "",
            accent="ok" if ready_cnt else "",
        )
        self.kpi_fert.update_card(
            f"{fert_cnt}/{living_cnt}",
            f"{fert_pct:.1f}% covered",
            variant="fert",
            accent="fert",
        )
        self.kpi_dry.update_card(
            str(dry_cnt),
            "stalled tonight",
            variant="warn" if dry_cnt else "ok",
            accent="warn" if dry_cnt else "ok",
        )
        self.kpi_wither.update_card(
            str(wither_cnt),
            f"after {season_title} 28",
            variant="danger" if wither_cnt else "ok",
            accent="danger" if wither_cnt else "ok",
        )

        fert_totals = report.fertilizer_totals
        if fert_totals:
            parts = [
                f"<span style='color:#c084fc'>{html.escape(name)}</span>: <b>{cnt}</b>"
                for name, cnt in fert_totals.most_common()
            ]
            self.fert_summary_lbl.setText("<b>Fertilizers in use:</b>  " + "  •  ".join(parts))
        else:
            self.fert_summary_lbl.setText(
                "<span style='color:#8b95a5'>No fertilizers currently applied to living crops.</span>"
            )

        if report.empty_fertilized_tiles:
            lines = [
                f"<b>{html.escape(loc)}:</b> "
                + ", ".join(f"{cnt} {html.escape(fname)}" for fname, cnt in cnts.most_common())
                for loc, cnts in sorted(report.empty_fertilized_tiles.items())
            ]
            self.empty_tiles_lbl.setText(
                "<b style='color:#facc15'>Empty Fertilized Tiles (no crop planted):</b><br>"
                + "<br>".join(lines)
            )
            self.empty_tiles_box.setVisible(True)
        else:
            self.empty_tiles_box.setVisible(False)

        crop_records = [r for r in report.records if r.dead or not r.is_forage]
        self._farm_groups = group_crops(
            crop_records, report.season, report.day, report.year, include_location=True
        )

        locs = sorted({g.location_label for g in self._farm_groups})
        prev_loc = self.farm_loc_combo.currentText()
        self.farm_loc_combo.blockSignals(True)
        self.farm_loc_combo.clear()
        self.farm_loc_combo.addItem("All Locations")
        for loc in locs:
            self.farm_loc_combo.addItem(loc)
        idx = self.farm_loc_combo.findText(prev_loc)
        self.farm_loc_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.farm_loc_combo.setVisible(len(locs) > 1)
        self.farm_loc_combo.blockSignals(False)

        self._render_schedule_table()
        self._render_farm_table()
        self._latest_report = report
        self._sync_analytics_controls_from_report(report)
        self._render_analytics_tab()

        self._current_save_key = self._history.save_key_for_path(report.save_path)
        backfilled_label: Optional[str] = None
        if not report.is_old_backup:
            if old_report is not None:
                try:
                    if (old_report.year, old_report.season, old_report.day) != (
                        report.year,
                        report.season,
                        report.day,
                    ):
                        inserted_id = self._history.record_report(
                            old_report,
                            allow_old_backup=True,
                            only_if_missing=True,
                        )
                        if inserted_id is not None:
                            backfilled_label = (
                                f"{old_report.season.title()} {old_report.day}, Year {old_report.year}"
                            )
                    old_key = str(old_report.save_path.resolve())
                    old_mtime = old_report.save_path.stat().st_mtime_ns
                    with self._state_lock:
                        self._checked_old_mtimes[old_key] = old_mtime
                except Exception as exc:
                    self.statusBar().showMessage(f"Old backup backfill failed: {exc}", 5000)

            try:
                self._history.record_report(report)
            except Exception as exc:
                self.statusBar().showMessage(f"History save failed: {exc}", 5000)
        
        self._current_farm_label = report.farm_label
        self._current_is_old_backup = report.is_old_backup
        if not report.is_old_backup:
            self._latest_report_date = (report.year, report.season, report.day)
        self._render_history_tab(report.farm_label, is_old_backup=report.is_old_backup)
        self._update_tray_info(report)

        backfill_note = (
            f" • backfilled {backfilled_label} from '_old'" if backfilled_label else ""
        )
        if auto_reloaded:
            self.statusBar().showMessage(
                f"Save updated! {season_title} {report.day}, Year {report.year} — "
                f"{ready_cnt} ready now ({report.parse_ms:.0f} ms){backfill_note}",
                5000,
            )
        else:
            self.statusBar().showMessage(
                f"Loaded {season_title} {report.day}, Year {report.year} "
                f"({report.parse_ms:.0f} ms){backfill_note}",
                4000 if backfilled_label else 3000,
            )

    def _apply_saved_sort(self, key: str, table: QTableWidget) -> None:
        col, order = self._sort_state[key]
        if col >= 0:
            table.horizontalHeader().setSortIndicator(col, order)
            table.sortItems(col, order)
        else:
            table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)

    def _render_schedule_table(self) -> None:
        by_day: Dict[int, List[CropGroup]] = defaultdict(list)
        for g in self._farm_groups:
            if not g.dead and g.days_left is not None:
                by_day[g.days_left].append(g)

        tbl = self.schedule_table
        tbl.setUpdatesEnabled(False)
        tbl.setRowCount(0)
        for row_idx, dleft in enumerate(sorted(by_day.keys())):
            day_groups = by_day[dleft]
            total_qty = sum(g.qty for g in day_groups)
            breakdown = ", ".join(
                f"{g.qty} {g.crop_name}"
                if g.location_label == "Farm"
                else f"{g.qty} {g.crop_name} ({g.location_label})"
                for g in day_groups
            )
            date_str = day_groups[0].harvest_date

            days_text = "READY NOW" if dleft == 0 else f"{dleft} day{'s' if dleft != 1 else ''}"
            days_color = COLOR_GREEN if dleft == 0 else COLOR_CYAN

            tbl.insertRow(row_idx)
            tbl.setItem(row_idx, 0, _SortableItem(date_str, sort_key=dleft, color=COLOR_WHITE))
            tbl.setItem(
                row_idx,
                1,
                _SortableItem(days_text, sort_key=dleft, color=days_color, bold=(dleft == 0)),
            )
            tbl.setItem(
                row_idx,
                2,
                _SortableItem(
                    str(total_qty),
                    sort_key=total_qty,
                    color=COLOR_WHITE,
                    bold=True,
                    align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            tbl.setItem(
                row_idx,
                3,
                _SortableItem(breakdown, sort_key=breakdown.lower(), color=COLOR_WHITE),
            )

        self._apply_saved_sort("schedule", tbl)
        tbl.setUpdatesEnabled(True)

    def _populate_leaf_tree_item(
        self,
        item: _SortableTreeItem,
        g: CropGroup,
        first_col_text: str,
        first_col_color: QColor,
        first_col_bold: bool,
        first_col_sort: Any,
        selection_label: str,
    ) -> None:
        ratio, p_label, p_status = _progress_data(g)
        days_text, days_color, days_bold, days_sort = _days_item_and_sort(g)
        notes_text, notes_color = _notes_plain_and_color(g)
        area_text = _format_tile_area(g.tiles)

        item.set_cell(
            0,
            first_col_text,
            sort_key=first_col_sort,
            color=first_col_color,
            bold=first_col_bold,
        )
        item.set_cell(
            1,
            str(g.qty),
            sort_key=g.qty,
            color=COLOR_WHITE,
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        item.set_cell(2, "", sort_key=ratio)
        item.setData(2, ROLE_PROGRESS, (ratio, p_label, p_status))
        item.set_cell(3, days_text, sort_key=days_sort, color=days_color, bold=days_bold)
        item.set_cell(4, g.harvest_date, sort_key=days_sort, color=COLOR_WHITE)
        item.set_cell(
            5,
            str(g.fert_count),
            sort_key=g.fert_count,
            color=COLOR_MAGENTA if g.fert_count else COLOR_DIM,
            bold=bool(g.fert_count),
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        item.set_cell(
            6,
            str(g.dry_count),
            sort_key=g.dry_count,
            color=COLOR_YELLOW if g.dry_count else COLOR_DIM,
            bold=bool(g.dry_count),
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        item.set_cell(
            7,
            area_text,
            sort_key=g.tiles[0] if g.tiles else (9999, 9999),
            color=COLOR_CYAN,
        )
        item.set_cell(
            8,
            notes_text,
            sort_key=notes_text.lower(),
            color=notes_color,
            bold=g.wither_risk,
        )
        item.setData(0, ROLE_TILES, g.tiles)
        item.setData(0, ROLE_LABEL, selection_label)

    def _render_farm_table(self) -> None:
        loc_filter = self.farm_loc_combo.currentText()
        query = self.farm_search.text().strip().lower()
        status = self.farm_status_combo.currentText()
        filtering = bool(query) or status != "All" or loc_filter != "All Locations"
        filtered = [
            g
            for g in self._farm_groups
            if (loc_filter == "All Locations" or g.location_label == loc_filter)
            and _matches_filter(g, query, status)
        ]

        def _display_name(loc_label: str, cname: str) -> str:
            return cname if loc_label == "Farm" else f"{cname} [{loc_label}]"

        by_crop: Dict[Tuple[str, str], List[CropGroup]] = defaultdict(list)
        for g in filtered:
            by_crop[(g.location_label, g.crop_name)].append(g)

        # Natural order: crops with earliest living harvest first, then dead-only crops
        def crop_order(key: Tuple[str, str]) -> Tuple[int, int, str, str]:
            loc_label, cname = key
            batches = by_crop[key]
            living = [g for g in batches if not g.dead]
            if not living:
                return (2, 9999, cname.lower(), loc_label.lower())
            earliest = min(g.days_left if g.days_left is not None else 9999 for g in living)
            return (0 if earliest == 0 else 1, earliest, cname.lower(), loc_label.lower())

        tree = self.farm_tree
        tree.setUpdatesEnabled(False)
        tree.blockSignals(True)
        tree.clear()

        for key in sorted(by_crop.keys(), key=crop_order):
            loc_label, crop_name = key
            disp_name = _display_name(loc_label, crop_name)
            crop_key_str = f"{loc_label}::{crop_name}"
            batches = sorted(by_crop[key], key=lambda g: _days_item_and_sort(g)[3])

            if len(batches) == 1:
                g = batches[0]
                row = _SortableTreeItem()
                self._populate_leaf_tree_item(
                    row,
                    g,
                    first_col_text=disp_name,
                    first_col_color=COLOR_WHITE,
                    first_col_bold=True,
                    first_col_sort=disp_name.lower(),
                    selection_label=f"{disp_name} ({g.harvest_date})" if not g.dead else f"{disp_name} (DEAD)",
                )
                tree.addTopLevelItem(row)
                continue

            living_batches = [g for g in batches if not g.dead]
            dead_qty = sum(g.qty for g in batches if g.dead)
            living_qty = sum(g.qty for g in living_batches)
            total_qty = living_qty + dead_qty
            total_fert = sum(g.fert_count for g in batches)
            total_dry = sum(g.dry_count for g in batches)
            any_wither = any(g.wither_risk for g in living_batches)
            all_tiles = tuple(sorted({t for g in batches for t in g.tiles}))

            fert_counter: Counter[str] = Counter()
            for g in batches:
                for fname, cnt in g.fert_breakdown:
                    fert_counter[fname] += cnt

            parent = _SortableTreeItem()
            parent.setData(0, ROLE_CROP_KEY, crop_key_str)
            parent.setData(0, ROLE_TILES, all_tiles)
            parent.setData(0, ROLE_LABEL, f"{disp_name} ({len(batches)} batches)")

            parent.set_cell(
                0,
                f"{disp_name}  ({len(batches)} batches)",
                sort_key=disp_name.lower(),
                color=COLOR_WHITE,
                bold=True,
            )

            qty_text = f"{living_qty} (+{dead_qty})" if (living_qty and dead_qty) else str(total_qty)

            parent.set_cell(
                1,
                qty_text,
                sort_key=total_qty,
                color=COLOR_WHITE if living_qty else COLOR_RED,
                bold=True,
                align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )

            if living_batches and living_qty > 0:
                weighted_ratio = sum(_progress_data(g)[0] * g.qty for g in living_batches) / living_qty
                avg_ratio = max(0.0, min(1.0, weighted_ratio))
                p_status = "ready" if avg_ratio >= 0.999 else "growing"
                p_label = f"{int(round(avg_ratio * 100))}%"
                prog_data = (avg_ratio, p_label, p_status)
            else:
                avg_ratio = -1.0
                prog_data = (-1.0, "DEAD", "dead")
            parent.set_cell(2, "", sort_key=avg_ratio)
            parent.setData(2, ROLE_PROGRESS, prog_data)

            if living_batches:
                earliest_batch = min(
                    living_batches,
                    key=lambda g: g.days_left if g.days_left is not None else 9999,
                )
                days_text, days_color, days_bold, days_sort = _days_item_and_sort(earliest_batch)
                harvest_date = earliest_batch.harvest_date
            else:
                days_text, days_color, days_bold = "DEAD", COLOR_RED, True
                days_sort = (2, 9999, crop_name.lower())
                harvest_date = "-"

            parent.set_cell(3, days_text, sort_key=days_sort, color=days_color, bold=days_bold)
            parent.set_cell(4, harvest_date, sort_key=days_sort, color=COLOR_WHITE)

            parent.set_cell(
                5,
                str(total_fert),
                sort_key=total_fert,
                color=COLOR_MAGENTA if total_fert else COLOR_DIM,
                bold=bool(total_fert),
                align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            parent.set_cell(
                6,
                str(total_dry),
                sort_key=total_dry,
                color=COLOR_YELLOW if total_dry else COLOR_DIM,
                bold=bool(total_dry),
                align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            parent.set_cell(
                7,
                _format_tile_area(all_tiles),
                sort_key=all_tiles[0] if all_tiles else (9999, 9999),
                color=COLOR_CYAN,
            )

            note_parts: List[str] = []
            ready_qty = sum(g.qty for g in living_batches if g.days_left == 0)
            if ready_qty:
                note_parts.append(f"{ready_qty} ready")
            if dead_qty:
                note_parts.append(f"{dead_qty} dead")
            if living_batches and living_batches[0].regrow_days > 0:
                note_parts.append(f"regrow/{living_batches[0].regrow_days}d")
            if any_wither:
                note_parts.append("WITHER RISK!")
            if fert_counter:
                note_parts.append(" | ".join(f"{cnt} {fname}" for fname, cnt in fert_counter.most_common()))
            else:
                note_parts.append("no fertilizer")
            notes_text = ", ".join(note_parts)
            notes_color = COLOR_RED if any_wither else (COLOR_MAGENTA if fert_counter else COLOR_DIM)
            parent.set_cell(8, notes_text, sort_key=notes_text.lower(), color=notes_color, bold=any_wither)

            for g in batches:
                if g.dead:
                    child_label = "DEAD"
                    child_color = COLOR_RED
                    child_bold = True
                elif g.days_left == 0:
                    child_label = f"{g.harvest_date} — READY NOW"
                    child_color = COLOR_GREEN
                    child_bold = True
                else:
                    d = g.days_left or 0
                    child_label = f"{g.harvest_date} — {d} day{'s' if d != 1 else ''}"
                    child_color = COLOR_SUBTLE
                    child_bold = False

                child = _SortableTreeItem()
                self._populate_leaf_tree_item(
                    child,
                    g,
                    first_col_text=child_label,
                    first_col_color=child_color,
                    first_col_bold=child_bold,
                    first_col_sort=_days_item_and_sort(g)[3],
                    selection_label=f"{g.crop_name} — {child_label}",
                )
                parent.addChild(child)

            tree.addTopLevelItem(parent)
            parent.setExpanded(filtering or crop_key_str in self._expanded_crops)

        tree.blockSignals(False)
        tree.setUpdatesEnabled(True)

        self.farm_count_lbl.setText(
            f"{len(by_crop)} crop{'s' if len(by_crop) != 1 else ''} • {len(filtered)}/{len(self._farm_groups)} batches"
        )

        col, order = self._sort_state["farm"]
        if col >= 0:
            tree.header().setSortIndicator(col, order)
            tree.sortItems(col, order)
        else:
            tree.header().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)

    # ===== Cleanup =====

    def _cleanup(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        with self._state_lock:
            self._closing = True
            self._signals.blockSignals(True)
        self._stop_watcher()
        if self._tray_menu is not None:
            self._tray_menu.close()
        if self._tray_icon is not None:
            self._tray_icon.hide()
        self._history.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._tray_icon is not None and not self._force_quit:
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray_icon.showMessage(
                    "Stardew Crop Tracker",
                    "Still watching your save in the background to record daily history. "
                    "Right-click the tray icon and choose Quit to exit.",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return

        self._cleanup()
        event.accept()


def run_app(initial_save: Optional[Path] = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("Stardew Crop Tracker")
    if STYLES_PATH.is_file():
        app.setStyleSheet(STYLES_PATH.read_text(encoding="utf-8"))

    window = StardewTrackerMainWindow(initial_save=initial_save)
    window.show()
    return app.exec()