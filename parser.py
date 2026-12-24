from __future__ import annotations

import json
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from lxml import etree

XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
NS = {"xsi": XSI_NS}
SEASONS = ("spring", "summer", "fall", "winter")
KNOWN_OUTDOOR_LOCATIONS = frozenset(
    {
        "Farm",
        "Town",
        "Forest",
        "Beach",
        "Mountain",
        "BusStop",
        "Backwoods",
        "Railroad",
        "Desert",
        "Woods",
        "BugLand",
    }
)
KNOWN_INDOOR_LOCATIONS = frozenset(
    {
        "FarmHouse",
        "Greenhouse",
        "FarmCave",
        "CommunityCenter",
        "JojaMart",
        "Tunnel",
        "Sewer",
        "Mine",
        "SkullCave",
        "WitchHut",
        "WizardHouse",
        "WizardHouseBasement",
        "AnimalShop",
        "SeedShop",
        "ScienceHouse",
        "Blacksmith",
        "Saloon",
        "HaleyHouse",
        "SamHouse",
        "JoshHouse",
        "Trailer",
        "Trailer_Big",
        "ManorHouse",
        "ElliottHouse",
        "LeahHouse",
        "Tent",
        "BathHouse_Entry",
        "BathHouse_MensLocker",
        "BathHouse_WomensLocker",
        "BathHouse_Pool",
        "Club",
        "SandyHouse",
        "Hospital",
        "HarveyRoom",
        "FishShop",
        "AdventureGuild",
        "Submarine",
        "ArchaeologyHouse",
        "MasteryCave",
        "BoatTunnel",
        "Sunroom",
        "Caldera",
    }
)
SINGLETON_NO_INDEX = frozenset({"Greenhouse", "FarmHouse", "Cellar"})
_TRAILING_GUID_RE = re.compile(
    r"[-_\s]*[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
DATA_FILE = Path(__file__).resolve().parent / "data" / "crops_data.json"
XML_PARSER = etree.XMLParser(huge_tree=True, resolve_entities=False, no_network=True)


@dataclass(frozen=True)
class CropDatabase:
    fertilizers: Dict[str, str]
    crops: Dict[str, Tuple[str, Tuple[str, ...]]]
    regrow_days: Dict[str, int]
    forage_crops: Dict[str, str]


@dataclass(frozen=True)
class CropRecord:
    location: str
    is_pot: bool
    is_forage: bool
    crop_name: str
    valid_seasons: Tuple[str, ...]
    days_left: Optional[int]  # None if dead
    total_days: int
    regrow_days: int
    dead: bool
    watered: bool
    fertilizer_name: Optional[str]
    x: int = 0
    y: int = 0
    is_outdoors: Optional[bool] = None

    @property
    def location_label(self) -> str:
        return f"{self.location} (Garden Pots)" if self.is_pot else self.location


@dataclass(frozen=True)
class CropGroup:
    location_label: str
    crop_name: str
    qty: int
    days_left: Optional[int]
    total_days: int
    regrow_days: int
    dead: bool
    dry_count: int
    fert_count: int
    fert_breakdown: Tuple[Tuple[str, int], ...]
    harvest_date: str
    wither_risk: bool
    tiles: Tuple[Tuple[int, int], ...] = ()


@dataclass(frozen=True)
class SaveReport:
    save_path: Path
    farm_name: str
    player_name: str
    season: str
    day: int
    year: int
    version: str
    mtime_str: str
    parse_ms: float
    records: List[CropRecord]
    empty_fertilized_tiles: Dict[str, Counter[str]]
    farming_level: int = 0
    foraging_level: int = 0
    professions: Tuple[int, ...] = ()
    daily_luck: float = 0.0
    money: int = 0
    total_money_earned: int = 0
    artisan_machines: Dict[str, int] = field(default_factory=dict)
    map_objects: Dict[str, List[Tuple[int, int, str, str]]] = field(default_factory=dict)

    @property
    def has_tiller(self) -> bool:
        return 1 in self.professions

    @property
    def has_artisan(self) -> bool:
        return 4 in self.professions

    @property
    def has_agriculturist(self) -> bool:
        return 5 in self.professions

    @property
    def has_botanist(self) -> bool:
        return 16 in self.professions

    @property
    def farm_label(self) -> str:
        if self.farm_name.lower().endswith("farm"):
            return self.farm_name
        return f"{self.farm_name}'s Farm"

    @property
    def is_old_backup(self) -> bool:
        return self.save_path.name.endswith("_old")

    @property
    def living_crops(self) -> List[CropRecord]:
        return [r for r in self.records if not r.dead and not r.is_forage]

    @property
    def dead_count(self) -> int:
        return sum(1 for r in self.records if r.dead)

    @property
    def ready_count(self) -> int:
        return sum(1 for r in self.living_crops if r.days_left == 0)

    @property
    def fertilized_count(self) -> int:
        return sum(1 for r in self.living_crops if r.fertilizer_name is not None)

    @property
    def dry_count(self) -> int:
        return sum(
            1 for r in self.living_crops if (r.days_left or 0) > 0 and not r.watered
        )

    @property
    def wither_risk_count(self) -> int:
        return sum(
            1
            for r in self.living_crops
            if will_wither_before_harvest(r, self.season, self.day)
        )

    @property
    def fertilizer_totals(self) -> Counter[str]:
        return Counter(
            r.fertilizer_name for r in self.living_crops if r.fertilizer_name
        )


@lru_cache(maxsize=1)
def load_crop_db(path: Path = DATA_FILE) -> CropDatabase:
    raw = json.loads(path.read_text(encoding="utf-8"))
    crops: Dict[str, Tuple[str, Tuple[str, ...]]] = {
        cid: (entry["name"], tuple(entry.get("seasons", ())))
        for cid, entry in raw.get("crops", {}).items()
    }
    return CropDatabase(
        fertilizers={k: str(v) for k, v in raw.get("fertilizers", {}).items()},
        crops=crops,
        regrow_days={k: int(v) for k, v in raw.get("regrow_days", {}).items()},
        forage_crops={k: str(v) for k, v in raw.get("forage_crops", {}).items()},
    )


def clean_id(raw: Optional[str]) -> str:
    if not raw:
        return ""
    s = raw.strip()
    return s[3:] if s.startswith("(O)") else s


def parse_bool(elem: etree._Element, tag: str) -> bool:
    txt = elem.findtext(tag)
    return txt is not None and txt.strip().lower() == "true"


def parse_int(elem: etree._Element, tag: str, default: int = 0) -> int:
    txt = elem.findtext(tag)
    if txt is None:
        return default
    try:
        return int(txt.strip())
    except ValueError:
        return default


def parse_tile_coords(item_elem: etree._Element) -> Tuple[int, int]:
    vec = item_elem.find("./key/Vector2")
    if vec is None:
        return (0, 0)
    x_raw = vec.findtext("X")
    y_raw = vec.findtext("Y")
    try:
        x = int(float(x_raw.strip())) if x_raw is not None else 0
    except ValueError:
        x = 0
    try:
        y = int(float(y_raw.strip())) if y_raw is not None else 0
    except ValueError:
        y = 0
    return (x, y)


def add_game_days(season: str, day: int, year: int, offset: int) -> Tuple[str, int, int]:
    s_idx = SEASONS.index(season) if season in SEASONS else 0
    total = s_idx * 28 + (day - 1) + offset
    new_year = year + (total // 112)
    rem = total % 112
    return SEASONS[rem // 28], (rem % 28) + 1, new_year


def will_wither_before_harvest(rec: CropRecord, season: str, day: int) -> bool:
    if rec.dead or rec.days_left is None or rec.days_left == 0:
        return False
    if (
        rec.location == "Greenhouse"
        or rec.location.startswith("Greenhouse #")
        or rec.location.startswith("Island")
    ):
        return False
    if rec.is_pot:
        if rec.is_outdoors is False:
            return False
        if rec.is_outdoors is None and rec.location not in KNOWN_OUTDOOR_LOCATIONS:
            return False
    if day + rec.days_left <= 28 or not rec.valid_seasons:
        return False

    s_idx = SEASONS.index(season) if season in SEASONS else 0
    seasons_crossed = (day + rec.days_left - 1) // 28
    for step in range(1, seasons_crossed + 1):
        if SEASONS[(s_idx + step) % 4] not in rec.valid_seasons:
            return True
    return False


def get_default_save_dirs() -> List[Path]:
    dirs: List[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            dirs.append(Path(appdata) / "StardewValley" / "Saves")
    else:
        home = Path.home()
        dirs.extend(
            [
                home / ".config" / "StardewValley" / "Saves",
                home / ".var" / "app" / "com.valvesoftware.Steam" / ".config" / "StardewValley" / "Saves",
                home / "Library" / "Application Support" / "StardewValley" / "Saves",
            ]
        )
    return [d for d in dirs if d.is_dir()]


def find_save_files() -> List[Path]:
    saves: List[Path] = []
    for base in get_default_save_dirs():
        for folder in base.iterdir():
            if not folder.is_dir():
                continue
            main_save = folder / folder.name
            if main_save.is_file():
                saves.append(main_save)
    saves.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return saves


def _building_base_name(bld: etree._Element, indoors: etree._Element) -> str:
    raw = (
        bld.findtext("buildingType")
        or indoors.findtext("name")
        or indoors.findtext("uniqueName")
        or "Building"
    ).strip()
    cleaned = _TRAILING_GUID_RE.sub("", raw).strip()
    return cleaned or "Building"


def _resolve_is_outdoors(
    loc_elem: etree._Element,
    loc_name: str,
    *,
    is_building_interior: bool,
) -> bool:
    raw_outdoors = loc_elem.findtext("isOutdoors")
    if raw_outdoors is not None and raw_outdoors.strip():
        return raw_outdoors.strip().lower() == "true"
    if parse_bool(loc_elem, "isGreenhouse"):
        return False
    if is_building_interior:
        return False
    if loc_name in KNOWN_INDOOR_LOCATIONS or loc_name.startswith("Cellar"):
        return False
    return True


def iter_locations(root: etree._Element) -> Iterator[Tuple[str, etree._Element, bool]]:
    building_totals: Counter[str] = Counter()

    def count_buildings(loc_elem: etree._Element) -> None:
        for bld in loc_elem.findall("./buildings/Building"):
            indoors = bld.find("indoors")
            if indoors is not None:
                building_totals[_building_base_name(bld, indoors)] += 1
                count_buildings(indoors)

    top_locations = root.findall("./locations/GameLocation")
    for loc in top_locations:
        count_buildings(loc)

    building_seen: Counter[str] = Counter()

    def walk(
        loc_elem: etree._Element,
        display_name: str,
        *,
        is_building_interior: bool,
    ) -> Iterator[Tuple[str, etree._Element, bool]]:
        is_outdoors = _resolve_is_outdoors(
            loc_elem,
            display_name,
            is_building_interior=is_building_interior,
        )
        yield display_name, loc_elem, is_outdoors
        for bld in loc_elem.findall("./buildings/Building"):
            indoors = bld.find("indoors")
            if indoors is not None:
                base = _building_base_name(bld, indoors)
                building_seen[base] += 1
                if building_totals[base] == 1 and base in SINGLETON_NO_INDEX:
                    bname = base
                else:
                    bname = f"{base} #{building_seen[base]}"
                yield from walk(indoors, bname, is_building_interior=True)

    for loc in top_locations:
        loc_name = (loc.findtext("name") or "Unknown").strip()
        yield from walk(loc, loc_name, is_building_interior=False)


def parse_fertilizer(hoe_dirt: etree._Element, db: CropDatabase) -> Optional[str]:
    fid = clean_id(hoe_dirt.findtext("fertilizer"))
    if not fid or fid == "0":
        return None
    return db.fertilizers.get(fid, f"Unknown Fertilizer ({fid})")


def parse_crop_record(
    hoe_dirt: etree._Element,
    location_name: str,
    is_pot: bool,
    db: CropDatabase,
    x: int = 0,
    y: int = 0,
    is_outdoors: Optional[bool] = None,
) -> Optional[CropRecord]:
    crop_elem = hoe_dirt.find("crop")
    if crop_elem is None:
        return None

    state = parse_int(hoe_dirt, "state", 0)
    watered = state in (1, 2)
    fert_name = parse_fertilizer(hoe_dirt, db)

    dead = parse_bool(crop_elem, "dead")
    is_forage = parse_bool(crop_elem, "forageCrop")
    regrow_days = parse_int(crop_elem, "regrowAfterHarvest", -1)

    if is_forage:
        return None

    raw_harvest = clean_id(crop_elem.findtext("indexOfHarvest"))
    raw_seed = clean_id(crop_elem.findtext("netSeedIndex") or crop_elem.findtext("seedIndex"))

    if regrow_days <= 0:
        regrow_days = db.regrow_days.get(raw_harvest, -1)

    if raw_harvest in db.crops:
        crop_name, valid_seasons = db.crops[raw_harvest]
    elif raw_harvest and raw_harvest != "0":
        crop_name, valid_seasons = (f"Unknown Crop ({raw_harvest})", ())
    elif raw_seed:
        crop_name, valid_seasons = (f"Unknown Seed ({raw_seed})", ())
    else:
        crop_name, valid_seasons = ("Unknown Crop", ())

    if dead:
        days_left: Optional[int] = None
        total_days = 0
    else:
        phase_days = [
            int(el.text.strip())
            for el in crop_elem.findall("./phaseDays/int")
            if el.text and el.text.strip().lstrip("-").isdigit()
        ]
        current_phase = parse_int(crop_elem, "currentPhase", 0)
        day_of_phase = parse_int(crop_elem, "dayOfCurrentPhase", 0)
        # Stardew XML stores "fullGrown" (without "y")
        full_grown = parse_bool(crop_elem, "fullGrown")

        if not phase_days:
            days_left = 0
            total_days = 0
        else:
            last_idx = len(phase_days) - 1 if phase_days[-1] >= 99999 else len(phase_days)
            base_total = sum(d for d in phase_days[:last_idx] if 0 < d < 99999)
            if full_grown:
                days_left = max(0, day_of_phase)
                total_days = regrow_days if regrow_days > 0 else max(day_of_phase, 1)
            elif current_phase >= last_idx:
                days_left = 0
                total_days = base_total
            else:
                days_in_cur = max(0, phase_days[current_phase] - day_of_phase)
                later = sum(
                    d for d in phase_days[current_phase + 1 : last_idx] if 0 < d < 99999
                )
                days_left = days_in_cur + later
                total_days = base_total

    return CropRecord(
        location=location_name,
        is_pot=is_pot,
        is_forage=False,
        crop_name=crop_name,
        valid_seasons=valid_seasons,
        days_left=days_left,
        total_days=total_days,
        regrow_days=regrow_days,
        dead=dead,
        watered=watered,
        fertilizer_name=fert_name,
        x=x,
        y=y,
        is_outdoors=is_outdoors,
    )


def parse_save(save_path: Path) -> SaveReport:
    t0 = time.perf_counter()
    db = load_crop_db()
    tree = etree.parse(str(save_path), XML_PARSER)
    root = tree.getroot()

    farm_name = root.findtext("./player/farmName") or "Unknown Farm"
    player_name = root.findtext("./player/name") or "Farmer"
    season = (root.findtext("currentSeason") or "spring").strip().lower()
    day = parse_int(root, "dayOfMonth", 1)
    year = parse_int(root, "year", 1)
    version = root.findtext("gameVersion") or "unknown"
    mtime_str = datetime.fromtimestamp(save_path.stat().st_mtime).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    records: List[CropRecord] = []
    empty_fertilized_tiles: Dict[str, Counter[str]] = defaultdict(Counter)
    map_objects: Dict[str, List[Tuple[int, int, str, str]]] = defaultdict(list)
    xsi_type_attr = f"{{{XSI_NS}}}type"

    for loc_name, loc_elem, is_outdoors in iter_locations(root):
        for item in loc_elem.findall("./terrainFeatures/item"):
            hd = item.find("./value/TerrainFeature")
            if hd is None or hd.get(xsi_type_attr) != "HoeDirt":
                continue
            tx, ty = parse_tile_coords(item)
            rec = parse_crop_record(
                hd,
                loc_name,
                is_pot=False,
                db=db,
                x=tx,
                y=ty,
                is_outdoors=is_outdoors,
            )
            if rec is not None:
                records.append(rec)
            else:
                fert = parse_fertilizer(hd, db)
                if fert:
                    empty_fertilized_tiles[loc_name][fert] += 1

        for item in loc_elem.findall("./objects/item"):
            pot = item.find("./value/Object")
            if pot is None:
                continue
            obj_name = (pot.findtext("name") or "").strip()
            obj_low = obj_name.lower()
            obj_type = pot.get(xsi_type_attr) or ""
            if "sprinkler" in obj_low:
                otx, oty = parse_tile_coords(item)
                map_objects[loc_name].append((otx, oty, "sprinkler", obj_name or "Sprinkler"))
            elif "scarecrow" in obj_low or "rarecrow" in obj_low:
                otx, oty = parse_tile_coords(item)
                map_objects[loc_name].append((otx, oty, "scarecrow", obj_name or "Scarecrow"))
            elif obj_type == "Chest" or "chest" in obj_low:
                otx, oty = parse_tile_coords(item)
                map_objects[loc_name].append((otx, oty, "chest", obj_name or "Chest"))
            if obj_type != "IndoorPot":
                continue
            hd = pot.find("./hoeDirt")
            if hd is None:
                continue
            if hd.find("crop") is None and hd.find("fertilizer") is None:
                nested = hd.find("./HoeDirt")
                if nested is not None:
                    hd = nested
            tx, ty = parse_tile_coords(item)
            rec = parse_crop_record(
                hd,
                loc_name,
                is_pot=True,
                db=db,
                x=tx,
                y=ty,
                is_outdoors=is_outdoors,
            )
            if rec is not None:
                records.append(rec)
            else:
                fert = parse_fertilizer(hd, db)
                if fert:
                    empty_fertilized_tiles[f"{loc_name} (Garden Pots)"][fert] += 1
            
    parse_ms = (time.perf_counter() - t0) * 1000.0
    def _safe_int(text: Optional[str], default: int = 0) -> int:
        try:
            return int(text) if text is not None and text.strip() != "" else default
        except ValueError:
            return default

    def _safe_float(text: Optional[str], default: float = 0.0) -> float:
        try:
            return float(text) if text is not None and text.strip() != "" else default
        except ValueError:
            return default

    farming_level = _safe_int(root.findtext("./player/farmingLevel"), 0)
    foraging_level = _safe_int(root.findtext("./player/foragingLevel"), 0)
    professions = tuple(
        _safe_int(el.text)
        for el in root.findall("./player/professions/int")
        if el.text is not None and el.text.strip().isdigit()
    )
    luck_text = root.findtext("dailyLuck")
    if luck_text is None:
        luck_text = root.findtext("sharedDailyLuck")
    daily_luck = _safe_float(luck_text, 0.0)
    money = _safe_int(root.findtext("./player/money"), 0)
    total_money_earned = _safe_int(root.findtext("./player/totalMoneyEarned"), 0)

    tracked_machines = {"Keg", "Preserves Jar", "Dehydrator", "Cask"}
    machine_counts: Counter[str] = Counter()
    house_level = _safe_int(root.findtext("./player/houseUpgradeLevel"), 0)
    for loc in root.findall("./locations/GameLocation"):
        loc_nm = loc.findtext("name") or ""
        if loc_nm.startswith("Cellar"):
            if loc_nm != "Cellar" or house_level < 3:
                continue
        for obj in loc.findall("./objects/item/value/Object"):
            nm = obj.findtext("name")
            if nm in tracked_machines:
                machine_counts[nm] += 1
        for bld in loc.findall("./buildings/Building"):
            indoors = bld.find("indoors")
            if indoors is None:
                continue
            for obj in indoors.findall("./objects/item/value/Object"):
                nm = obj.findtext("name")
                if nm in tracked_machines:
                    machine_counts[nm] += 1
    return SaveReport(
        save_path=save_path,
        farm_name=farm_name,
        player_name=player_name,
        season=season,
        day=day,
        year=year,
        version=version,
        mtime_str=mtime_str,
        parse_ms=parse_ms,
        records=records,
        empty_fertilized_tiles=empty_fertilized_tiles,
        farming_level=farming_level,
        foraging_level=foraging_level, 
        professions=professions, 
        daily_luck=daily_luck, 
        money=money, 
        total_money_earned=total_money_earned, 
        artisan_machines=dict(machine_counts),
        map_objects=dict(map_objects),
    )


def parse_with_retry(
    save_path: Path, retries: int = 5, delay: float = 0.3
) -> SaveReport:
    last_err: Optional[Exception] = None
    for _ in range(retries):
        try:
            return parse_save(save_path)
        except (OSError, etree.XMLSyntaxError) as exc:
            last_err = exc
            time.sleep(delay)
    raise last_err if last_err else RuntimeError("Failed to parse save file.")


def group_crops(
    records: List[CropRecord],
    season: str,
    day: int,
    year: int,
    include_location: bool = False,
) -> List[CropGroup]:
    buckets: Dict[Tuple[str, str, Optional[int], bool, int], List[CropRecord]] = defaultdict(list)
    for r in records:
        loc_key = r.location_label if include_location else "Farm"
        buckets[(loc_key, r.crop_name, r.days_left, r.dead, r.regrow_days)].append(r)

    def sort_key(
        item: Tuple[Tuple[str, str, Optional[int], bool, int], List[CropRecord]]
    ) -> Tuple[int, int, str, str]:
        (loc_key, cname, dleft, is_dead, _), _ = item
        if is_dead:
            return (2, 9999, loc_key, cname)
        return (0 if dleft == 0 else 1, dleft or 0, loc_key, cname)

    groups: List[CropGroup] = []
    for (loc_key, cname, dleft, is_dead, regrow), grp in sorted(buckets.items(), key=sort_key):
        sample = grp[0]
        f_counter = Counter(r.fertilizer_name for r in grp if r.fertilizer_name)
        dry_cnt = sum(
            1 for r in grp if not r.dead and not r.watered and (r.days_left or 0) > 0
        )
        if is_dead:
            date_str = "-"
        elif dleft == 0:
            date_str = f"{season.title()} {day}"
        else:
            hs, hd_num, hy = add_game_days(season, day, year, dleft or 0)
            date_str = f"{hs.title()} {hd_num}" + (f" Y{hy}" if hy != year else "")

        tiles = tuple(sorted((r.x, r.y) for r in grp))
        groups.append(
            CropGroup(
                location_label=sample.location_label if include_location else loc_key,
                crop_name=cname,
                qty=len(grp),
                days_left=dleft,
                total_days=sample.total_days,
                regrow_days=regrow,
                dead=is_dead,
                dry_count=dry_cnt,
                fert_count=sum(f_counter.values()),
                fert_breakdown=tuple(f_counter.most_common()),
                harvest_date=date_str,
                wither_risk=any(will_wither_before_harvest(r, season, day) for r in grp),
                tiles=tiles,
            )
        )
    return groups


if __name__ == "__main__":
    saves = find_save_files()
    if not saves:
        print("No Stardew Valley saves found.")
    else:
        rep = parse_with_retry(saves[0])
        sample_coords = [(r.crop_name, r.x, r.y) for r in rep.living_crops[:3]]
        print(
            f"{rep.farm_label} | {rep.season.title()} {rep.day}, Year {rep.year} | "
            f"Living: {len(rep.living_crops)} | Ready: {rep.ready_count} | "
            f"Dead: {rep.dead_count} | Parsed in {rep.parse_ms:.0f} ms | Sample: {sample_coords}"
        )