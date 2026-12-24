from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)


STATE_READY = "ready"
STATE_WITHER = "wither"
STATE_DEAD = "dead"
STATE_DRY = "dry"
STATE_GROWING = "growing"

STATE_COLORS: Dict[str, QColor] = {
    STATE_READY: QColor("#22c55e"),
    STATE_GROWING: QColor("#15803d"),
    STATE_DRY: QColor("#eab308"),
    STATE_DEAD: QColor("#ef4444"),
    STATE_WITHER: QColor("#f97316"),
}

STATE_LABELS: Dict[str, str] = {
    STATE_READY: "Ready",
    STATE_GROWING: "Growing",
    STATE_DRY: "Dry",
    STATE_DEAD: "Dead",
    STATE_WITHER: "Wither Risk",
}

OBJ_STYLE: Dict[str, Tuple[QColor, str, str]] = {
    "sprinkler": (QColor("#0ea5e9"), "S", "Sprinkler"),
    "scarecrow": (QColor("#a855f7"), "SC", "Scarecrow"),
    "chest": (QColor("#d97706"), "C", "Chest"),
}


def _record_state(rec) -> str:
    if bool(getattr(rec, "dead", False)):
        return STATE_DEAD
    days_left = getattr(rec, "days_left", None)
    if days_left == 0:
        return STATE_READY
    if bool(getattr(rec, "wither_risk", False)):
        return STATE_WITHER
    if bool(getattr(rec, "dry", False)) or (
        hasattr(rec, "watered") and not bool(getattr(rec, "watered", True))
    ):
        return STATE_DRY
    return STATE_GROWING


def _record_loc(rec) -> str:
    return str(getattr(rec, "location_label", None) or getattr(rec, "location", "Farm"))


def _record_crop(rec) -> str:
    return str(getattr(rec, "crop_name", "Crop"))


def _record_fert(rec) -> str:
    f = getattr(rec, "fertilizer", "") or ""
    return str(f)


