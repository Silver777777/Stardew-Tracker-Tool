# Stardew Tracker Tool

A standalone, read-only desktop app for Stardew Valley. Unlike mods, it requires no SMAPI and never touches your game or save files—just fast, live tracking in the background for vanilla players.

It's still in beta (`v0.1.0-beta`), so expect a few rough edges. If something breaks, just open an issue.

## What it does
- Reads your save file directly from `%APPDATA%\StardewValley\Saves`
- Tracks crop growth and wither risk across the Farm, Greenhouse, Ginger Island, and Garden Pots
- Keeps daily crop history and basic profit/cost stats locally in `%APPDATA%\StardewTracker`
- Runs without admin rights

## Download
Grab `Stardew.Tracker.Tool.v0.1.0-beta.exe` from the [v0.1.0-beta release](https://github.com/Silver777777/Stardew-Tracker-Tool/releases/tag/v0.1.0-beta).

### Note on Windows Defender / SmartScreen
Because the `.exe` is unsigned and packed with PyInstaller (`--onefile`):
- Windows SmartScreen will probably pop up the first time you run it. Click **More info** -> **Run anyway**.
- [VirusTotal scan (3/68)](https://www.virustotal.com/gui/file/afa8128e076e459e376a65deb3c80e0f513653458018960a2037d7761bf7afda) — Microsoft flags it as `Wacatac.B!ml` along with two smaller engines, which is a common false positive for PyInstaller executables.

If you don't want to run the prebuilt binary, the full source is right here.

## Running from source
```bash
git clone https://github.com/Silver777777/Stardew-Tracker-Tool.git
cd Stardew-Tracker-Tool
uv run main.py
```
