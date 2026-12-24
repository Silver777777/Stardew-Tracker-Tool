from __future__ import annotations

import csv
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from parser import SaveReport, group_crops

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "history.db"
SEASON_ORDER = {"spring": 0, "summer": 1, "fall": 2, "winter": 3}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS harvest_logs (
    id             INTEGER PRIMARY KEY,
    farm_id        INTEGER NOT NULL REFERENCES farms(id) ON DELETE CASCADE,
    year           INTEGER NOT NULL,
    season         TEXT NOT NULL,
    day            INTEGER NOT NULL,
    crop_name      TEXT NOT NULL,
    fertilizer     TEXT NOT NULL DEFAULT '',
    farming_level  INTEGER NOT NULL,
    n_normal       INTEGER NOT NULL,
    n_silver       INTEGER NOT NULL,
    n_gold         INTEGER NOT NULL,
    n_iridium      INTEGER NOT NULL,
    expected_val   REAL NOT NULL,
    realized_val   REAL NOT NULL,
    z_score        REAL NOT NULL,
    rng_score      REAL NOT NULL,
    logged_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_harvest_logs_farm ON harvest_logs(farm_id);

CREATE TABLE IF NOT EXISTS farms (
    id          INTEGER PRIMARY KEY,
    save_key    TEXT NOT NULL UNIQUE,
    farm_label  TEXT NOT NULL,
    player_name TEXT NOT NULL,
    version     TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS snapshots (
    id           INTEGER PRIMARY KEY,
    farm_id      INTEGER NOT NULL REFERENCES farms(id) ON DELETE CASCADE,
    year         INTEGER NOT NULL,
    season       TEXT NOT NULL,
    day          INTEGER NOT NULL,
    save_mtime   TEXT NOT NULL,
    living_count INTEGER NOT NULL,
    dead_count   INTEGER NOT NULL,
    ready_count  INTEGER NOT NULL,
    fert_count   INTEGER NOT NULL,
    dry_count    INTEGER NOT NULL,
    wither_risk  INTEGER NOT NULL,
    captured_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(farm_id, year, season, day)
);

CREATE TABLE IF NOT EXISTS snapshot_crops (
    id             INTEGER PRIMARY KEY,
    snapshot_id    INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    location_label TEXT NOT NULL,
    crop_name      TEXT NOT NULL,
    qty            INTEGER NOT NULL,
    dead           INTEGER NOT NULL,
    days_left      INTEGER,
    total_days     INTEGER NOT NULL,
    harvest_date   TEXT NOT NULL,
    regrow_days    INTEGER NOT NULL,
    wither_risk    INTEGER NOT NULL,
    fert_count     INTEGER NOT NULL,
    dry_count      INTEGER NOT NULL,
    fert_summary   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS snapshot_fertilizers (
    snapshot_id     INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    fertilizer_name TEXT NOT NULL,
    count           INTEGER NOT NULL,
    PRIMARY KEY (snapshot_id, fertilizer_name)
);

CREATE INDEX IF NOT EXISTS idx_snapshots_farm ON snapshots(farm_id);
CREATE INDEX IF NOT EXISTS idx_snapshot_crops_snap ON snapshot_crops(snapshot_id);
"""

@dataclass(frozen=True)
class HarvestLogRow:
    id: int
    year: int
    season: str
    day: int
    crop_name: str
    fertilizer: str
    farming_level: int
    n_normal: int
    n_silver: int
    n_gold: int
    n_iridium: int
    expected_val: float
    realized_val: float
    z_score: float
    rng_score: float
    logged_at: str


@dataclass(frozen=True)
class SnapshotSummary:
    id: int
    year: int
    season: str
    day: int
    save_mtime: str
    living_count: int
    dead_count: int
    ready_count: int
    fert_count: int
    dry_count: int
    wither_risk: int
    captured_at: str
    fertilizers: Dict[str, int] = field(default_factory=dict)
    living_by_crop: Dict[Tuple[str, str], int] = field(default_factory=dict)
    dead_by_crop: Dict[Tuple[str, str], int] = field(default_factory=dict)
    money: int = 0
    total_money_earned: int = 0
    farming_level: int = 0
    machines: Dict[str, int] = field(default_factory=dict)
    crop_ev: float = 0.0

    @property
    def date_label(self) -> str:
        return f"{self.season.title()} {self.day}, Year {self.year}"

    @property
    def sort_key(self) -> Tuple[int, int, int]:
        return (self.year, SEASON_ORDER.get(self.season, 4), self.day)

    @property
    def fert_pct(self) -> float:
        return (self.fert_count / self.living_count * 100.0) if self.living_count else 0.0


@dataclass(frozen=True)
class CropSnapshotRow:
    location_label: str
    crop_name: str
    qty: int
    dead: bool
    days_left: Optional[int]
    total_days: int
    harvest_date: str
    regrow_days: int
    wither_risk: bool
    fert_count: int
    dry_count: int
    fert_summary: str


@dataclass(frozen=True)
class SnapshotDiff:
    living_delta: int
    dead_delta: int
    ready_delta: int
    fert_delta: int
    dry_delta: int
    wither_delta: int
    crop_deltas: List[Tuple[str, int]]
    dead_crop_deltas: List[Tuple[str, int]]
    fert_deltas: List[Tuple[str, int]]
    days_elapsed: int = 1

@dataclass(frozen=True)
class PeriodStats:
    days_count: int
    peak_living: int
    avg_fert_pct: Optional[float]
    dry_days: int
    net_living_delta: Optional[int]
    net_ready_delta: Optional[int]
    first_date: str
    last_date: str


def compute_period_stats(snapshots: Sequence[SnapshotSummary]) -> PeriodStats:
    """Compute aggregate KPIs for the currently filtered snapshots."""
    if not snapshots:
        return PeriodStats(
            days_count=0,
            peak_living=0,
            avg_fert_pct=None,
            dry_days=0,
            net_living_delta=None,
            net_ready_delta=None,
            first_date="",
            last_date="",
        )

    ordered = sorted(snapshots, key=lambda s: s.sort_key)
    active = [s for s in ordered if s.living_count > 0]
    avg_fert_pct = sum(s.fert_pct for s in active) / len(active) if active else None
    dry_days = sum(1 for s in ordered if s.dry_count > 0)
    has_span = len(ordered) >= 2
    return PeriodStats(
        days_count=len(ordered),
        peak_living=max(s.living_count for s in ordered),
        avg_fert_pct=avg_fert_pct,
        dry_days=dry_days,
        net_living_delta=(ordered[-1].living_count - ordered[0].living_count) if has_span else None,
        net_ready_delta=(ordered[-1].ready_count - ordered[0].ready_count) if has_span else None,
        first_date=ordered[0].date_label,
        last_date=ordered[-1].date_label,
    )


def _abs_day(snap: SnapshotSummary) -> Optional[int]:
    season_idx = SEASON_ORDER.get(snap.season)
    if season_idx is None:
        return None
    return ((snap.year - 1) * 4 + season_idx) * 28 + snap.day


def _crop_display_name(location_label: str, crop_name: str) -> str:
    return crop_name if location_label == "Farm" else f"{location_label} • {crop_name}"


def _dict_deltas(
    prev_map: Dict[Tuple[str, str], int],
    curr_map: Dict[Tuple[str, str], int],
) -> List[Tuple[str, int]]:
    keys = set(prev_map.keys()) | set(curr_map.keys())
    changes: List[Tuple[str, int]] = []
    for loc, crop in keys:
        diff = curr_map.get((loc, crop), 0) - prev_map.get((loc, crop), 0)
        if diff != 0:
            changes.append((_crop_display_name(loc, crop), diff))
    changes.sort(key=lambda item: (-abs(item[1]), item[0].lower()))
    return changes


def compute_snapshot_diff(
    prev: Optional[SnapshotSummary],
    curr: SnapshotSummary,
) -> Optional[SnapshotDiff]:
    if prev is None:
        return None

    fert_keys = set(prev.fertilizers.keys()) | set(curr.fertilizers.keys())
    fert_deltas: List[Tuple[str, int]] = []
    for name in fert_keys:
        diff = curr.fertilizers.get(name, 0) - prev.fertilizers.get(name, 0)
        if diff != 0:
            fert_deltas.append((name, diff))
    fert_deltas.sort(key=lambda item: (-abs(item[1]), item[0].lower()))

    prev_abs = _abs_day(prev)
    curr_abs = _abs_day(curr)
    days_elapsed = (
        curr_abs - prev_abs
        if (prev_abs is not None and curr_abs is not None and curr_abs >= prev_abs)
        else 1
    )

    return SnapshotDiff(
        living_delta=curr.living_count - prev.living_count,
        dead_delta=curr.dead_count - prev.dead_count,
        ready_delta=curr.ready_count - prev.ready_count,
        fert_delta=curr.fert_count - prev.fert_count,
        dry_delta=curr.dry_count - prev.dry_count,
        wither_delta=curr.wither_risk - prev.wither_risk,
        crop_deltas=_dict_deltas(prev.living_by_crop, curr.living_by_crop),
        dead_crop_deltas=_dict_deltas(prev.dead_by_crop, curr.dead_by_crop),
        fert_deltas=fert_deltas,
        days_elapsed=days_elapsed,
    )


def format_diff_summary(diff: Optional[SnapshotDiff]) -> str:
    if diff is None:
        return "First recorded day"

    parts: List[str] = []
    if diff.crop_deltas:
        for label, delta in diff.crop_deltas[:3]:
            parts.append(f"{delta:+d} {label}")
        if len(diff.crop_deltas) > 3:
            parts.append(f"+{len(diff.crop_deltas) - 3} more crops")

    if diff.dead_delta:
        parts.append(f"{diff.dead_delta:+d} dead")
    if diff.dry_delta:
        parts.append(f"{diff.dry_delta:+d} dry")
    if diff.wither_delta:
        parts.append(f"{diff.wither_delta:+d} wither risk")
    if diff.ready_delta:
        parts.append(f"{diff.ready_delta:+d} ready")
    if diff.fert_delta and (not diff.crop_deltas or diff.fert_delta != diff.living_delta):
        parts.append(f"{diff.fert_delta:+d} fert")

    summary = ", ".join(parts) if parts else "No changes"
    if diff.days_elapsed > 1:
        return f"[{diff.days_elapsed}d gap] {summary}"
    return summary

def _utc_to_local_str(utc_str: str) -> str:
    """Convert a SQLite UTC timestamp ('YYYY-MM-DD HH:MM:SS') to OS local time."""
    raw = (utc_str or "").strip()
    if not raw:
        return ""
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return raw


def export_snapshots_csv(
    path: Path,
    snapshots: Sequence[SnapshotSummary],
    prev_map: Dict[int, Optional[SnapshotSummary]],
) -> int:
    """Export snapshots ordered oldest -> newest in UTF-8-SIG for Excel compatibility."""
    ordered = sorted(snapshots, key=lambda s: s.sort_key)
    headers = [
        "Date",
        "Year",
        "Season",
        "Day",
        "Living",
        "Living Delta",
        "Ready",
        "Ready Delta",
        "Fertilized",
        "Fert Delta",
        "Fert %",
        "Dry",
        "Dry Delta",
        "Dead",
        "Dead Delta",
        "Wither Risk",
        "Wither Delta",
        "Days Gap",
        "Changes Summary",
        "Save Modified (Local)",
        "Captured At (Local)",
    ]
    with Path(path).open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        for snap in ordered:
            diff = compute_snapshot_diff(prev_map.get(snap.id), snap)
            writer.writerow(
                [
                    snap.date_label,
                    snap.year,
                    snap.season.title(),
                    snap.day,
                    snap.living_count,
                    diff.living_delta if diff is not None else "",
                    snap.ready_count,
                    diff.ready_delta if diff is not None else "",
                    snap.fert_count,
                    diff.fert_delta if diff is not None else "",
                    round(snap.fert_pct, 1),
                    snap.dry_count,
                    diff.dry_delta if diff is not None else "",
                    snap.dead_count,
                    diff.dead_delta if diff is not None else "",
                    snap.wither_risk,
                    diff.wither_delta if diff is not None else "",
                    diff.days_elapsed if diff is not None else "",
                    format_diff_summary(diff),
                    snap.save_mtime,
                    _utc_to_local_str(snap.captured_at),
                ]
            )
    return len(ordered)


def export_crop_rows_csv(
    path: Path,
    snapshot: SnapshotSummary,
    rows: Sequence[CropSnapshotRow],
) -> int:
    """Export crop detail rows for a single snapshot in UTF-8-SIG for Excel compatibility."""
    headers = [
        "Snapshot Date",
        "Location",
        "Crop",
        "Qty",
        "Dead",
        "Days Left",
        "Total Days",
        "Harvest Date",
        "Regrow Days",
        "Wither Risk",
        "Fertilized",
        "Dry",
        "Fertilizer Details",
    ]
    with Path(path).open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        for cr in rows:
            writer.writerow(
                [
                    snapshot.date_label,
                    cr.location_label,
                    cr.crop_name,
                    cr.qty,
                    "Yes" if cr.dead else "No",
                    "" if cr.days_left is None else cr.days_left,
                    cr.total_days,
                    cr.harvest_date,
                    cr.regrow_days,
                    "Yes" if cr.wither_risk else "No",
                    cr.fert_count,
                    cr.dry_count,
                    cr.fert_summary if cr.fert_summary else "no fertilizer",
                ]
            )
    return len(rows)

class HistoryStore:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.executescript(SCHEMA_SQL)
        for col_def in (
            "money INTEGER NOT NULL DEFAULT 0",
            "total_money_earned INTEGER NOT NULL DEFAULT 0",
            "farming_level INTEGER NOT NULL DEFAULT 0",
            "machines_json TEXT NOT NULL DEFAULT '{}'",
            "crop_ev REAL NOT NULL DEFAULT 0.0",
        ):
            try:
                self._conn.execute(f"ALTER TABLE snapshots ADD COLUMN {col_def};")
            except sqlite3.OperationalError:
                pass

    @staticmethod
    def save_key_for_path(save_path: Path) -> str:
        name = save_path.name
        return name[:-4] if name.endswith("_old") else name

    def close(self) -> None:
        self._conn.close()

    def delete_snapshot(self, snapshot_id: int) -> bool:
        """Delete a single snapshot and its cascaded crop/fertilizer rows."""
        self._conn.execute("PRAGMA foreign_keys = ON;")
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM snapshots WHERE id = ?", (snapshot_id,)
            )
            return cursor.rowcount > 0

    def record_report(
        self,
        report: SaveReport,
        *,
        allow_old_backup: bool = False,
        only_if_missing: bool = False,
    ) -> Optional[int]:
        """Insert or update a daily snapshot.

        By default, '_old' backup saves are skipped. Pass allow_old_backup=True
        together with only_if_missing=True to safely backfill a missing prior day
        without overwriting an existing snapshot.
        """
        if report.is_old_backup and not allow_old_backup:
            return None

        save_key = self.save_key_for_path(report.save_path)
        # Keep non-forage living crops + dead crops so totals match SaveReport KPIs
        crop_records = [r for r in report.records if r.dead or not r.is_forage]
        groups = group_crops(
            crop_records,
            report.season,
            report.day,
            report.year,
            include_location=True,
        )

        living_count = len(report.living_crops)
        dead_count = report.dead_count
        ready_count = report.ready_count
        fert_count = report.fertilized_count
        dry_count = report.dry_count
        wither_risk = report.wither_risk_count
        fert_totals = report.fertilizer_totals
        money_val = int(getattr(report, "money", 0) or 0)
        total_earned_val = int(getattr(report, "total_money_earned", 0) or 0)
        farming_lvl_val = int(getattr(report, "farming_level", 0) or 0)
        machines_json_val = json.dumps(getattr(report, "artisan_machines", {}) or {})
        try:
            from analytics import analyze_report
            crop_ev_val = float(analyze_report(report).total_best_ev)
        except Exception:
            crop_ev_val = 0.0

        with self._conn:
            if only_if_missing:
                existing_farm = self._conn.execute(
                    "SELECT id FROM farms WHERE save_key = ?", (save_key,)
                ).fetchone()
                if existing_farm is not None:
                    existing_snap = self._conn.execute(
                        """
                        SELECT 1 FROM snapshots
                        WHERE farm_id = ? AND year = ? AND season = ? AND day = ?
                        """,
                        (
                            int(existing_farm["id"]),
                            report.year,
                            report.season,
                            report.day,
                        ),
                    ).fetchone()
                    if existing_snap is not None:
                        return None

            self._conn.execute(
                """
                INSERT INTO farms (save_key, farm_label, player_name, version)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(save_key) DO UPDATE SET
                    farm_label  = excluded.farm_label,
                    player_name = excluded.player_name,
                    version     = excluded.version
                """,
                (save_key, report.farm_label, report.player_name, report.version),
            )
            farm_row = self._conn.execute(
                "SELECT id FROM farms WHERE save_key = ?", (save_key,)
            ).fetchone()
            farm_id = int(farm_row["id"])

            self._conn.execute(
                """
                INSERT INTO snapshots (
                    farm_id, year, season, day, save_mtime,
                    living_count, dead_count, ready_count,
                    fert_count, dry_count, wither_risk, captured_at,
                    money, total_money_earned, farming_level, machines_json, crop_ev
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?, ?, ?, ?, ?)
                ON CONFLICT(farm_id, year, season, day) DO UPDATE SET
                    save_mtime         = excluded.save_mtime,
                    living_count       = excluded.living_count,
                    dead_count         = excluded.dead_count,
                    ready_count        = excluded.ready_count,
                    fert_count         = excluded.fert_count,
                    dry_count          = excluded.dry_count,
                    wither_risk        = excluded.wither_risk,
                    captured_at        = datetime('now'),
                    money              = excluded.money,
                    total_money_earned = excluded.total_money_earned,
                    farming_level      = excluded.farming_level,
                    machines_json      = excluded.machines_json,
                    crop_ev            = excluded.crop_ev
                """,
                (
                    farm_id,
                    report.year,
                    report.season,
                    report.day,
                    report.mtime_str,
                    living_count,
                    dead_count,
                    ready_count,
                    fert_count,
                    dry_count,
                    wither_risk,
                    money_val,
                    total_earned_val,
                    farming_lvl_val,
                    machines_json_val,
                    crop_ev_val,
                ),
            )
            snap_row = self._conn.execute(
                """
                SELECT id FROM snapshots
                WHERE farm_id = ? AND year = ? AND season = ? AND day = ?
                """,
                (farm_id, report.year, report.season, report.day),
            ).fetchone()
            snapshot_id = int(snap_row["id"])

            self._conn.execute(
                "DELETE FROM snapshot_crops WHERE snapshot_id = ?", (snapshot_id,)
            )
            self._conn.execute(
                "DELETE FROM snapshot_fertilizers WHERE snapshot_id = ?", (snapshot_id,)
            )

            self._conn.executemany(
                """
                INSERT INTO snapshot_crops (
                    snapshot_id, location_label, crop_name, qty, dead,
                    days_left, total_days, harvest_date, regrow_days,
                    wither_risk, fert_count, dry_count, fert_summary
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        snapshot_id,
                        g.location_label,
                        g.crop_name,
                        g.qty,
                        1 if g.dead else 0,
                        g.days_left,
                        g.total_days,
                        g.harvest_date,
                        g.regrow_days,
                        1 if g.wither_risk else 0,
                        g.fert_count,
                        g.dry_count,
                        " | ".join(f"{cnt} {fname}" for fname, cnt in g.fert_breakdown),
                    )
                    for g in groups
                ],
            )

            if fert_totals:
                self._conn.executemany(
                    """
                    INSERT INTO snapshot_fertilizers (snapshot_id, fertilizer_name, count)
                    VALUES (?, ?, ?)
                    """,
                    [(snapshot_id, fname, cnt) for fname, cnt in fert_totals.items()],
                )

        return snapshot_id

    def get_snapshots(self, save_key: str) -> List[SnapshotSummary]:
        """Return all snapshots for a farm in chronological order (oldest -> newest)."""
        farm_row = self._conn.execute(
            "SELECT id FROM farms WHERE save_key = ?", (save_key,)
        ).fetchone()
        if farm_row is None:
            return []

        rows = self._conn.execute(
            """
            SELECT * FROM snapshots
            WHERE farm_id = ?
            ORDER BY year ASC,
                CASE season
                    WHEN 'spring' THEN 0
                    WHEN 'summer' THEN 1
                    WHEN 'fall' THEN 2
                    WHEN 'winter' THEN 3
                    ELSE 4
                END ASC,
                day ASC
            """,
            (int(farm_row["id"]),),
        ).fetchall()
        if not rows:
            return []

        snap_ids = [int(r["id"]) for r in rows]
        placeholders = ",".join("?" for _ in snap_ids)

        living_maps: Dict[int, Dict[Tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
        dead_maps: Dict[int, Dict[Tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
        for cr in self._conn.execute(
            f"""
            SELECT snapshot_id, location_label, crop_name, qty, dead
            FROM snapshot_crops
            WHERE snapshot_id IN ({placeholders})
            """,
            snap_ids,
        ):
            sid = int(cr["snapshot_id"])
            key = (str(cr["location_label"]), str(cr["crop_name"]))
            if cr["dead"]:
                dead_maps[sid][key] += int(cr["qty"])
            else:
                living_maps[sid][key] += int(cr["qty"])

        fert_maps: Dict[int, Dict[str, int]] = defaultdict(dict)
        for fr in self._conn.execute(
            f"""
            SELECT snapshot_id, fertilizer_name, count
            FROM snapshot_fertilizers
            WHERE snapshot_id IN ({placeholders})
            """,
            snap_ids,
        ):
            fert_maps[int(fr["snapshot_id"])][str(fr["fertilizer_name"])] = int(fr["count"])

        return [
            SnapshotSummary(
                id=int(r["id"]),
                year=int(r["year"]),
                season=str(r["season"]),
                day=int(r["day"]),
                save_mtime=str(r["save_mtime"]),
                living_count=int(r["living_count"]),
                dead_count=int(r["dead_count"]),
                ready_count=int(r["ready_count"]),
                fert_count=int(r["fert_count"]),
                dry_count=int(r["dry_count"]),
                wither_risk=int(r["wither_risk"]),
                captured_at=str(r["captured_at"]),
                fertilizers=fert_maps.get(int(r["id"]), {}),
                living_by_crop=dict(living_maps.get(int(r["id"]), {})),
                dead_by_crop=dict(dead_maps.get(int(r["id"]), {})),
                money=int(r["money"]) if "money" in r.keys() else 0,
                total_money_earned=int(r["total_money_earned"]) if "total_money_earned" in r.keys() else 0,
                farming_level=int(r["farming_level"]) if "farming_level" in r.keys() else 0,
                machines=json.loads(r["machines_json"]) if ("machines_json" in r.keys() and r["machines_json"]) else {},
                crop_ev=float(r["crop_ev"]) if "crop_ev" in r.keys() else 0.0,
            )
            for r in rows
        ]

    def get_snapshot_crops(self, snapshot_id: int) -> List[CropSnapshotRow]:
        rows = self._conn.execute(
            """
            SELECT location_label, crop_name, qty, dead, days_left,
                   total_days, harvest_date, regrow_days, wither_risk,
                   fert_count, dry_count, fert_summary
            FROM snapshot_crops
            WHERE snapshot_id = ?
            ORDER BY dead ASC,
                CASE WHEN location_label = 'Farm' THEN 0 ELSE 1 END ASC,
                location_label ASC,
                COALESCE(days_left, 9999) ASC,
                crop_name ASC
            """,
            (snapshot_id,),
        ).fetchall()
        return [
            CropSnapshotRow(
                location_label=str(r["location_label"]),
                crop_name=str(r["crop_name"]),
                qty=int(r["qty"]),
                dead=bool(r["dead"]),
                days_left=int(r["days_left"]) if r["days_left"] is not None else None,
                total_days=int(r["total_days"]),
                harvest_date=str(r["harvest_date"]),
                regrow_days=int(r["regrow_days"]),
                wither_risk=bool(r["wither_risk"]),
                fert_count=int(r["fert_count"]),
                dry_count=int(r["dry_count"]),
                fert_summary=str(r["fert_summary"]),
            )
            for r in rows
        ]
    def record_harvest_log(
            self,
            save_key: str,
            farm_label: str,
            player_name: str,
            version: str,
            *,
            year: int,
            season: str,
            day: int,
            crop_name: str,
            fertilizer: str,
            farming_level: int,
            n_normal: int,
            n_silver: int,
            n_gold: int,
            n_iridium: int,
            expected_val: float,
            realized_val: float,
            z_score: float,
            rng_score: float,
        ) -> int:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO farms (save_key, farm_label, player_name, version)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(save_key) DO NOTHING
                    """,
                    (save_key, farm_label, player_name, version),
                )
                farm_id = self._conn.execute(
                    "SELECT id FROM farms WHERE save_key = ?", (save_key,)
                ).fetchone()[0]
                cur = self._conn.execute(
                    """
                    INSERT INTO harvest_logs (
                        farm_id, year, season, day, crop_name, fertilizer,
                        farming_level, n_normal, n_silver, n_gold, n_iridium,
                        expected_val, realized_val, z_score, rng_score
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        farm_id, year, season, day, crop_name, fertilizer,
                        farming_level, n_normal, n_silver, n_gold, n_iridium,
                        expected_val, realized_val, z_score, rng_score,
                    ),
                )
                return int(cur.lastrowid)
    
    def get_harvest_logs(self, save_key: str) -> List[HarvestLogRow]:
        rows = self._conn.execute(
            """
            SELECT h.id, h.year, h.season, h.day, h.crop_name, h.fertilizer,
                    h.farming_level, h.n_normal, h.n_silver, h.n_gold, h.n_iridium,
                    h.expected_val, h.realized_val, h.z_score, h.rng_score, h.logged_at
            FROM harvest_logs h
            JOIN farms f ON f.id = h.farm_id
            WHERE f.save_key = ?
            ORDER BY h.id DESC
            """,
            (save_key,),
        ).fetchall()
        return [HarvestLogRow(*r) for r in rows]


if __name__ == "__main__":
    from parser import find_save_files, parse_with_retry

    saves = find_save_files()
    if not saves:
        print("No Stardew Valley saves found.")
    else:
        rep = parse_with_retry(saves[0])
        store = HistoryStore()
        try:
            snap_id = store.record_report(rep)
            snaps = store.get_snapshots(store.save_key_for_path(rep.save_path))
            print(f"DB: {store.db_path} | Saved id={snap_id} | Total days={len(snaps)}")
            if snaps:
                latest = snaps[-1]
                print(
                    f"Latest: {latest.date_label} | Living={latest.living_count} | "
                    f"Ready={latest.ready_count} | Fert={latest.fert_count} | "
                    f"Dead={latest.dead_count}"
                )
        finally:
            store.close()