class _FarmGridCanvas(QWidget):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(640, 440)
        self._records: List[object] = []
        self._tile_map: Dict[Tuple[int, int], object] = {}
        self._objects: Dict[Tuple[int, int], Tuple[str, str]] = {}
        self._show_objects = True
        self._highlight: Set[Tuple[int, int]] = set()
        self._min_x = 0
        self._max_x = 10
        self._min_y = 0
        self._max_y = 10
        self._cell_size = 18.0
        self._pan = QPointF(0.0, 0.0)
        self._dragging = False
        self._last_pos = QPoint()
        self._hovered: Optional[Tuple[int, int]] = None

    def set_show_objects(self, show: bool) -> None:
        self._show_objects = show
        self.update()

    def set_data(
        self,
        records: Sequence[object],
        highlight_tiles: Set[Tuple[int, int]],
        map_objects: Sequence[Tuple[int, int, str, str]] = (),
    ) -> None:
        self._records = list(records)
        self._highlight = set(highlight_tiles)
        self._tile_map = {}
        xs: List[int] = []
        ys: List[int] = []
        for rec in self._records:
            x = int(getattr(rec, "x", 0))
            y = int(getattr(rec, "y", 0))
            self._tile_map[(x, y)] = rec
            xs.append(x)
            ys.append(y)
        for hx, hy in self._highlight:
            xs.append(hx)
            ys.append(hy)

        if xs and ys:
            crop_min_x, crop_max_x = min(xs), max(xs)
            crop_min_y, crop_max_y = min(ys), max(ys)
        else:
            crop_min_x, crop_max_x, crop_min_y, crop_max_y = 0, 10, 0, 10

        # Keep objects near the crop area so distant chests don't zoom the map way out
        pad_obj = 3
        self._objects = {}
        for ox, oy, kind, name in map_objects:
            if (
                crop_min_x - pad_obj <= ox <= crop_max_x + pad_obj
                and crop_min_y - pad_obj <= oy <= crop_max_y + pad_obj
            ):
                self._objects[(int(ox), int(oy))] = (kind, name)
                xs.append(int(ox))
                ys.append(int(oy))

        if xs and ys:
            self._min_x = min(xs) - 1
            self._max_x = max(xs) + 1
            self._min_y = min(ys) - 1
            self._max_y = max(ys) + 1
        else:
            self._min_x, self._max_x = 0, 10
            self._min_y, self._max_y = 0, 10

        self.fit_to_view()

    def fit_to_view(self) -> None:
        cols = max(1, self._max_x - self._min_x + 1)
        rows = max(1, self._max_y - self._min_y + 1)
        pad = 28.0
        avail_w = max(100.0, self.width() - pad * 2)
        avail_h = max(100.0, self.height() - pad * 2)
        self._cell_size = max(4.0, min(36.0, min(avail_w / cols, avail_h / rows)))
        grid_w = cols * self._cell_size
        grid_h = rows * self._cell_size
        self._pan = QPointF((self.width() - grid_w) / 2.0, (self.height() - grid_h) / 2.0)
        self.update()

    def _screen_to_tile(self, pos: QPointF) -> Tuple[int, int]:
        tx = int((pos.x() - self._pan.x()) // self._cell_size) + self._min_x
        ty = int((pos.y() - self._pan.y()) // self._cell_size) + self._min_y
        return (tx, ty)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#0d1117"))

        cols = max(1, self._max_x - self._min_x + 1)
        rows = max(1, self._max_y - self._min_y + 1)
        cs = self._cell_size
        ox, oy = self._pan.x(), self._pan.y()

        # Subtle background grid
        grid_pen = QPen(QColor("#1c2430"))
        grid_pen.setWidth(1)
        painter.setPen(grid_pen)
        for c in range(cols + 1):
            x = ox + c * cs
            painter.drawLine(QPointF(x, oy), QPointF(x, oy + rows * cs))
        for r in range(rows + 1):
            y = oy + r * cs
            painter.drawLine(QPointF(ox, y), QPointF(ox + cols * cs, y))

        inset = 1.0 if cs >= 7 else 0.3

        # Landmark objects (Sprinkler / Scarecrow / Chest)
        if self._show_objects:
            font = QFont(painter.font())
            font.setBold(True)
            font.setPixelSize(max(7, int(cs * 0.42)))
            painter.setFont(font)
            for (tx, ty), (kind, _name) in self._objects.items():
                if (tx, ty) in self._tile_map:
                    continue
                px = ox + (tx - self._min_x) * cs + inset
                py = oy + (ty - self._min_y) * cs + inset
                rect = QRectF(px, py, max(1.0, cs - inset * 2), max(1.0, cs - inset * 2))
                color, code, _lbl = OBJ_STYLE.get(kind, (QColor("#64748b"), "?", "Object"))
                painter.setBrush(color)
                painter.setPen(QPen(QColor("#0f172a"), 1.0))
                painter.drawRoundedRect(rect, min(4.0, cs * 0.25), min(4.0, cs * 0.25))
                if cs >= 13:
                    painter.setPen(QColor("#ffffff"))
                    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, code)

        # Crop tiles
        for (tx, ty), rec in self._tile_map.items():
            px = ox + (tx - self._min_x) * cs + inset
            py = oy + (ty - self._min_y) * cs + inset
            rect = QRectF(px, py, max(1.0, cs - inset * 2), max(1.0, cs - inset * 2))
            st = _record_state(rec)
            color = STATE_COLORS[st]
            painter.setBrush(color)
            if (tx, ty) in self._highlight:
                painter.setPen(QPen(QColor("#ffffff"), max(1.5, min(2.8, cs * 0.14))))
            else:
                painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, min(3.0, cs * 0.18), min(3.0, cs * 0.18))

        # Outline highlight tiles even if empty
        for tx, ty in self._highlight:
            if (tx, ty) not in self._tile_map:
                px = ox + (tx - self._min_x) * cs + inset
                py = oy + (ty - self._min_y) * cs + inset
                rect = QRectF(px, py, max(1.0, cs - inset * 2), max(1.0, cs - inset * 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor("#38bdf8"), 2.0))
                painter.drawRoundedRect(rect, 2.0, 2.0)

        # Hover outline
        if self._hovered is not None:
            hx, hy = self._hovered
            if self._min_x <= hx <= self._max_x and self._min_y <= hy <= self._max_y:
                px = ox + (hx - self._min_x) * cs
                py = oy + (hy - self._min_y) * cs
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor("#38bdf8"), 2.0))
                painter.drawRect(QRectF(px, py, cs, cs))

        painter.end()

    def wheelEvent(self, event: QWheelEvent) -> None:
        angle = event.angleDelta().y()
        if angle == 0:
            return
        factor = 1.15 if angle > 0 else (1.0 / 1.15)
        old_cs = self._cell_size
        new_cs = max(3.0, min(64.0, old_cs * factor))
        mouse = event.position()
        scale = new_cs / old_cs
        self._pan = QPointF(
            mouse.x() - (mouse.x() - self._pan.x()) * scale,
            mouse.y() - (mouse.y() - self._pan.y()) * scale,
        )
        self._cell_size = new_cs
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._last_pos = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            cur = event.position().toPoint()
            delta = cur - self._last_pos
            self._last_pos = cur
            self._pan += QPointF(delta.x(), delta.y())
            self.update()
            return

        tile = self._screen_to_tile(event.position())
        if tile != self._hovered:
            self._hovered = tile
            self.update()
        rec = self._tile_map.get(tile)
        if rec is not None:
            st_lbl = STATE_LABELS[_record_state(rec)]
            crop = _record_crop(rec)
            days_left = getattr(rec, "days_left", None)
            fert = _record_fert(rec)
            lines = [f"<b>{crop}</b> ({tile[0]}, {tile[1]})", f"State: {st_lbl}"]
            if days_left is not None and not bool(getattr(rec, "dead", False)):
                lines.append("Days left: Ready!" if days_left == 0 else f"Days left: {days_left}")
            if fert:
                lines.append(f"Fertilizer: {fert}")
            QToolTip.showText(event.globalPosition().toPoint(), "<br>".join(lines), self)
        elif self._show_objects and tile in self._objects:
            kind, name = self._objects[tile]
            QToolTip.showText(
                event.globalPosition().toPoint(),
                f"<b>{name}</b> ({tile[0]}, {tile[1]})<br>Type: {kind.title()}",
                self,
            )
        else:
            QToolTip.hideText()


