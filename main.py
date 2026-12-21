from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from rich import box
from rich.console import Console
from rich.prompt import IntPrompt
from rich.table import Table

from parser import find_save_files, parse_with_retry
from ui.main_window import run_app


def resolve_cli_save(cli_arg: Optional[str]) -> Optional[Path]:
    if not cli_arg:
        return None
    p = Path(cli_arg.strip('"').strip("'")).expanduser()
    if p.is_dir() and (p / p.name).is_file():
        return p / p.name
    if p.is_file():
        return p
    print(f"Error: File not found: {p}", file=sys.stderr)
    sys.exit(1)


def choose_save_file(cli_arg: Optional[str]) -> Path:
    resolved = resolve_cli_save(cli_arg)
    if resolved is not None:
        return resolved

    console = Console()
    saves = find_save_files()
    if not saves:
        console.print("[yellow]Could not auto-detect any Stardew Valley save files.[/]")
        user_path = console.input("[bold]Paste full path to your save file:[/] ").strip()
        return choose_save_file(user_path)

    if len(saves) == 1:
        return saves[0]

    table = Table(title="Available Stardew Valley Saves", box=box.ROUNDED)
    table.add_column("#", style="cyan bold", justify="right")
    table.add_column("Save File", style="white")
    table.add_column("Last Modified", style="dim")
    for idx, sp in enumerate(saves, start=1):
        mtime = datetime.fromtimestamp(sp.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        table.add_row(str(idx), sp.name, mtime)

    console.print(table)
    while True:
        choice = IntPrompt.ask("Select save number", default=1)
        if 1 <= choice <= len(saves):
            return saves[choice - 1]
        console.print(f"[red]Please enter a number between 1 and {len(saves)}.[/]")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stardew Valley 1.6 Crop & Fertilizer Tracker")
    parser.add_argument("save_path", nargs="?", help="Optional path to save file or save folder")
    parser.add_argument("--once", action="store_true", help="Print a quick summary and exit")
    args = parser.parse_args()

    if args.once:
        save_path = choose_save_file(args.save_path)
        rep = parse_with_retry(save_path)
        print(
            f"{rep.farm_label} | {rep.season.title()} {rep.day}, Year {rep.year} | "
            f"Living: {len(rep.living_crops)} | Ready: {rep.ready_count} | "
            f"Fertilized: {rep.fertilized_count}/{len(rep.living_crops)} | "
            f"Dead: {rep.dead_count} | Dry: {rep.dry_count} | Wither Risk: {rep.wither_risk_count}"
        )
        return

    initial_save = resolve_cli_save(args.save_path)
    sys.exit(run_app(initial_save))


if __name__ == "__main__":
    main()