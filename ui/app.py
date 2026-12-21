from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import DataTable, Footer, Header, Static, TabbedContent, TabPane

from parser import CropGroup, SaveReport, group_crops, parse_with_retry
from watcher import SaveWatcher

BAR_FULL = "█"
BAR_EMPTY = "░"


def make_progress_bar(group: CropGroup, width: int = 10) -> Text:
    if group.dead:
        return Text("DEAD", style="bold red")
    if group.days_left is None or group.days_left == 0 or group.total_days <= 0:
        return Text(f"{BAR_FULL * width} 100%", style="bold green")

    ratio = max(0.0, min(1.0, (group.total_days - group.days_left) / group.total_days))
    filled = int(round(ratio * width))
    pct = int(round(ratio * 100))
    bar = Text()
    bar.append(BAR_FULL * filled, style="cyan")
    bar.append(BAR_EMPTY * (width - filled), style="dim")
    bar.append(f" {pct:>3}%", style="cyan")
    return bar


def format_notes(group: CropGroup) -> Text:
    text = Text()
    parts = 0

    def add_sep() -> None:
        nonlocal parts
        if parts > 0:
            text.append(", ", style="dim")
        parts += 1

    if group.regrow_days > 0 and not group.dead:
        add_sep()
        text.append(f"regrow/{group.regrow_days}d", style="dim")
    if group.wither_risk:
        add_sep()
        text.append("WITHER RISK!", style="bold red")
    if group.fert_breakdown:
        add_sep()
        for idx, (fname, cnt) in enumerate(group.fert_breakdown):
            if idx > 0:
                text.append(" | ", style="dim")
            text.append(f"{cnt} {fname}", style="magenta")
    else:
        add_sep()
        text.append("no fertilizer", style="dim")
    return text


def set_card_style(widget: Static, variant: str) -> None:
    for cls in ("ok", "warn", "danger", "fert"):
        widget.remove_class(cls)
    if variant:
        widget.add_class(variant)


