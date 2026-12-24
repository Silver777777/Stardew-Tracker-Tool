from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from parser import CropRecord, SaveReport, will_wither_before_harvest

DATA_FILE = Path(__file__).resolve().parent / "data" / "crops_data.json"

FERTILIZER_QUALITY_LEVEL: Dict[str, int] = {
    "Basic Fertilizer": 1,
    "Quality Fertilizer": 2,
    "Deluxe Fertilizer": 3,
}

QUALITY_MULTIPLIERS: Dict[str, float] = {
    "normal": 1.0,
    "silver": 1.25,
    "gold": 1.5,
    "iridium": 2.0,
}


@dataclass(frozen=True)
class EconomicsData:
    crop_econ: Dict[str, Dict]
    name_to_id: Dict[str, str]
    fert_name_to_cost: Dict[str, int]
    fert_name_to_id: Dict[str, str]


@lru_cache(maxsize=1)
def load_economics() -> EconomicsData:
    raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    crop_econ = raw.get("crop_economics", {})
    crops = raw.get("crops", {})
    ferts = raw.get("fertilizers", {})
    fert_costs_raw = raw.get("fertilizer_costs", {})

    name_to_id: Dict[str, str] = {}
    for cid, meta in crops.items():
        if isinstance(meta, dict) and "name" in meta:
            name_to_id[meta["name"]] = str(cid)

    fert_name_to_cost: Dict[str, int] = {}
    fert_name_to_id: Dict[str, str] = {}
    for fid, fname in ferts.items():
        fert_name_to_id[fname] = str(fid)
        entry = fert_costs_raw.get(str(fid), {})
        fert_name_to_cost[fname] = int(entry.get("cost", 0)) if isinstance(entry, dict) else int(entry or 0)

    return EconomicsData(
        crop_econ=crop_econ,
        name_to_id=name_to_id,
        fert_name_to_cost=fert_name_to_cost,
        fert_name_to_id=fert_name_to_id,
    )


@dataclass(frozen=True)
class AnalyticsOptions:
    farming_level: int = 0
    foraging_level: int = 0
    food_buff: int = 0
    has_tiller: bool = False
    has_artisan: bool = False
    has_botanist: bool = False
    include_fertilizer_cost: bool = True
    regrow_seed_is_sunk: bool = False

    @property
    def effective_farming_level(self) -> int:
        return max(0, self.farming_level + self.food_buff)

    @classmethod
    def from_report(cls, report: SaveReport) -> "AnalyticsOptions":
        return cls(
            farming_level=report.farming_level,
            foraging_level=report.foraging_level,
            food_buff=0,
            has_tiller=report.has_tiller,
            has_artisan=report.has_artisan,
            has_botanist=report.has_botanist,
        )


@dataclass(frozen=True)
class QualityProbs:
    normal: float
    silver: float
    gold: float
    iridium: float

    def as_dict(self) -> Dict[str, float]:
        return {
            "normal": self.normal,
            "silver": self.silver,
            "gold": self.gold,
            "iridium": self.iridium,
        }


def compute_quality_probs(
    farming_level: int,
    fertilizer_name: Optional[str],
    *,
    is_forage_crop: bool = False,
    foraging_level: int = 0,
    has_botanist: bool = False,
) -> QualityProbs:
    if is_forage_crop:
        if has_botanist:
            return QualityProbs(0.0, 0.0, 0.0, 1.0)
        p_gold = max(0.0, min(1.0, foraging_level / 30.0))
        p_silver_roll = max(0.0, min(1.0, foraging_level / 15.0))
        p_silver = (1.0 - p_gold) * p_silver_roll
        p_normal = max(0.0, 1.0 - p_gold - p_silver)
        return QualityProbs(p_normal, p_silver, p_gold, 0.0)

    fert_q = FERTILIZER_QUALITY_LEVEL.get(fertilizer_name or "", 0)
    cg = 0.2 * (farming_level / 10.0) + 0.2 * fert_q * ((farming_level + 2.0) / 12.0) + 0.01
    cs = min(0.75, cg * 2.0)

    p_gold_roll = max(0.0, min(1.0, cg))
    p_silver_roll = max(0.0, min(1.0, cs))

    if fert_q >= 3:
        p_irid = max(0.0, min(1.0, cg / 2.0))
        rem = 1.0 - p_irid
        p_gold = rem * p_gold_roll
        p_silver = max(0.0, rem - p_gold)
        return QualityProbs(0.0, p_silver, p_gold, p_irid)

    p_gold = p_gold_roll
    p_silver = (1.0 - p_gold) * p_silver_roll
    p_normal = max(0.0, 1.0 - p_gold - p_silver)
    return QualityProbs(p_normal, p_silver, p_gold, 0.0)


