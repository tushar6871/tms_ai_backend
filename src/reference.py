"""Curated reference data for gas exposure standards and health effects.

WHY THIS EXISTS
---------------
Asked to compare readings against WHO standards, the model answered from memory
and stated that WHO's H2S guideline is 0.005 ppm - that figure is WHO's *odour
annoyance* threshold, not a health-based limit (the health guideline is roughly
0.1 ppm as a 24-hour average). It then advised tightening the configured alarm
threshold, which would have raised the alarm rate enormously for no safety gain.

Database answers are grounded by tools; external facts were not grounded by
anything. This module is that grounding: every number the assistant quotes about
a standard comes from here, with the issuing body and averaging time attached,
or it does not get quoted.

MAINTENANCE
-----------
These are orientation values compiled for operator context, NOT a substitute for
the published standard. Each entry carries its source so it can be checked.
Review when the referenced bodies update their guidance.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# Each limit: value, unit, averaging time, issuing body, what kind of limit it is.
# "kind" matters enormously - an odour threshold, an occupational limit and a
# public-health guideline are three different things and must never be conflated.
GASES: Dict[str, Dict[str, Any]] = {
    "nh3": {
        "name": "Ammonia (NH3)",
        "why_present": (
            "Released as urine breaks down. The dominant smell in poorly "
            "ventilated or infrequently cleaned toilets."
        ),
        "typical_indoor": "Below ~1 ppm in a well-ventilated, clean washroom.",
        "limits": [
            {"value": 25, "unit": "ppm", "averaging": "8-hour TWA",
             "body": "ACGIH", "kind": "occupational exposure limit"},
            {"value": 35, "unit": "ppm", "averaging": "15-minute STEL",
             "body": "ACGIH", "kind": "short-term occupational limit"},
            {"value": 50, "unit": "ppm", "averaging": "8-hour TWA",
             "body": "OSHA", "kind": "permissible exposure limit"},
            {"value": 25, "unit": "ppm", "averaging": "8-hour TWA",
             "body": "NIOSH", "kind": "recommended exposure limit"},
        ],
        "who_position": (
            "WHO has no indoor air quality guideline specifically for ammonia; "
            "occupational limits from ACGIH/OSHA/NIOSH are normally used instead."
        ),
        "health_effects": [
            "Around 5-25 ppm: noticeable odour, eye and throat irritation.",
            "Above ~25 ppm sustained: irritation of eyes, nose and throat.",
            "Several hundred ppm: severe irritation; immediately dangerous well below 1000 ppm.",
        ],
        "operational_meaning": (
            "In a washroom, rising NH3 usually means cleaning is overdue or "
            "ventilation has failed, long before it becomes a health hazard."
        ),
    },
    "h2s": {
        "name": "Hydrogen sulfide (H2S)",
        "why_present": (
            "Produced by anaerobic bacteria in traps, drains and septic lines. "
            "The classic rotten-egg smell."
        ),
        "typical_indoor": "Normally far below 0.1 ppm; ambient outdoor air is ~0.0001-0.0002 ppm.",
        "limits": [
            {"value": 0.005, "unit": "ppm", "averaging": "30-minute",
             "body": "WHO", "kind": "ODOUR ANNOYANCE threshold - NOT a health limit"},
            {"value": 0.1, "unit": "ppm", "averaging": "24-hour",
             "body": "WHO", "kind": "health-based air quality guideline (150 ug/m3)"},
            {"value": 1, "unit": "ppm", "averaging": "8-hour TWA",
             "body": "ACGIH", "kind": "occupational exposure limit"},
            {"value": 5, "unit": "ppm", "averaging": "15-minute STEL",
             "body": "ACGIH", "kind": "short-term occupational limit"},
            {"value": 10, "unit": "ppm", "averaging": "ceiling",
             "body": "NIOSH", "kind": "recommended ceiling"},
        ],
        "who_position": (
            "WHO publishes BOTH an odour threshold (~0.005 ppm, 30 min) and a "
            "health-based guideline (~0.1 ppm, 24 h). Comparing sensor readings "
            "against the odour threshold and calling it a health exceedance is a "
            "category error - it is the level at which people can smell it."
        ),
        "health_effects": [
            "~0.005 ppm: detectable smell for most people.",
            "~1-5 ppm: clearly offensive odour; possible nausea or headache with prolonged exposure.",
            "~20 ppm and above: eye irritation, serious health risk.",
            "Above ~100 ppm: olfactory paralysis - the smell disappears while danger rises sharply.",
        ],
        "operational_meaning": (
            "Persistent low-level H2S usually indicates a dry trap, blocked vent "
            "or sewer gas ingress. It is a maintenance signal well before it is a "
            "safety one."
        ),
    },
    "co2": {
        "name": "Carbon dioxide (CO2)",
        "why_present": "Exhaled by occupants. A proxy for how well a space is ventilated.",
        "typical_indoor": "Outdoor air ~420 ppm; well-ventilated indoor spaces 600-800 ppm.",
        "limits": [
            {"value": 1000, "unit": "ppm", "averaging": "steady state",
             "body": "ASHRAE / common practice", "kind": "ventilation adequacy indicator - NOT a health limit"},
            {"value": 5000, "unit": "ppm", "averaging": "8-hour TWA",
             "body": "OSHA / ACGIH", "kind": "occupational exposure limit"},
            {"value": 30000, "unit": "ppm", "averaging": "15-minute STEL",
             "body": "ACGIH", "kind": "short-term occupational limit"},
        ],
        "who_position": (
            "WHO does not set an indoor CO2 health guideline. The widely quoted "
            "1000 ppm figure comes from ventilation guidance (ASHRAE lineage), "
            "where it indicates stuffiness and inadequate air exchange, not toxicity."
        ),
        "health_effects": [
            "1000-2000 ppm: complaints of drowsiness and stuffy air.",
            "2000-5000 ppm: headaches, poor concentration.",
            "Above 40000 ppm: immediately hazardous.",
        ],
        "operational_meaning": (
            "In a washroom, high CO2 means ventilation is not keeping up with "
            "occupancy. Treat it as an airflow problem, not a poisoning risk."
        ),
    },
    "ch4": {
        "name": "Methane (CH4)",
        "why_present": "Anaerobic decomposition in sewage and septic systems.",
        "typical_indoor": "Ambient background ~1.9 ppm.",
        "limits": [
            {"value": 1000, "unit": "ppm", "averaging": "8-hour TWA",
             "body": "ACGIH", "kind": "simple asphyxiant guidance"},
            {"value": 50000, "unit": "ppm (5% v/v)", "averaging": "instantaneous",
             "body": "Lower Explosive Limit", "kind": "FLAMMABILITY limit, not a toxicity limit"},
        ],
        "who_position": "WHO sets no indoor guideline; methane is not toxic at indoor concentrations.",
        "health_effects": [
            "Not toxic at the levels seen indoors.",
            "The hazards are asphyxiation (oxygen displacement) at very high "
            "concentration, and explosion above ~5% by volume.",
        ],
        "operational_meaning": (
            "Any sustained methane reading in a washroom points at sewer gas "
            "ingress and should be investigated as a ventilation/plumbing fault."
        ),
    },
}

ALIASES = {
    "ammonia": "nh3", "nh3": "nh3",
    "hydrogen sulfide": "h2s", "hydrogen sulphide": "h2s", "h2s": "h2s",
    "sulfide": "h2s", "rotten egg": "h2s",
    "carbon dioxide": "co2", "co2": "co2",
    "methane": "ch4", "ch4": "ch4",
}

DISCLAIMER = (
    "Orientation values compiled for operator context, each labelled with its "
    "issuing body and averaging time. They are not a substitute for the current "
    "published standard - verify before changing any alarm threshold."
)


def lookup(term: str = "") -> Dict[str, Any]:
    """Reference entry for one gas, or all of them when term is blank."""
    key = ALIASES.get((term or "").strip().lower())
    if key:
        return {"gas": key, "reference": GASES[key], "disclaimer": DISCLAIMER}
    if not (term or "").strip():
        return {"gases": GASES, "disclaimer": DISCLAIMER}
    return {
        "error": f"No reference entry for {term!r}.",
        "available": sorted(GASES),
        "note": (
            "Only these gases have curated reference data. Do not quote standards "
            "for anything else from memory - say the reference is not available."
        ),
    }


def compare(gas: str, reading_ppm: float) -> Dict[str, Any]:
    """Place a reading against each published limit, kind by kind."""
    key = ALIASES.get((gas or "").strip().lower())
    if not key:
        return lookup(gas)
    entry = GASES[key]
    rows: List[Dict[str, Any]] = []
    for lim in entry["limits"]:
        try:
            over = float(reading_ppm) > float(lim["value"])
        except (TypeError, ValueError):
            continue
        rows.append({
            "body": lim["body"],
            "kind": lim["kind"],
            "limit": f"{lim['value']} {lim['unit']} ({lim['averaging']})",
            "reading_exceeds": over,
        })
    return {
        "gas": entry["name"],
        "reading_ppm": reading_ppm,
        "comparisons": rows,
        "who_position": entry["who_position"],
        "caution": (
            "State WHICH limit is exceeded and what kind it is. An odour threshold "
            "is not a health limit and an occupational limit assumes an 8-hour "
            "working exposure, not a brief washroom visit."
        ),
        "disclaimer": DISCLAIMER,
    }