class StardewTrackerApp(App[None]):
    TITLE = "Stardew Crop Tracker"
    CSS_PATH = "styles.tcss"

    BINDINGS = [
        Binding("1", "switch_tab('summary')", "Summary"),
        Binding("2", "switch_tab('farm')", "Farm"),
        Binding("3", "switch_tab('other')", "Island & Other"),
        Binding("r", "refresh", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, save_path: Path) -> None:
        super().__init__()
        self.save_path = save_path
        self._watcher: Optional[SaveWatcher] = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Loading save...", id="status-bar")
        yield Static("", id="alert-bar")
        with TabbedContent(initial="summary"):
            with TabPane("Summary [1]", id="summary"):
                with VerticalScroll(id="summary-scroll"):
                    with Horizontal(id="kpi-row"):
                        yield Static("", id="kpi-living", classes="kpi-card")
                        yield Static("", id="kpi-ready", classes="kpi-card")
                        yield Static("", id="kpi-fert", classes="kpi-card fert")
                        yield Static("", id="kpi-dry", classes="kpi-card")
                        yield Static("", id="kpi-wither", classes="kpi-card")
                    yield Static("", id="fert-summary")
                    yield Static("", id="empty-tiles", classes="hidden")
                    yield Static("Upcoming Farm Harvests", classes="section-title")
                    yield DataTable(id="schedule-table", zebra_stripes=True, cursor_type="row")
            with TabPane("Farm [2]", id="farm"):
                yield DataTable(id="farm-table", zebra_stripes=True, cursor_type="row")
            with TabPane("Island & Other [3]", id="other"):
                yield DataTable(id="other-table", zebra_stripes=True, cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        sched = self.query_one("#schedule-table", DataTable)
        sched.add_columns("Harvest Date", "Days Left", "Total Qty", "Crops Breakdown")

        farm_tbl = self.query_one("#farm-table", DataTable)
        farm_tbl.add_columns(
            "Crop", "Qty", "Progress", "Days Left", "Harvest Date", "Fert.", "Dry", "Notes / Fertilizer"
        )

        other_tbl = self.query_one("#other-table", DataTable)
        other_tbl.add_columns(
            "Location", "Crop", "Qty", "Progress", "Days Left", "Harvest Date", "Fert.", "Dry", "Notes"
        )

        try:
            report = parse_with_retry(self.save_path)
            self._apply_report(report)
        except Exception as exc:
            self.query_one("#status-bar", Static).update(
                f"[bold red]Failed to read save:[/] {exc}"
            )

        self._watcher = SaveWatcher(self.save_path, self._on_file_changed)
        self._watcher.start()

    def on_unmount(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()

    def action_switch_tab(self, tab_id: str) -> None:
        self.query_one(TabbedContent).active = tab_id

    def action_refresh(self) -> None:
        try:
            report = parse_with_retry(self.save_path)
            self._apply_report(report)
            self.notify(
                f"Reloaded {report.season.title()} {report.day} ({report.parse_ms:.0f} ms)",
                title="Refreshed",
                timeout=2,
            )
        except Exception as exc:
            self.notify(str(exc), title="Refresh failed", severity="error", timeout=4)

    def _on_file_changed(self) -> None:
        try:
            updated = parse_with_retry(self.save_path)
        except Exception as exc:
            try:
                self.call_from_thread(
                    self.notify,
                    str(exc),
                    title="Auto-refresh failed",
                    severity="error",
                    timeout=4,
                )
            except RuntimeError:
                pass
            return

        try:
            self.call_from_thread(self._apply_report, updated, True)
        except RuntimeError:
            pass

    def _apply_report(self, report: SaveReport, auto_reloaded: bool = False) -> None:
        season_title = report.season.title()

        # Status Bar
        status_text = (
            f"[bold white]{report.farm_label}[/] [dim]({report.player_name}) • v{report.version}[/]\n"
            f"Save Date: [bold cyan]{season_title} {report.day}, Year {report.year}[/] "
            f"[dim](6:00 AM wake-up state)[/]  •  "
            f"[dim]{report.save_path.name} ({report.mtime_str})[/]  •  "
            f"[green]{report.parse_ms:.0f} ms (lxml)[/]  •  "
            f"[bold green]LIVE WATCHING[/]"
        )
        self.query_one("#status-bar", Static).update(status_text)

        # Save Timing Alert Banner
        alert_bar = self.query_one("#alert-bar", Static)
        alert_lines: List[str] = []
        if report.is_old_backup:
            alert_bar.add_class("old-backup")
            alert_lines.append(
                "[bold red]⚠ You opened an '_old' backup file — it is 1 day behind your main save![/]"
            )
        else:
            alert_bar.remove_class("old-backup")
        alert_lines.append(
            f"[bold yellow]SAVE TIMING ALERT:[/] Shows [bold]{season_title} {report.day} at 6:00 AM[/] "
            "(everything saved up to the end of yesterday). Work done today before sleeping is not shown yet."
        )
        alert_bar.update("\n".join(alert_lines))

        # KPI Cards
        living = report.living_crops
        living_cnt = len(living)
        ready_cnt = report.ready_count
        fert_cnt = report.fertilized_count
        fert_pct = (fert_cnt / living_cnt * 100.0) if living_cnt else 0.0
        dry_cnt = report.dry_count
        wither_cnt = report.wither_risk_count
        dead_cnt = report.dead_count

        kpi_living = self.query_one("#kpi-living", Static)
        kpi_living.update(
            f"[dim]Living Crops[/]\n[bold white]{living_cnt}[/]\n[dim]{dead_cnt} dead[/]"
        )

        kpi_ready = self.query_one("#kpi-ready", Static)
        kpi_ready.update(
            f"[dim]Ready Now[/]\n[bold {'green' if ready_cnt else 'white'}]{ready_cnt}[/]\n[dim]harvest today[/]"
        )
        set_card_style(kpi_ready, "ok" if ready_cnt else "")

        kpi_fert = self.query_one("#kpi-fert", Static)
        kpi_fert.update(
            f"[dim]Fertilized[/]\n[bold magenta]{fert_cnt}/{living_cnt}[/]\n[dim]{fert_pct:.1f}% covered[/]"
        )

        kpi_dry = self.query_one("#kpi-dry", Static)
        kpi_dry.update(
            f"[dim]Dry (Unwatered)[/]\n[bold {'yellow' if dry_cnt else 'green'}]{dry_cnt}[/]\n[dim]stalled tonight[/]"
        )
        set_card_style(kpi_dry, "warn" if dry_cnt else "ok")

        kpi_wither = self.query_one("#kpi-wither", Static)
        kpi_wither.update(
            f"[dim]Wither Risk[/]\n[bold {'red' if wither_cnt else 'green'}]{wither_cnt}[/]\n[dim]after {season_title} 28[/]"
        )
        set_card_style(kpi_wither, "danger" if wither_cnt else "ok")

        # Fertilizer Totals
        fert_totals = report.fertilizer_totals
        if fert_totals:
            parts = [f"[magenta]{name}[/]: [bold]{cnt}[/]" for name, cnt in fert_totals.most_common()]
            self.query_one("#fert-summary", Static).update(
                "[bold]Fertilizers in use:[/]  " + "  •  ".join(parts)
            )
        else:
            self.query_one("#fert-summary", Static).update(
                "[dim]No fertilizers currently applied to living crops.[/]"
            )

        # Empty Fertilized Tiles
        empty_box = self.query_one("#empty-tiles", Static)
        if report.empty_fertilized_tiles:
            lines = [
                f"[bold]{loc}[/]: " + ", ".join(f"{cnt} {fname}" for fname, cnt in cnts.most_common())
                for loc, cnts in sorted(report.empty_fertilized_tiles.items())
            ]
            empty_box.update(
                "[bold yellow]Empty Fertilized Tiles (no crop planted):[/]\n" + "\n".join(lines)
            )
            empty_box.remove_class("hidden")
        else:
            empty_box.add_class("hidden")

        # Partition Farm vs Island & Other
        farm_records = [r for r in report.records if r.location == "Farm"]
        other_records = [r for r in report.records if r.location != "Farm"]

        farm_groups = group_crops(farm_records, report.season, report.day, report.year)
        other_groups = group_crops(
            other_records, report.season, report.day, report.year, include_location=True
        )

        # Summary Schedule Table (grouped by harvest date, living Farm crops only)
        sched_tbl = self.query_one("#schedule-table", DataTable)
        sched_tbl.clear(columns=False)
        by_day: Dict[int, List[CropGroup]] = defaultdict(list)
        for g in farm_groups:
            if not g.dead and g.days_left is not None:
                by_day[g.days_left].append(g)

        for dleft in sorted(by_day.keys()):
            day_groups = by_day[dleft]
            total_qty = sum(g.qty for g in day_groups)
            breakdown = ", ".join(f"{g.qty} {g.crop_name}" for g in day_groups)
            date_str = day_groups[0].harvest_date
            days_cell = (
                Text("READY NOW", style="bold green")
                if dleft == 0
                else Text(f"{dleft} day{'s' if dleft != 1 else ''}", style="cyan")
            )
            sched_tbl.add_row(date_str, days_cell, str(total_qty), breakdown)

        # Farm Table
        farm_tbl = self.query_one("#farm-table", DataTable)
        farm_tbl.clear(columns=False)
        for g in farm_groups:
            days_cell = (
                Text("DEAD", style="bold red")
                if g.dead
                else (
                    Text("READY NOW", style="bold green")
                    if g.days_left == 0
                    else Text(f"{g.days_left} day{'s' if g.days_left != 1 else ''}", style="cyan")
                )
            )
            fert_cell = Text(str(g.fert_count), style="bold magenta" if g.fert_count else "dim")
            dry_cell = Text(str(g.dry_count), style="bold yellow" if g.dry_count else "dim")
            farm_tbl.add_row(
                Text(g.crop_name, style="bold white"),
                str(g.qty),
                make_progress_bar(g),
                days_cell,
                g.harvest_date,
                fert_cell,
                dry_cell,
                format_notes(g),
            )

        # Island & Other Table
        other_tbl = self.query_one("#other-table", DataTable)
        other_tbl.clear(columns=False)
        for g in other_groups:
            days_cell = (
                Text("DEAD", style="bold red")
                if g.dead
                else (
                    Text("READY NOW", style="bold green")
                    if g.days_left == 0
                    else Text(f"{g.days_left} day{'s' if g.days_left != 1 else ''}", style="cyan")
                )
            )
            fert_cell = Text(str(g.fert_count), style="bold magenta" if g.fert_count else "dim")
            dry_cell = Text(str(g.dry_count), style="bold yellow" if g.dry_count else "dim")
            other_tbl.add_row(
                Text(g.location_label, style="cyan"),
                Text(g.crop_name, style="bold white"),
                str(g.qty),
                make_progress_bar(g),
                days_cell,
                g.harvest_date,
                fert_cell,
                dry_cell,
                format_notes(g),
            )

        if auto_reloaded:
            self.notify(
                f"{season_title} {report.day}, Year {report.year} — {ready_cnt} ready now",
                title="Save updated!",
                timeout=4,
            )