"""Geodata pipeline: download Malmö's parking datasets, validate, load atomically.

The pipeline is deliberately strict about *shape* and forgiving about *semantics*:

* a document that does not look like the dataset (too few features, a polygon where a
  line belongs, a day of month outside 1-30, a malformed time window) is rejected
  without touching the current tables (invariant 7);
* values we merely dislike — an unparsable permit code, a rule sentence claiming two
  bans — are recorded as warnings and still loaded, because losing the deadline engine
  is worse than carrying three odd rows.

Downloads use the standard library (``urllib``) on purpose: one GET with a user agent
does not justify an HTTP dependency in the production image. The last successful
download is kept in ``data/cache/`` and used when Malmö's server is unreachable.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from . import __version__
from .config import Settings
from .db import connect, init_db
from .geo import bbox_of
from .rules import (
    Ban,
    RuleError,
    is_unparsed_area_code,
    normalize_area_codes,
    parse_bans_from_text,
    parse_tid,
    tid_label_for,
)

USER_AGENT = (
    f"carhelper/{__version__} (private parking helper for two people; "
    "contact via the Malmö open-data portal)"
)
TIMEOUT_SECONDS = 60.0
# Sanity window for "this file is Malmö": any dataset whose bbox misses this is the
# wrong file, and a lat/lon swap shows up here rather than as rules 1 000 km away.
MALMO_BOX = (12.5, 55.4, 13.3, 55.8)
COORDINATE_DECIMALS = 7


class IngestError(RuntimeError):
    """The source data cannot be loaded safely; the current tables stay untouched."""


@dataclass(frozen=True)
class DatasetSpec:
    name: str
    url: str
    portal: str
    count_floor: int


MILJOPARKERING = DatasetSpec(
    name="miljoparkering",
    url=(
        "https://opendata-api.malmo.se/dataset/c3f1cdfd-fd67-4b3f-ba96-d97c00339b6a"
        "/resource/73490f00-0d71-4b17-903c-f77ab7664a53/download/miljoparkeringar.geojson"
    ),
    portal="https://opendata.malmo.se/@malmo/miljoparkering",
    count_floor=1500,
)

PARKERINGSAVGIFTER = DatasetSpec(
    name="parkeringsavgifter",
    url=(
        "https://opendata-api.malmo.se/dataset/c06939a6-65b4-4078-9cb5-b49aa48b9140"
        "/resource/1a6bd68b-30ca-40a5-9d62-01e2a566982e/download/parkeringsavgifter.geojson"
    ),
    portal="https://opendata.malmo.se/@malmo/parkeringsavgifter",
    count_floor=2500,
)

SPECS = (MILJOPARKERING, PARKERINGSAVGIFTER)


@dataclass
class DatasetSummary:
    name: str
    features: int
    sha256: str
    dataset_timestamp: str | None
    loaded: bool
    source: str
    warnings: list[str] = field(default_factory=list)
    area_codes: int = 0
    other_rules: int = 0


@dataclass
class IngestReport:
    datasets: list[DatasetSummary]
    duration_ms: int

    @property
    def unchanged(self) -> bool:
        return not any(summary.loaded for summary in self.datasets)

    def by_name(self, name: str) -> DatasetSummary:
        for summary in self.datasets:
            if summary.name == name:
                return summary
        raise KeyError(name)

    def ok_line(self) -> str:
        miljo = self.by_name(MILJOPARKERING.name)
        sections = self.by_name(PARKERINGSAVGIFTER.name)
        stamp = miljo.dataset_timestamp or "okänt"
        return (
            f"ok: {miljo.features} miljöregler, {sections.features} parkeringssträckor, "
            f"dataset {stamp}"
        )


@dataclass(frozen=True)
class ParsedDataset:
    spec: DatasetSpec
    sha256: str
    dataset_timestamp: str | None
    rows: list[tuple]
    rtree_rows: list[tuple]
    warnings: list[str]
    area_codes: int = 0
    other_rules: int = 0


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _parse_geometry(geometry: object, gid: int) -> list[list[list[float]]]:
    if not isinstance(geometry, dict):
        raise IngestError(f"gid {gid}: geometry is not an object")
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if kind == "LineString":
        parts = [coordinates]
    elif kind == "MultiLineString":
        parts = coordinates
    else:
        raise IngestError(f"gid {gid}: unsupported geometry type {kind!r}")
    if not isinstance(parts, list) or not parts:
        raise IngestError(f"gid {gid}: geometry has no coordinates")

    cleaned: list[list[list[float]]] = []
    for part in parts:
        if not isinstance(part, list) or len(part) < 2:
            raise IngestError(f"gid {gid}: a line part needs at least two points")
        cleaned_part: list[list[float]] = []
        for point in part:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                raise IngestError(f"gid {gid}: malformed coordinate {point!r}")
            lon, lat = float(point[0]), float(point[1])
            if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                raise IngestError(f"gid {gid}: coordinate out of range: {point!r}")
            cleaned_part.append([round(lon, COORDINATE_DECIMALS), round(lat, COORDINATE_DECIMALS)])
        cleaned.append(cleaned_part)
    return cleaned


def _features(document: object, spec: DatasetSpec, *, enforce_floor: bool = True) -> list[dict]:
    if not isinstance(document, dict) or document.get("type") != "FeatureCollection":
        raise IngestError(f"{spec.name}: not a GeoJSON FeatureCollection")
    features = document.get("features")
    if not isinstance(features, list):
        raise IngestError(f"{spec.name}: 'features' missing")
    if enforce_floor and len(features) < spec.count_floor:
        raise IngestError(
            f"{spec.name}: only {len(features)} features, expected at least {spec.count_floor} "
            "(a truncated or wrong file must not replace good data)"
        )
    return features


def parse_miljoparkering(
    document: object, sha256: str, *, enforce_floor: bool = True
) -> ParsedDataset:
    features = _features(document, MILJOPARKERING, enforce_floor=enforce_floor)
    rows: list[tuple] = []
    rtree_rows: list[tuple] = []
    warnings: list[str] = []
    seen: set[int] = set()
    timestamps: list[str] = []
    other_rules = 0

    for row_id, feature in enumerate(features, start=1):
        try:
            props = feature["properties"]
            gid = int(props["gid"])
        except (KeyError, TypeError, ValueError) as exc:
            raise IngestError(
                f"miljoparkering: feature without a usable gid: {feature!r:.120}"
            ) from exc
        if gid in seen:
            raise IngestError(f"miljoparkering: duplicate gid {gid}")
        seen.add(gid)

        try:
            day = int(props["day"])
        except (KeyError, TypeError, ValueError) as exc:
            raise IngestError(f"miljoparkering gid {gid}: bad day {props.get('day')!r}") from exc
        if not (1 <= day <= 30):
            raise IngestError(f"miljoparkering gid {gid}: day {day} outside 1–30")
        tid_label = str(props.get("tid") or "")
        try:
            start_hour, end_hour = parse_tid(tid_label)
        except RuleError as exc:
            raise IngestError(f"miljoparkering gid {gid}: {exc}") from exc

        text = str(props.get("copy_value") or "")
        bans, ban_warning = parse_bans_from_text(text, fallback=Ban(day, start_hour, end_hour))
        if ban_warning:
            warnings.append(f"gid {gid}: {ban_warning}")
        if bans:
            primary = bans[0]
            extra_bans = [[ban.day, ban.start_hour, ban.end_hour] for ban in bans[1:]]
            kind = "monthly"
        else:
            primary = Ban(day, start_hour, end_hour)
            extra_bans = []
            kind = "other"
            other_rules += 1
        stamp = str(props.get("timestamp") or "")
        if stamp:
            timestamps.append(stamp)

        parts = _parse_geometry(feature.get("geometry"), gid)
        min_lon, min_lat, max_lon, max_lat = bbox_of(parts)
        rows.append(
            (
                row_id,
                gid,
                primary.day,
                primary.start_hour,
                primary.end_hour,
                tid_label_for(primary.start_hour, primary.end_hour),
                text,
                kind,
                json.dumps(extra_bans, separators=(",", ":")),
                json.dumps(parts, separators=(",", ":")),
                min_lon,
                min_lat,
                max_lon,
                max_lat,
            )
        )
        rtree_rows.append((row_id, min_lon, max_lon, min_lat, max_lat))

    _assert_malmo(rtree_rows, MILJOPARKERING)
    return ParsedDataset(
        spec=MILJOPARKERING,
        sha256=sha256,
        dataset_timestamp=max(timestamps) if timestamps else None,
        rows=rows,
        rtree_rows=rtree_rows,
        warnings=warnings,
        other_rules=other_rules,
    )


def parse_parkeringsavgifter(
    document: object, sha256: str, *, enforce_floor: bool = True
) -> ParsedDataset:
    features = _features(document, PARKERINGSAVGIFTER, enforce_floor=enforce_floor)
    rows: list[tuple] = []
    rtree_rows: list[tuple] = []
    warnings: list[str] = []
    seen: set[int] = set()
    timestamps: list[str] = []
    codes: set[str] = set()

    for row_id, feature in enumerate(features, start=1):
        try:
            props = feature["properties"]
            gid = int(props["gid"])
        except (KeyError, TypeError, ValueError) as exc:
            raise IngestError(
                f"parkeringsavgifter: feature without a usable gid: {feature!r:.120}"
            ) from exc
        # NB: gid is *not* unique here — one parking area arrives as several segments
        # (3 403 rows / 1 679 gids in the 2026-12-09 file). The row id is the key.
        seen.add(gid)

        area_raw = str(props.get("boendeomradekod") or "Ingen")
        area_codes = normalize_area_codes(area_raw)
        if is_unparsed_area_code(area_raw):
            warnings.append(f"gid {gid}: unparsable boendeomradekod {area_raw!r}")
        codes.update(area_codes)

        places = props.get("antal_platser")
        places = int(places) if isinstance(places, (int, float)) else None
        stamp = str(props.get("timestamp") or "")
        if stamp:
            timestamps.append(stamp)

        parts = _parse_geometry(feature.get("geometry"), gid)
        min_lon, min_lat, max_lon, max_lat = bbox_of(parts)
        rows.append(
            (
                row_id,
                gid,
                (str(props.get("taxa") or "") or None),
                json.dumps(list(area_codes), separators=(",", ":")),
                area_raw,
                places,
                (str(props.get("typ_av_parkering") or "") or None),
                json.dumps(parts, separators=(",", ":")),
                min_lon,
                min_lat,
                max_lon,
                max_lat,
            )
        )
        rtree_rows.append((row_id, min_lon, max_lon, min_lat, max_lat))

    _assert_malmo(rtree_rows, PARKERINGSAVGIFTER)
    return ParsedDataset(
        spec=PARKERINGSAVGIFTER,
        sha256=sha256,
        dataset_timestamp=max(timestamps) if timestamps else None,
        rows=rows,
        rtree_rows=rtree_rows,
        warnings=warnings,
        area_codes=len(codes),
    )


def _assert_malmo(rtree_rows: list[tuple], spec: DatasetSpec) -> None:
    if not rtree_rows:
        raise IngestError(f"{spec.name}: no geometries")
    min_lon = min(row[1] for row in rtree_rows)
    min_lat = min(row[3] for row in rtree_rows)
    max_lon = max(row[2] for row in rtree_rows)
    max_lat = max(row[4] for row in rtree_rows)
    box_min_lon, box_min_lat, box_max_lon, box_max_lat = MALMO_BOX
    if (
        max_lon < box_min_lon
        or min_lon > box_max_lon
        or max_lat < box_min_lat
        or min_lat > box_max_lat
    ):
        raise IngestError(
            f"{spec.name}: dataset bbox {min_lon:.3f},{min_lat:.3f}–{max_lon:.3f},{max_lat:.3f} "
            "does not intersect Malmö — wrong file, or lat/lon swapped"
        )


def parse_document(
    spec: DatasetSpec, payload: bytes, source: str, *, enforce_floor: bool = True
) -> ParsedDataset:
    sha256 = hashlib.sha256(payload).hexdigest()
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise IngestError(f"{spec.name}: {source} is not valid JSON: {exc}") from exc
    if spec.name == MILJOPARKERING.name:
        return parse_miljoparkering(document, sha256, enforce_floor=enforce_floor)
    return parse_parkeringsavgifter(document, sha256, enforce_floor=enforce_floor)


def download(spec: DatasetSpec, cache_path: Path) -> bytes:
    """GET the dataset with our user agent; keep the bytes as the offline fallback."""
    request = Request(spec.url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # https URL from DatasetSpec
            payload = response.read()
    except (URLError, OSError) as exc:
        raise IngestError(f"{spec.name}: download failed: {exc}") from exc
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(cache_path.suffix + ".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, cache_path)
    return payload


def resolve_source(spec: DatasetSpec, settings: Settings, source: str | None) -> tuple[bytes, str]:
    """Bytes plus a human-readable origin, with the cached copy as the last resort."""
    cache_path = settings.data_dir / "cache" / f"{spec.name}.geojson"
    if source:
        if source.startswith("file:"):
            path = Path(source[len("file:") :]).expanduser()
            if not path.is_file():
                raise IngestError(f"{spec.name}: no such file {path}")
            return path.read_bytes(), str(path)
        return download(spec, cache_path), spec.url
    try:
        return download(spec, cache_path), spec.url
    except IngestError as exc:
        if cache_path.is_file():
            return cache_path.read_bytes(), f"{cache_path} (cached: {exc})"
        raise


def _meta_sha(conn: sqlite3.Connection, dataset: str) -> str | None:
    row = conn.execute("SELECT sha256 FROM dataset_meta WHERE dataset = ?", (dataset,)).fetchone()
    return row["sha256"] if row else None


def record_check(conn: sqlite3.Connection, datasets: list[str], *, checked_at: str) -> None:
    """An unchanged poll still moves ``checked_at`` — it is the "source was last polled" clock.

    ``fetched_at`` deliberately stays put: it means "this content was loaded into the tables",
    which is what the card's data-age line reports.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "UPDATE dataset_meta SET checked_at = ? WHERE dataset = ?",
            [(checked_at, name) for name in datasets],
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def replace_geodata(conn: sqlite3.Connection, parsed: list[ParsedDataset], checked_at: str) -> None:
    """Replace both datasets in one transaction (invariant 7)."""
    fetched_at = _now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for dataset in parsed:
            if dataset.spec.name == MILJOPARKERING.name:
                conn.execute("DELETE FROM miljo_rules")
                conn.execute("DELETE FROM miljo_rules_rtree")
                conn.executemany(
                    "INSERT INTO miljo_rules (id, gid, day, start_hour, end_hour, tid_label, "
                    "rule_text, kind, extra_bans, geom, min_lon, min_lat, max_lon, max_lat) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    dataset.rows,
                )
                conn.executemany(
                    "INSERT INTO miljo_rules_rtree (id, min_lon, max_lon, min_lat, max_lat) "
                    "VALUES (?, ?, ?, ?, ?)",
                    dataset.rtree_rows,
                )
            else:
                conn.execute("DELETE FROM park_sections")
                conn.execute("DELETE FROM park_sections_rtree")
                conn.executemany(
                    "INSERT INTO park_sections (id, gid, taxa, area_codes, area_raw, "
                    "antal_platser, typ, geom, min_lon, min_lat, max_lon, max_lat) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    dataset.rows,
                )
                conn.executemany(
                    "INSERT INTO park_sections_rtree (id, min_lon, max_lon, min_lat, max_lat) "
                    "VALUES (?, ?, ?, ?, ?)",
                    dataset.rtree_rows,
                )
            conn.execute(
                "INSERT INTO dataset_meta (dataset, source_url, sha256, dataset_timestamp, "
                "fetched_at, checked_at, feature_count, load_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(dataset) DO UPDATE SET "
                "  source_url = excluded.source_url, sha256 = excluded.sha256, "
                "  dataset_timestamp = excluded.dataset_timestamp, "
                "  fetched_at = excluded.fetched_at, "
                "  checked_at = excluded.checked_at, "
                "  feature_count = excluded.feature_count, "
                "  load_version = dataset_meta.load_version + 1",
                (
                    dataset.spec.name,
                    dataset.spec.url,
                    dataset.sha256,
                    dataset.dataset_timestamp,
                    fetched_at,
                    checked_at,
                    len(dataset.rows),
                ),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def ingest(
    settings: Settings,
    *,
    sources: dict[str, str] | None = None,
    force: bool = False,
    enforce_floor: bool = True,
) -> IngestReport:
    """Fetch, validate and load both datasets. Raises IngestError on bad input.

    ``enforce_floor=False`` exists only for tests that load the committed mini
    fixtures; the production path always enforces the feature-count floor.
    """
    started = time.perf_counter()
    init_db(settings)
    sources = sources or {}
    parsed: list[ParsedDataset] = []
    origins: dict[str, str] = {}
    for spec in SPECS:
        payload, origin = resolve_source(spec, settings, sources.get(spec.name))
        origins[spec.name] = origin
        parsed.append(parse_document(spec, payload, origin, enforce_floor=enforce_floor))

    conn = connect(settings)
    try:
        unchanged = not force and all(
            _meta_sha(conn, dataset.spec.name) == dataset.sha256 for dataset in parsed
        )
        checked_at = _now_iso()
        if not unchanged:
            replace_geodata(conn, parsed, checked_at=checked_at)
        else:
            record_check(conn, [dataset.spec.name for dataset in parsed], checked_at=checked_at)
    finally:
        conn.close()

    summaries = [
        DatasetSummary(
            name=dataset.spec.name,
            features=len(dataset.rows),
            sha256=dataset.sha256,
            dataset_timestamp=dataset.dataset_timestamp,
            loaded=not unchanged,
            source=origins[dataset.spec.name],
            warnings=dataset.warnings,
            area_codes=dataset.area_codes,
            other_rules=dataset.other_rules,
        )
        for dataset in parsed
    ]
    return IngestReport(
        datasets=summaries,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )
