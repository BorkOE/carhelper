"""Build the committed test fixtures from a full Malmö dataset download.

Not part of the test run. Usage:

    uv run python tools/build_fixtures.py \
        --miljo ~/.hermes/cache/scratch/miljoparkeringar.geojson \
        --parkavg ~/.hermes/cache/scratch/parkavg.geojson

Writes ``tests/fixtures/mini_miljo.geojson`` (features within ~90 m of the three
PLAN.md §9.3 verification points), ``tests/fixtures/mini_parkavg.geojson`` (same
windows, so permit-area detection has real neighbours) and
``tests/fixtures/area_codes.json`` (every distinct raw ``boendeomradekod`` string
with the codes the normaliser extracts — a golden file that forces a review when
the normaliser changes).

Both datasets are CC0; the fixtures keep the source and licence in a foreign member.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

# The three points from PLAN.md §9.3, used as the geodata fixtures.
POINTS = [
    (55.601067, 12.971059),
    (55.598845, 12.971748),
    (55.602857, 12.977609),
]
WINDOW_LAT = 0.0012  # ~130 m
WINDOW_LON = 0.0016  # ~100 m

AREA_CODE_PATTERNS = (
    re.compile(r"GK[- ]?\s?([A-ZÅÄÖ])\b", re.IGNORECASE),
    re.compile(r"Boende[- ]?\s?(\d{2})\b", re.IGNORECASE),
)


def normalize_area_codes(raw: str | None) -> list[str]:
    """Reference copy of carhelper.rules.normalize_area_codes (kept independent on purpose)."""
    if not raw:
        return []
    codes: set[str] = set()
    for letter in AREA_CODE_PATTERNS[0].findall(raw):
        codes.add(f"GK-{letter.upper()}")
    for number in AREA_CODE_PATTERNS[1].findall(raw):
        codes.add(f"Boende-{number}")
    return sorted(codes)


def in_window(coords: list[list[float]], lat: float, lon: float) -> bool:
    return any(
        abs(point[0] - lon) <= WINDOW_LON and abs(point[1] - lat) <= WINDOW_LAT for point in coords
    )


def feature_coords(geometry: dict) -> list[list[float]]:
    if geometry["type"] == "LineString":
        return geometry["coordinates"]
    return [point for part in geometry["coordinates"] for point in part]


def subset(path: Path, description: str) -> list[dict]:
    document = json.loads(path.read_text(encoding="utf-8"))
    selected = []
    for feature in document["features"]:
        coords = feature_coords(feature["geometry"])
        if any(in_window(coords, lat, lon) for lat, lon in POINTS):
            selected.append(feature)
    selected.sort(key=lambda f: f["properties"]["gid"])
    print(f"{description}: {len(selected)} of {len(document['features'])} features")
    return selected


def write_fixture(path: Path, features: list[dict], dataset: str, source: str) -> None:
    payload = {
        "type": "FeatureCollection",
        "name": dataset,
        "license": "CC0-1.0",
        "source": source,
        "subset": "features within ~100 m of three points in the GK-Z permit area, Malmö",
        "features": features,
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    print(f"wrote {path} ({path.stat().st_size} bytes)")


def write_area_codes(path: Path, parkavg: Path) -> None:
    document = json.loads(parkavg.read_text(encoding="utf-8"))
    counts: Counter[str] = Counter(
        str(feature["properties"].get("boendeomradekod")) for feature in document["features"]
    )
    variants: list[dict[str, Any]] = []
    for raw, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        variants.append({"raw": raw, "count": count, "codes": normalize_area_codes(raw)})
    unparsed = 0
    for variant in variants:
        if not variant["codes"] and variant["raw"] != "Ingen":
            unparsed += int(variant["count"])
    payload = {
        "note": "golden file: every distinct boendeomradekod in the full dataset (2026-12-12)",
        "variants": variants,
        "unparsed_feature_count": unparsed,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(
        f"wrote {path}: {len(variants)} variants, "
        f"{len({c for v in variants for c in v['codes']})} canonical codes, "
        f"{unparsed} rows with an unparsable code"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--miljo", required=True, type=Path)
    parser.add_argument("--parkavg", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=Path("tests/fixtures"))
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    miljo = subset(args.miljo, "miljöparkering")
    parkavg = subset(args.parkavg, "parkeringsavgifter")
    write_fixture(
        args.out / "mini_miljo.geojson",
        miljo,
        "miljoparkeringar",
        "https://opendata.malmo.se/@malmo/miljoparkering",
    )
    write_fixture(
        args.out / "mini_parkavg.geojson",
        parkavg,
        "parkeringsavgifter",
        "https://opendata.malmo.se/@malmo/parkeringsavgifter",
    )
    write_area_codes(args.out / "area_codes.json", args.parkavg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
