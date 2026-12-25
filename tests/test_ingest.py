from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from carhelper.config import Settings
from carhelper.db import connect
from carhelper.ingest import (
    MILJOPARKERING,
    DatasetSpec,
    DatasetSummary,
    IngestError,
    IngestReport,
    ParsedDataset,
    ingest,
    parse_document,
    replace_geodata,
    resolve_source,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
MINI_MILJO = FIXTURE_DIR / "mini_miljo.geojson"
MINI_PARKAVG = FIXTURE_DIR / "mini_parkavg.geojson"

PLAYGROUND = DatasetSpec(
    name="miljoparkering",
    url=MILJOPARKERING.url,
    portal=MILJOPARKERING.portal,
    count_floor=1,
)


def _counts(settings: Settings) -> tuple[int, int]:
    conn = connect(settings)
    try:
        miljo = conn.execute("SELECT COUNT(*) AS n FROM miljo_rules").fetchone()["n"]
        sections = conn.execute("SELECT COUNT(*) AS n FROM park_sections").fetchone()["n"]
        return miljo, sections
    finally:
        conn.close()


def _meta(settings: Settings, dataset: str = "miljoparkering") -> sqlite3.Row:
    conn = connect(settings)
    try:
        row = conn.execute("SELECT * FROM dataset_meta WHERE dataset = ?", (dataset,)).fetchone()
    finally:
        conn.close()
    assert row is not None, f"no dataset_meta row for {dataset}"
    return row


def _mutated_miljo(tmp_path: Path, mutate: Callable[[dict[str, Any]], None]) -> Path:
    document = json.loads(MINI_MILJO.read_text(encoding="utf-8"))
    mutate(document)
    path = tmp_path / "mutated.geojson"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_fixture_ingest_loads_both_datasets(loaded: Settings) -> None:
    assert _counts(loaded) == (51, 58)
    meta = _meta(loaded)
    assert meta["feature_count"] == 51
    assert meta["dataset_timestamp"] == "20261209"
    assert meta["load_version"] == 1
    assert len(meta["sha256"]) == 64
    assert meta["checked_at"] >= meta["fetched_at"]


def test_rtree_has_one_row_per_feature(loaded: Settings) -> None:
    conn = connect(loaded)
    try:
        for table in ("miljo_rules", "park_sections"):
            rows = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            rtree_rows = conn.execute(f"SELECT COUNT(*) AS n FROM {table}_rtree").fetchone()["n"]
            assert rows == rtree_rows, table
    finally:
        conn.close()


def test_second_ingest_is_a_no_op(loaded: Settings, mini_sources: dict[str, str]) -> None:
    before = _meta(loaded)
    report = ingest(loaded, sources=mini_sources, enforce_floor=False)
    after = _meta(loaded)

    assert report.unchanged is True
    assert report.by_name("miljoparkering").loaded is False
    assert after["load_version"] == before["load_version"]
    assert after["fetched_at"] == before["fetched_at"]
    assert report.ok_line().endswith("dataset 20261209")


def test_unchanged_ingest_advances_checked_at_only(
    loaded: Settings, mini_sources: dict[str, str]
) -> None:
    """The poll clock must move even when the content is identical (else the worker loops)."""
    from carhelper import ingest as ingest_module

    stale = "2026-01-01T00:00:00+00:00"
    conn = connect(loaded)
    try:
        before = _meta(loaded)
        conn.execute("UPDATE dataset_meta SET fetched_at = ?, checked_at = ?", (stale, stale))
        conn.commit()
        ingest_module.ingest(loaded, sources=mini_sources, enforce_floor=False)
        after = _meta(loaded)
    finally:
        conn.close()
    assert after["fetched_at"] == stale
    assert after["checked_at"] != stale
    assert after["load_version"] == before["load_version"]


def test_force_reloads_and_bumps_the_version(
    loaded: Settings, mini_sources: dict[str, str]
) -> None:
    report = ingest(loaded, sources=mini_sources, force=True, enforce_floor=False)

    assert report.unchanged is False
    assert _meta(loaded)["load_version"] == 2
    assert _counts(loaded) == (51, 58)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda doc: doc["features"][0]["geometry"].update(
                {"type": "Polygon", "coordinates": [[[12.97, 55.60], [12.98, 55.60]]]}
            ),
            "unsupported geometry type",
        ),
        (lambda doc: doc["features"][0]["properties"].update({"day": "0"}), "outside 1–30"),
        (
            lambda doc: doc["features"][0]["properties"].update({"tid": "0800 till 1200"}),
            "time window",
        ),
        (lambda doc: doc["features"][0]["properties"].update({"day": "31"}), "outside 1–30"),
    ],
)
def test_bad_features_are_rejected(
    settings: Settings, tmp_path: Path, mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    path = _mutated_miljo(tmp_path, mutate)
    with pytest.raises(IngestError, match=message):
        parse_document(PLAYGROUND, path.read_bytes(), str(path), enforce_floor=False)


def test_feature_count_floor_is_enforced_by_default(settings: Settings) -> None:
    with pytest.raises(IngestError, match="expected at least 1500"):
        parse_document(MILJOPARKERING, MINI_MILJO.read_bytes(), str(MINI_MILJO))


def test_a_dataset_from_another_city_is_rejected(settings: Settings, tmp_path: Path) -> None:
    def shift(document: dict[str, Any]) -> None:
        for feature in document["features"]:
            for point in feature["geometry"]["coordinates"]:
                point[0] += 1.0  # ~65 km east: outside MALMO_BOX
                point[1] += 0.5

    path = _mutated_miljo(tmp_path, shift)
    with pytest.raises(IngestError, match="does not intersect Malmö"):
        parse_document(PLAYGROUND, path.read_bytes(), str(path), enforce_floor=False)


def test_a_failed_load_keeps_the_previous_data(loaded: Settings) -> None:
    """Invariant 7: the transaction rolls back; counts and meta stay as they were."""
    before_counts = _counts(loaded)
    before_meta = _meta(loaded)
    bad = ParsedDataset(
        spec=MILJOPARKERING,
        sha256="deadbeef",
        dataset_timestamp="20270101",
        rows=[
            (
                1,
                1,
                0,
                8,
                12,
                "0800 - 1200",
                "trasig dag",
                "monthly",
                "[]",
                "[[[12.97,55.60]]]",
                12.97,
                55.60,
                12.97,
                55.60,
            )
        ],
        rtree_rows=[(1, 12.97, 12.97, 55.60, 55.60)],
        warnings=[],
    )
    conn = connect(loaded)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            replace_geodata(conn, [bad], checked_at="2026-12-12T00:00:00+00:00")
        remaining = conn.execute("SELECT COUNT(*) AS n FROM miljo_rules").fetchone()["n"]
    finally:
        conn.close()

    assert remaining == before_counts[0]
    after_meta = _meta(loaded)
    assert after_meta["sha256"] == before_meta["sha256"]
    assert after_meta["load_version"] == before_meta["load_version"]


def test_cached_copy_is_used_when_the_download_fails(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = settings.data_dir / "cache" / "miljoparkering.geojson"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(MINI_MILJO.read_bytes())

    def boom(spec: DatasetSpec, cache_path: Path) -> bytes:
        raise IngestError(f"{spec.name}: download failed: no route to host")

    monkeypatch.setattr("carhelper.ingest.download", boom)
    payload, origin = resolve_source(MILJOPARKERING, settings, None)

    assert payload == MINI_MILJO.read_bytes()
    assert "cached" in origin


def test_no_cache_and_no_network_is_an_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(spec: DatasetSpec, cache_path: Path) -> bytes:
        raise IngestError(f"{spec.name}: download failed")

    monkeypatch.setattr("carhelper.ingest.download", boom)
    with pytest.raises(IngestError, match="download failed"):
        resolve_source(MILJOPARKERING, settings, None)


def test_area_codes_are_stored_canonically(loaded: Settings) -> None:
    conn = connect(loaded)
    try:
        rows = conn.execute("SELECT area_codes, area_raw FROM park_sections").fetchall()
    finally:
        conn.close()

    assert rows
    for row in rows:
        codes = json.loads(row["area_codes"])
        assert isinstance(codes, list)
        assert all(code.startswith(("GK-", "Boende-")) for code in codes), row["area_raw"]


def test_parking_section_row_ids_are_unique_while_gids_may_repeat(loaded: Settings) -> None:
    conn = connect(loaded)
    try:
        total = conn.execute("SELECT COUNT(*) AS n FROM park_sections").fetchone()["n"]
        distinct_gids = conn.execute(
            "SELECT COUNT(DISTINCT gid) AS n FROM park_sections"
        ).fetchone()["n"]
        distinct_ids = conn.execute("SELECT COUNT(DISTINCT id) AS n FROM park_sections").fetchone()[
            "n"
        ]
    finally:
        conn.close()

    assert distinct_ids == total
    assert distinct_gids <= total


def test_a_weekday_rule_is_stored_but_marked_other(settings: Settings, tmp_path: Path) -> None:
    """A row whose text has no day of the month is stored as 'other' (map text only)."""
    from carhelper.ingest import parse_miljoparkering

    def mutate(document: dict[str, Any]) -> None:
        document["features"][0]["properties"]["copy_value"] = (
            "Parkering  förbjuden  vardag före sön-  helgdag klockan 08.00 - 15.00"
        )

    path = _mutated_miljo(tmp_path, mutate)
    parsed = parse_miljoparkering(
        json.loads(path.read_text(encoding="utf-8")), "x" * 64, enforce_floor=False
    )

    assert parsed.rows[0][7] == "other"  # kind
    assert parsed.other_rules == 1
    assert any("no day of the month" in warning for warning in parsed.warnings)


def test_a_two_ban_sentence_keeps_both_bans(settings: Settings, tmp_path: Path) -> None:
    from carhelper.ingest import parse_miljoparkering

    def mutate(document: dict[str, Any]) -> None:
        document["features"][0]["properties"]["copy_value"] = (
            "Parkering förbjuden klockan 12.00 - 16.00 den 11:e i månaden på den södra "
            "sidan markerade sträckan klockan 12.00 - 16.00 den 12:e i månaden på den "
            "norra sidan."
        )

    path = _mutated_miljo(tmp_path, mutate)
    parsed = parse_miljoparkering(
        json.loads(path.read_text(encoding="utf-8")), "x" * 64, enforce_floor=False
    )

    assert parsed.rows[0][7] == "monthly"
    assert json.loads(parsed.rows[0][8]) == [[12, 12, 16]]
    assert parsed.rows[0][2] == 11  # primary ban is the earliest


def test_ok_line_is_the_line_the_acceptance_run_prints() -> None:
    report = IngestReport(
        datasets=[
            DatasetSummary("miljoparkering", 2279, "a" * 64, "20261209", True, "x"),
            DatasetSummary("parkeringsavgifter", 3403, "b" * 64, "20261209", True, "y"),
        ],
        duration_ms=1,
    )
    assert report.ok_line() == ("ok: 2279 miljöregler, 3403 parkeringssträckor, dataset 20261209")