def raw_unit_price(base_price: int, quality: str, apply_tiller: bool) -> int:
    price = int(base_price * QUALITY_MULTIPLIERS[quality])
    if apply_tiller:
        price = int(price * 1.1)
    return price


def _artisan_price(base_unit: int, artisan_bonus: bool) -> int:
    return int(base_unit * 1.4) if artisan_bonus else base_unit


def daily_luck_label(daily_luck: float) -> Tuple[str, str]:
    if daily_luck >= 0.07:
        return "Very Happy (Iridium Star)", "#3ddc84"
    if daily_luck >= 0.02:
        return "Good Humor", "#56d4dd"
    if daily_luck > -0.02:
        return "Neutral", "#cbd5e1"
    if daily_luck > -0.07:
        return "Somewhat Annoyed", "#facc15"
    return "Very Displeased", "#f87171"


@dataclass(frozen=True)
class CropProfitRow:
    location_label: str
    crop_name: str
    crop_id: str
    qty: int
    avg_yield: float
    total_items: float
    days_left_min: int
    days_left_max: int
    wither_count: int
    cost_basis: float
    raw_ev: float
    keg_ev: Optional[float]
    jar_ev: Optional[float]
    dehydrator_ev: Optional[float]
    best_strategy: str
    best_ev: float
    net_profit: float
    roi_pct: Optional[float]
    profit_per_tile: float
    profit_per_day: Optional[float]
    avg_probs: QualityProbs
    keg_label: str
    jar_label: str
    dehydrator_label: str


@dataclass(frozen=True)
class ForecastBucket:
    label: str
    tile_count: int
    raw_ev: float
    best_ev: float
    cost_basis: float
    net_best: float


@dataclass(frozen=True)
class FarmAnalyticsSummary:
    rows: List[CropProfitRow]
    forecasts: List[ForecastBucket]
    total_tiles: int
    total_cost_basis: float
    total_raw_ev: float
    total_best_ev: float
    total_net_raw: float
    total_net_best: float
    overall_roi_pct: Optional[float]
    ready_tiles: int
    ready_raw_ev: float
    ready_best_ev: float
    artisan_uplift: float
    empty_fert_cost: float
    daily_luck: float
    daily_luck_tier: str
    daily_luck_color: str
    artisan_machines: Dict[str, int]


def _per_crop_artisan_evs(
    econ: Dict,
    total_items: float,
    has_artisan: bool,
) -> Tuple[Optional[float], str, Optional[float], str, Optional[float], str]:
    base = int(econ.get("base", 0))
    cat = econ.get("cat", "")

    keg_ev: Optional[float] = None
    keg_label = "—"
    if econ.get("keg"):
        keg_inputs = int(econ.get("keg_inputs", 1))
        keg_art = bool(econ.get("keg_artisan", True)) and has_artisan
        if "keg_price" in econ:
            out_price = _artisan_price(int(econ["keg_price"]), keg_art)
            keg_label = econ.get("keg_name", "Keg")
        elif cat in ("fruit", "forage_fruit"):
            out_price = _artisan_price(int(base * 3), keg_art)
            keg_label = "Wine"
        else:
            out_price = _artisan_price(int(base * 2.25), keg_art)
            keg_label = "Juice"
        keg_ev = total_items * (out_price / max(1, keg_inputs))

    jar_ev: Optional[float] = None
    jar_label = "—"
    if econ.get("jar"):
        if "jar_price" in econ:
            out_price = _artisan_price(int(econ["jar_price"]), has_artisan)
            jar_label = econ.get("jar_name", "Jar")
        else:
            out_price = _artisan_price(int(base * 2 + 50), has_artisan)
            jar_label = "Jelly" if cat in ("fruit", "forage_fruit") else "Pickles"
        jar_ev = total_items * out_price

    dehydrator_ev: Optional[float] = None
    dehydrator_label = "—"
    if econ.get("dehydrator"):
        d_inputs = int(econ.get("dehydrator_inputs", 5))
        if "dehydrator_price" in econ:
            out_price = _artisan_price(int(econ["dehydrator_price"]), has_artisan)
            dehydrator_label = econ.get("dehydrator_name", "Dried")
        else:
            out_price = _artisan_price(int(7.5 * base + 25), has_artisan)
            dehydrator_label = "Dried Mushrooms" if cat == "forage_mushroom" else "Dried Fruit"
        dehydrator_ev = total_items * (out_price / max(1, d_inputs))

    return keg_ev, keg_label, jar_ev, jar_label, dehydrator_ev, dehydrator_label


