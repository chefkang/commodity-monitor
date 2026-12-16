"""Reject a public release that rolls verified market dates backwards."""
from __future__ import annotations

import argparse
import json
import math
import re
import time
from datetime import date
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DATA_URL = "https://chefkang.github.io/commodity-monitor/data.js"


def price_rows(payload: dict) -> dict:
    result = {}
    for row in payload.get("latest", []):
        material_id = row.get("material_id")
        if not material_id:
            continue
        if row.get("provider") == "manual":
            raise ValueError("Supplier quotes are not permitted in public market data")
        try:
            day = date.fromisoformat(row["date"])
            price = float(row["price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid market record: {material_id}") from exc
        if not math.isfinite(price) or price <= 0:
            raise ValueError(f"Invalid market price: {material_id}")
        if material_id in result:
            raise ValueError(f"Duplicate latest material: {material_id}")
        result[material_id] = (day, row.get("unit", ""))
    return result


def verify_payload(
    candidate: dict,
    previous: dict,
    expected_ids: set[str],
    *,
    optional_ids: set[str] | None = None,
) -> dict:
    from market_quality import assert_public_payload, lost_history
    assert_public_payload(candidate)
    issues = lost_history(previous, candidate)
    if issues:
        raise ValueError(f"Market history regression: {issues}")
    current = price_rows(candidate)
    baseline = price_rows(previous)
    # An optional benchmark may await its first verified observation. Once it
    # has been published, neither removing its config nor marking it optional
    # may bypass the existing missing/date/unit regression protections.
    required_ids = set(expected_ids) | baseline.keys()
    missing = sorted(required_ids - current.keys())
    regressed = []
    advanced = []
    for material_id in sorted(baseline.keys() & current.keys()):
        current_day, current_unit = current[material_id]
        previous_day, previous_unit = baseline[material_id]
        if current_day < previous_day:
            regressed.append(f"{material_id}: {previous_day} -> {current_day}")
        if current_unit != previous_unit:
            raise ValueError(f"Unverified unit change: {material_id}")
        if current_day > previous_day:
            advanced.append(material_id)
    if missing or regressed:
        raise ValueError(f"Public market regression; missing={missing}; older={regressed}")
    optional_missing = sorted(set(optional_ids or ()) - required_ids - current.keys())
    return {
        "materials": len(current),
        "advanced": advanced,
        "regressed": 0,
        "optional_missing": optional_missing,
        "warnings": [
            f"Optional market reference has no verified quote yet: {material_id}"
            for material_id in optional_missing
        ],
    }


def parse_public_payload(text: str) -> dict:
    match = re.fullmatch(r"\s*window\.COMMODITY_MONITOR_DATA\s*=\s*(\{.*\})\s*;\s*", text, re.S)
    if not match:
        raise ValueError("Published data is not a JSON market payload")
    return json.loads(match.group(1))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-url", default=PUBLIC_DATA_URL)
    args = parser.parse_args()
    candidate = json.loads((ROOT / "data/latest.json").read_text(encoding="utf-8"))
    config = json.loads((ROOT / "config/materials.json").read_text(encoding="utf-8"))
    if candidate.get("quality_version") != 2:
        raise ValueError("Unverified market calculation version")
    public_materials = [item for item in config["materials"] if item.get("provider") != "manual"]
    expected = {
        item["id"] for item in public_materials
        if item.get("required_for_publication", True) is not False
    }
    optional = {
        item["id"] for item in public_materials
        if item.get("required_for_publication", True) is False
    }
    response = requests.get(args.previous_url, params={"verify": str(time.time_ns())}, timeout=30)
    response.raise_for_status()
    result = verify_payload(candidate, parse_public_payload(response.text), expected, optional_ids=optional)
    for warning in result["warnings"]:
        print("Public market validation WARNING: " + warning)
    print("Public market validation OK: " + json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
