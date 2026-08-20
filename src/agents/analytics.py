from __future__ import annotations

from math import sqrt
from typing import Any, Dict, List


def _pearson(xs: List[float], ys: List[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0
    xs = xs[:n]
    ys = ys[:n]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den_x = sqrt(sum((x - mx) ** 2 for x in xs))
    den_y = sqrt(sum((y - my) ** 2 for y in ys))
    if den_x == 0 or den_y == 0:
        return 0.0
    return num / (den_x * den_y)


def water_drop_analysis(
    rows: List[Dict[str, Any]], rapid_drop_threshold: float = 8.0
) -> Dict[str, Any]:
    values = [r.get("water") for r in rows if r.get("water") is not None]
    if len(values) < 5:
        return {"trend": "insufficient_data", "rapid_drop": False, "score": 0.0}
    newest = values[0]
    older = values[min(4, len(values) - 1)]
    delta = newest - older
    rapid_drop = delta <= -abs(rapid_drop_threshold)
    return {
        "trend": "decreasing" if delta < 0 else "stable_or_increasing",
        "rapid_drop": rapid_drop,
        "score": round(abs(delta), 3),
        "delta_5_points": round(delta, 3),
    }


def gas_correlation_analysis(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    nh3 = [float(r["nh3"]) for r in rows if r.get("nh3") is not None]
    h2s = [float(r["h2s"]) for r in rows if r.get("h2s") is not None]
    co2 = [float(r["co2"]) for r in rows if r.get("co2") is not None]
    ch4 = [float(r["ch4"]) for r in rows if r.get("ch4") is not None]
    footfall = [float(r["person_count"]) for r in rows if r.get("person_count") is not None]
    water = [float(r["water"]) for r in rows if r.get("water") is not None]
    return {
        "corr_nh3_h2s": round(_pearson(nh3, h2s), 4),
        "corr_co2_footfall": round(_pearson(co2, footfall), 4),
        "corr_nh3_footfall": round(_pearson(nh3, footfall), 4),
        "corr_water_footfall": round(_pearson(water, footfall), 4),
        "corr_ch4_co2": round(_pearson(ch4, co2), 4),
        "sample_size": len(rows),
    }


def crowd_routing_suggestions(
    latest_rows: List[Dict[str, Any]], top_k: int = 5
) -> List[Dict[str, Any]]:
    """Prefer toilets with lowest current footfall for routing."""
    valid = [r for r in latest_rows if r.get("device_id")]
    ranked = sorted(
        valid,
        key=lambda r: float(r.get("person_count") or 0),
    )
    out: List[Dict[str, Any]] = []
    for r in ranked[: max(1, top_k)]:
        out.append(
            {
                "device_id": r.get("device_id"),
                "sensor_id": r.get("sensor_id"),
                "name": r.get("name"),
                "location": r.get("location"),
                "person_count": r.get("person_count"),
            }
        )
    return out


def water_footfall_stress_notes(
    latest_rows: List[Dict[str, Any]],
    water_histories: Dict[str, List[Dict[str, Any]]],
    rapid_drop_threshold: float,
    high_footfall: float,
) -> List[str]:
    """Flags high footfall combined with rapid water decrease (refill risk)."""
    notes: List[str] = []
    for row in latest_rows:
        did = str(row.get("device_id") or "")
        if not did:
            continue
        foot = float(row.get("person_count") or 0)
        hist = water_histories.get(did, [])
        wa = water_drop_analysis(hist, rapid_drop_threshold=rapid_drop_threshold)
        if wa.get("rapid_drop") and foot >= high_footfall:
            notes.append(
                f"{did}: high footfall ({foot:.0f}) with rapid water drop - refill/inspect soon."
            )
    return notes