def analyze_report(report: SaveReport, opts: Optional[AnalyticsOptions] = None) -> FarmAnalyticsSummary:
    if opts is None:
        opts = AnalyticsOptions.from_report(report)
    data = load_economics()

    grouped: Dict[Tuple[str, str], List[CropRecord]] = defaultdict(list)
    for rec in report.living_crops:
        grouped[(rec.location_label, rec.crop_name)].append(rec)

    rows: List[CropProfitRow] = []
    bucket_defs = [
        ("Ready Now", lambda d: d == 0),
        ("Next 1–3 Days", lambda d: 1 <= d <= 3),
        ("Next 4–7 Days", lambda d: 4 <= d <= 7),
        ("8+ Days (Later)", lambda d: d >= 8),
    ]
    bucket_acc = {lbl: [0, 0.0, 0.0, 0.0] for lbl, _ in bucket_defs}
    wither_acc = [0, 0.0, 0.0, 0.0]

    for (loc, crop_name), recs in sorted(grouped.items()):
        cid = data.name_to_id.get(crop_name, "")
        econ = data.crop_econ.get(cid, {})
        if not econ:
            continue

        base = int(econ.get("base", 0))
        seed_cost = int(econ.get("seed", 0))
        avg_yield = float(econ.get("avg_yield", 1.0))
        apply_tiller = bool(econ.get("tiller", False)) and opts.has_tiller
        is_forage_cat = str(econ.get("cat", "")).startswith("forage")

        tile_qty = len(recs)
        total_items = 0.0
        cost_basis = 0.0
        raw_ev = 0.0
        keg_sum = 0.0
        jar_sum = 0.0
        deh_sum = 0.0
        has_keg = has_jar = has_deh = False
        keg_lbl = jar_lbl = deh_lbl = "—"

        p_n = p_s = p_g = p_i = 0.0
        days_list: List[int] = []
        wither_cnt = 0

        for r in recs:
            d_left = int(r.days_left or 0)
            days_list.append(d_left)
            will_wither = will_wither_before_harvest(r, report.season, report.day)
            if will_wither:
                wither_cnt += 1

            tile_seed = 0.0 if (opts.regrow_seed_is_sunk and r.regrow_days > 0) else float(seed_cost)
            tile_fert = (
                float(data.fert_name_to_cost.get(r.fertilizer_name or "", 0))
                if opts.include_fertilizer_cost
                else 0.0
            )
            tile_cost = tile_seed + tile_fert
            cost_basis += tile_cost

            if will_wither:
                wither_acc[0] += 1
                wither_acc[3] += tile_cost
                continue

            probs = compute_quality_probs(
                opts.effective_farming_level,
                r.fertilizer_name,
                is_forage_crop=is_forage_cat,
                foraging_level=opts.foraging_level,
                has_botanist=opts.has_botanist,
            )
            p_n += probs.normal
            p_s += probs.silver
            p_g += probs.gold
            p_i += probs.iridium

            # Stardew Crop.cs: الحبة الأولى تأخذ احتمالات الجودة، والإضافيات دائماً Normal
            first_ev = (
                probs.normal * raw_unit_price(base, "normal", apply_tiller)
                + probs.silver * raw_unit_price(base, "silver", apply_tiller)
                + probs.gold * raw_unit_price(base, "gold", apply_tiller)
                + probs.iridium * raw_unit_price(base, "iridium", apply_tiller)
            )
            extra_yield = max(0.0, avg_yield - 1.0)
            tile_raw = first_ev + extra_yield * raw_unit_price(base, "normal", apply_tiller)
            raw_ev += tile_raw
            total_items += avg_yield

            tk, kl, tj, jl, td, dl = _per_crop_artisan_evs(econ, avg_yield, opts.has_artisan)
            tile_best = tile_raw
            if tk is not None:
                has_keg = True
                keg_lbl = kl
                keg_sum += tk
                tile_best = max(tile_best, tk)
            if tj is not None:
                has_jar = True
                jar_lbl = jl
                jar_sum += tj
                tile_best = max(tile_best, tj)
            if td is not None:
                has_deh = True
                deh_lbl = dl
                deh_sum += td
                tile_best = max(tile_best, td)

            for b_lbl, pred in bucket_defs:
                if pred(d_left):
                    bucket_acc[b_lbl][0] += 1
                    bucket_acc[b_lbl][1] += tile_raw
                    bucket_acc[b_lbl][2] += tile_best
                    bucket_acc[b_lbl][3] += tile_cost
                    break

        surviving = tile_qty - wither_cnt
        denom = max(1, surviving)
        avg_probs = QualityProbs(p_n / denom, p_s / denom, p_g / denom, p_i / denom)

        candidates: List[Tuple[str, float]] = [("Raw", raw_ev)]
        if has_keg:
            candidates.append((f"Keg ({keg_lbl})", keg_sum))
        if has_jar:
            candidates.append((f"Jar ({jar_lbl})", jar_sum))
        if has_deh:
            candidates.append((f"Dehydrator ({deh_lbl})", deh_sum))
        best_strategy, best_ev = max(candidates, key=lambda x: x[1])

        net_profit = best_ev - cost_basis
        roi_pct = ((net_profit / cost_basis) * 100.0) if cost_basis > 0 else None
        d_min = min(days_list) if days_list else 0
        d_max = max(days_list) if days_list else 0
        ppd = (net_profit / tile_qty / d_max) if (tile_qty > 0 and d_max > 0) else None

        rows.append(
            CropProfitRow(
                location_label=loc,
                crop_name=crop_name,
                crop_id=cid,
                qty=tile_qty,
                avg_yield=avg_yield,
                total_items=total_items,
                days_left_min=d_min,
                days_left_max=d_max,
                wither_count=wither_cnt,
                cost_basis=cost_basis,
                raw_ev=raw_ev,
                keg_ev=keg_sum if has_keg else None,
                jar_ev=jar_sum if has_jar else None,
                dehydrator_ev=deh_sum if has_deh else None,
                best_strategy=best_strategy,
                best_ev=best_ev,
                net_profit=net_profit,
                roi_pct=roi_pct,
                profit_per_tile=(net_profit / tile_qty) if tile_qty else 0.0,
                profit_per_day=ppd,
                avg_probs=avg_probs,
                keg_label=keg_lbl,
                jar_label=jar_lbl,
                dehydrator_label=deh_lbl,
            )
        )

    rows.sort(key=lambda r: r.net_profit, reverse=True)

    forecasts: List[ForecastBucket] = [
        ForecastBucket(
            label=lbl,
            tile_count=int(vals[0]),
            raw_ev=vals[1],
            best_ev=vals[2],
            cost_basis=vals[3],
            net_best=vals[2] - vals[3],
        )
        for lbl, _ in bucket_defs
        for vals in [bucket_acc[lbl]]
    ]
    if wither_acc[0] > 0:
        forecasts.append(
            ForecastBucket(
                label="At Wither Risk (0g EV)",
                tile_count=int(wither_acc[0]),
                raw_ev=0.0,
                best_ev=0.0,
                cost_basis=wither_acc[3],
                net_best=-wither_acc[3],
            )
        )

    total_tiles = sum(r.qty for r in rows)
    total_cost = sum(r.cost_basis for r in rows)
    total_raw = sum(r.raw_ev for r in rows)
    total_best = sum(r.best_ev for r in rows)
    overall_roi = (((total_best - total_cost) / total_cost) * 100.0) if total_cost > 0 else None

    empty_fert_cost = 0.0
    if opts.include_fertilizer_cost:
        for cnts in report.empty_fertilized_tiles.values():
            for fname, cnt in cnts.items():
                empty_fert_cost += data.fert_name_to_cost.get(fname, 0) * cnt

    luck_tier, luck_color = daily_luck_label(report.daily_luck)
    ready_b = forecasts[0] if forecasts else ForecastBucket("Ready Now", 0, 0.0, 0.0, 0.0, 0.0)

    return FarmAnalyticsSummary(
        rows=rows,
        forecasts=forecasts,
        total_tiles=total_tiles,
        total_cost_basis=total_cost,
        total_raw_ev=total_raw,
        total_best_ev=total_best,
        total_net_raw=total_raw - total_cost,
        total_net_best=total_best - total_cost,
        overall_roi_pct=overall_roi,
        ready_tiles=ready_b.tile_count,
        ready_raw_ev=ready_b.raw_ev,
        ready_best_ev=ready_b.best_ev,
        artisan_uplift=total_best - total_raw,
        empty_fert_cost=empty_fert_cost,
        daily_luck=report.daily_luck,
        daily_luck_tier=luck_tier,
        daily_luck_color=luck_color,
        artisan_machines=dict(report.artisan_machines),
    )


