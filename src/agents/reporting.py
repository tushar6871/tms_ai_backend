from __future__ import annotations

from typing import Any, Dict, List

from config import get_settings
from thresholds import effective_gas_max


def single_page_tms_report(latest_status: List[Dict[str, Any]], feedback: List[Dict[str, Any]]) -> Dict[str, Any]:
    s = get_settings()
    total = len(latest_status)
    active_issues = len(feedback)
    low_water = sum(
        1
        for r in latest_status
        if (
            r.get("water_tank_pct") is not None
            and float(r["water_tank_pct"]) < s.tms_water_low
        )
        or (
            r.get("water_tank_pct") is None
            and r.get("water") is not None
            and float(r["water"]) < s.tms_water_low
        )
    )
    high_nh3 = sum(
        1
        for r in latest_status
        if r.get("nh3") is not None
        and float(r["nh3"]) > effective_gas_max(r, "nh3", s)
    )
    per_toilet: List[Dict[str, Any]] = []
    for r in latest_status:
        created_at = r.get("created_at")
        water_pct = r.get("water_tank_pct")
        water_raw = r.get("water")
        connectivity = str(r.get("connectivity_status") or "").lower()
        if connectivity == "online":
            sensor_status = "Online"
        elif connectivity == "offline":
            sensor_status = "Offline"
        else:
            sensor_status = "Live" if created_at is not None else "No live data yet"
        clean_at = r.get("cleaner_last_in_time") or r.get("last_clean_at")
        clean_rfid = r.get("cleaner_rfid") or r.get("last_clean_rfid")
        cleaned = clean_at is not None
        fn = (r.get("cleaner_first_name") or "").strip()
        ln = (r.get("cleaner_last_name") or "").strip()
        cleaner_name = f"{fn} {ln}".strip() or None
        per_toilet.append(
            {
                "toilet_id": r.get("device_id"),
                "sensor_id": r.get("sensor_id"),
                "name": r.get("name"),
                "location": r.get("location"),
                "zone": r.get("zone"),
                "ward": r.get("ward"),
                "last_reading_at": str(created_at or ""),
                "status": sensor_status,
                "clean_status": "Cleaned" if cleaned else "Not cleaned",
                "last_clean_at": str(clean_at or ""),
                "cleaned_by_rfid": clean_rfid if clean_rfid is not None else "N/A",
                "cleaned_by_name": cleaner_name or "Unknown cleaner",
                "cleaner_last_in_time": r.get("cleaner_last_in_time"),
                "cleaner_last_out_time": r.get("cleaner_last_out_time"),
                "cleaner_last_minutes": r.get("cleaner_last_minutes"),
                "water": water_pct if water_pct is not None else "N/A",
                "water_pct": water_pct,
                "water_raw": water_raw if water_raw is not None else "N/A",
                "tank_height_cm": r.get("tank_height_cm"),
                "person_count": r.get("person_count"),
                "nh3": r.get("nh3"),
                "h2s": r.get("h2s"),
                "co2": r.get("co2"),
                "ch4": r.get("ch4"),
            }
        )
    return {
        "kpis": {
            "total_toilets_seen": total,
            "unresolved_feedback": active_issues,
            "low_water_toilets": low_water,
            "high_nh3_toilets": high_nh3,
        },
        "per_sensor_toilet": per_toilet,
        "highlights": [
            "Prioritize low-water and high-NH3 toilets for immediate inspection.",
            "Use unresolved feedback for assignment planning.",
        ],
    }