class FarmMapDialog(QDialog):
    def __init__(
        self,
        report,
        highlight_tiles: Sequence[Tuple[int, int]] = (),
        highlight_label: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._report = report
        self._highlight = set(highlight_tiles)
        self._map_objects_by_loc = dict(getattr(report, "map_objects", {}) or {})
        self.setWindowTitle(f"Farm Map — {highlight_label}" if highlight_label else "Farm Map")
        self.resize(860, 600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self._by_loc: Dict[str, List[object]] = {}
        for rec in getattr(report, "records", []):
            loc = _record_loc(rec)
            self._by_loc.setdefault(loc, []).append(rec)

        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(QLabel("Location:"))
        self.loc_combo = QComboBox()
        locs = sorted(self._by_loc.keys())
        for loc in locs:
            self.loc_combo.addItem(f"{loc} ({len(self._by_loc[loc])})", loc)
        top.addWidget(self.loc_combo)

        if highlight_label:
            hl_lbl = QLabel(f"Highlighted: <b>{highlight_label}</b> ({len(self._highlight)} tiles)")
            hl_lbl.setTextFormat(Qt.TextFormat.RichText)
            top.addWidget(hl_lbl)

        top.addStretch(1)
        self.obj_chk = QCheckBox("Show Objects")
        self.obj_chk.setChecked(True)
        self.obj_chk.toggled.connect(self._on_show_objects_toggled)
        top.addWidget(self.obj_chk)

        fit_btn = QPushButton("Reset View")
        fit_btn.clicked.connect(lambda: self.canvas.fit_to_view())
        top.addWidget(fit_btn)
        layout.addLayout(top)

        self.canvas = _FarmGridCanvas(self)
        layout.addWidget(self.canvas, 1)

        leg_frame = QFrame()
        leg_frame.setObjectName("info-box")
        leg = QHBoxLayout(leg_frame)
        leg.setContentsMargins(10, 6, 10, 6)
        leg.setSpacing(12)
        for key in (STATE_READY, STATE_GROWING, STATE_DRY, STATE_DEAD, STATE_WITHER):
            c = STATE_COLORS[key].name()
            lbl = QLabel(f"<span style='color:{c}; font-size:14px;'>■</span> {STATE_LABELS[key]}")
            lbl.setTextFormat(Qt.TextFormat.RichText)
            leg.addWidget(lbl)
        self._obj_legend_labels: List[QLabel] = []
        for key in ("sprinkler", "scarecrow", "chest"):
            col, code, name = OBJ_STYLE[key]
            lbl = QLabel(f"<span style='color:{col.name()}; font-size:14px;'>■</span> {name} ({code})")
            lbl.setTextFormat(Qt.TextFormat.RichText)
            leg.addWidget(lbl)
            self._obj_legend_labels.append(lbl)
        leg.addStretch(1)
        tip = QLabel("<span style='color:#94a3b8'>Scroll: zoom • Drag: pan</span>")
        tip.setTextFormat(Qt.TextFormat.RichText)
        leg.addWidget(tip)
        layout.addWidget(leg_frame)

        best_idx = 0
        self._highlight_loc: Optional[str] = None
        if self._highlight and locs:
            best_hits = 0
            for i, loc in enumerate(locs):
                hits = sum(
                    1
                    for rec in self._by_loc[loc]
                    if (int(getattr(rec, "x", 0)), int(getattr(rec, "y", 0))) in self._highlight
                )
                if hits > best_hits:
                    best_hits = hits
                    best_idx = i
                    self._highlight_loc = loc

        self.loc_combo.currentIndexChanged.connect(self._on_loc_changed)
        if locs:
            self.loc_combo.setCurrentIndex(best_idx)
            self._on_loc_changed()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not getattr(self, "_did_initial_fit", False):
            self._did_initial_fit = True
            self.canvas.fit_to_view()

    def _on_show_objects_toggled(self, checked: bool) -> None:
        self.canvas.set_show_objects(checked)
        for lbl in self._obj_legend_labels:
            lbl.setVisible(checked)

    def _on_loc_changed(self) -> None:
        loc = self.loc_combo.currentData() or ""
        recs = self._by_loc.get(loc, [])
        base_loc = loc.replace(" (Garden Pots)", "")
        objs = self._map_objects_by_loc.get(base_loc, [])
        hl = self._highlight if loc == self._highlight_loc else set()
        self.canvas.set_data(recs, hl, objs)