# ===== RNG Score & Realized vs Expected =====

@dataclass(frozen=True)
class HarvestRngResult:
    crop_name: str
    total_rolled_items: int
    expected_value: float
    realized_value: float
    value_delta: float
    value_delta_pct: float
    std_dev: float
    z_score: float
    rng_score: float  # 0..100 حيث 50 = متوسط متوقع تماماً
    verdict: str


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def evaluate_harvest_rng(
    crop_name: str,
    fertilizer_name: Optional[str],
    n_normal: int,
    n_silver: int,
    n_gold: int,
    n_iridium: int,
    opts: AnalyticsOptions,
) -> HarvestRngResult:
    data = load_economics()
    cid = data.name_to_id.get(crop_name, "")
    econ = data.crop_econ.get(cid, {})
    base = int(econ.get("base", 0))
    is_forage_cat = str(econ.get("cat", "")).startswith("forage")
    apply_tiller = bool(econ.get("tiller", False)) and opts.has_tiller

    counts = {
        "normal": max(0, n_normal),
        "silver": max(0, n_silver),
        "gold": max(0, n_gold),
        "iridium": max(0, n_iridium),
    }
    n_total = sum(counts.values())
    if n_total <= 0 or base <= 0:
        return HarvestRngResult(crop_name, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 50.0, "No data")

    probs = compute_quality_probs(
        opts.effective_farming_level,
        fertilizer_name,
        is_forage_crop=is_forage_cat,
        foraging_level=opts.foraging_level,
        has_botanist=opts.has_botanist,
    ).as_dict()
    prices = {q: raw_unit_price(base, q, apply_tiller) for q in probs}

    ev_one = sum(probs[q] * prices[q] for q in probs)
    var_one = sum(probs[q] * ((prices[q] - ev_one) ** 2) for q in probs)

    expected_total = n_total * ev_one
    realized_total = sum(counts[q] * prices[q] for q in probs)
    std_total = math.sqrt(n_total * var_one)

    if std_total > 1e-9:
        z = (realized_total - expected_total) / std_total
        score = _norm_cdf(z) * 100.0
    else:
        z = 0.0
        score = 50.0 if abs(realized_total - expected_total) < 1e-6 else (100.0 if realized_total > expected_total else 0.0)

    delta = realized_total - expected_total
    delta_pct = (delta / expected_total * 100.0) if expected_total > 0 else 0.0

    if score >= 80:
        verdict = "Very Lucky"
    elif score >= 60:
        verdict = "Lucky"
    elif score >= 40:
        verdict = "Average"
    elif score >= 20:
        verdict = "Unlucky"
    else:
        verdict = "Very Unlucky"

    return HarvestRngResult(
        crop_name=crop_name,
        total_rolled_items=n_total,
        expected_value=expected_total,
        realized_value=float(realized_total),
        value_delta=delta,
        value_delta_pct=delta_pct,
        std_dev=std_total,
        z_score=z,
        rng_score=score,
        verdict=verdict,
    )