def whole_tms_summary_markdown(
    latest_status: List[Dict[str, Any]],
    feedback: List[Dict[str, Any]],
    water_chat_lines: List[str],
    gas_chat_lines: List[str],
    crowd_lines: List[str],
    excel_path: str | None,
    footfall_water_stress: List[str] | None = None,
) -> str:
    sp = single_page_tms_report(latest_status, feedback)
    k = sp["kpis"]
    lines = [
        "# TMS - Executive summary",
        "",
        "## KPIs",
        f"- **Toilets monitored:** {k['total_toilets_seen']}",
        f"- **Open feedback tickets:** {k['unresolved_feedback']}",
        f"- **Low water (below threshold):** {k['low_water_toilets']}",
        f"- **High NH3 (above threshold):** {k['high_nh3_toilets']}",
        "",
        "## Per toilet / sensor (latest)",
    ]
    for row in sp.get("per_sensor_toilet", [])[: get_settings().tms_report_max_toilets]:
        reading_at = row.get("last_reading_at") or "null"
        lines.append(
            f"- **{row.get('toilet_id')}** (sensor `{row.get('sensor_id')}`) - "
            f"{row.get('name') or ''} @ {row.get('location') or ''} | "
            f"status {row.get('status')}, timestamp {reading_at}, "
            f"clean_status {row.get('clean_status')}, "
            f"cleaner {row.get('cleaned_by_name')} (RFID {row.get('cleaned_by_rfid')}), "
            f"water {row.get('water')}, raw {row.get('water_raw')}, "
            f"footfall {row.get('person_count')}, NH3 {row.get('nh3')}"
        )
    wl = water_chat_lines if water_chat_lines else ["None"]
    gl = gas_chat_lines if gas_chat_lines else ["None"]
    cl = crowd_lines if crowd_lines else ["No routing data"]
    lines += ["", "## Active alerts - water"] + [f"- {x}" for x in wl]
    lines += ["", "## Active alerts - gases"] + [f"- {x}" for x in gl]
    lines += ["", "## Crowd routing (lowest occupancy first)"] + [f"- {x}" for x in cl]
    if excel_path:
        lines += ["", f"## Export", f"Alert workbook: `{excel_path}`"]
    fw = footfall_water_stress or []
    if fw:
        lines += ["", "## Footfall + water stress (high traffic + rapid drop)"] + [f"- {x}" for x in fw]
    return "\n".join(lines)


def roi_report_markdown(
    kpis: Dict[str, Any] | None,
) -> str:
    """Attractive ROI-style report; uses live KPIs where available."""
    k = kpis or {}
    return "\n".join(
        [
            "# TMS - ROI & value report",
            "",
            "## Snapshot (from live data)",
            f"- Monitored toilets in view: **{k.get('total_toilets_seen', 'N/A')}**",
            f"- Operational issues (feedback): **{k.get('unresolved_feedback', 'N/A')}**",
            f"- Water stress indicators: **{k.get('low_water_toilets', 'N/A')}**",
            f"- Air quality stress (NH3): **{k.get('high_nh3_toilets', 'N/A')}**",
            "",
            "## ROI framework (configure costs in env / finance)",
            "| Input | Purpose |",
            "|--------|---------|",
            "| Cleaning cost / visit | Compare vs reduced repeat visits |",
            "| Downtime / complaint cost | Fewer incidents from early alerts |",
            "| Maintenance avoided | Sensor-driven preventive work |",
            "",
            "## Narrative",
            "Use TMS alerts to **reduce emergency rollouts** and **target cleaning** where footfall and water drop coincide. ",
            "Tie ticket reduction and faster response times to your internal cost tables for a full ROI.",
        ]
    )


def sanitation_worker_daily_markdown(
    report_date: str,
    worker_payload: Dict[str, Any],
) -> str:
    entries = worker_payload.get("entries") or []
    n = int(worker_payload.get("workers_logged") or 0)
    mins = int(worker_payload.get("total_minutes") or 0)
    lines = [
        f"# Sanitation - daily worker report ({report_date})",
        "",
        f"**Visits logged:** {n}  |  **Total minutes:** {mins}",
        "",
        "| Worker | RFID | In | Out | Minutes | Device |",
        "|--------|------|----|----|---------|--------|",
    ]
    for e in entries[:100]:
        fn = (e.get("first_name") or "").strip()
        ln = (e.get("last_name") or "").strip()
        name = f"{fn} {ln}".strip() or "—"
        lines.append(
            f"| {name} | {e.get('rfid') or '—'} | {e.get('in_time')} | {e.get('out_time')} | "
            f"{e.get('total_minutes')} | {e.get('device_id') or '—'} |"
        )
    if not entries:
        lines.append("_No cleaner log rows for this date._")
    return "\n".join(lines)


def roi_report_stub() -> Dict[str, Any]:
    return {
        "note": "ROI narrative uses live KPIs when available; add finance inputs for full ROI.",
        "required_inputs": [
            "cleaning_cost_per_visit",
            "downtime_cost_per_incident",
            "asset_maintenance_cost",
            "baseline_incidents_without_system",
        ],
    }


def worker_daily_report(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    total_minutes = sum(int(e.get("total_minutes") or 0) for e in entries)
    return {
        "workers_logged": len(entries),
        "total_minutes": total_minutes,
        "entries": entries,
    }
