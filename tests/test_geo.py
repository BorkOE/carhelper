from __future__ import annotations

import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from carhelper.config import Settings
from carhelper.db import connect
from carhelper.geo import (
    M_PER_DEG_LAT,
    bbox_of,
    nearby,
    point_segment_distance,
    polyline_distance_m,
    project,
    radius_box,
)

TZ = ZoneInfo("Europe/Stockholm")
NOW = datetime(2026, 12, 12, 16, 30, tzinfo=TZ)

# PLAN.md §9.3 verification points, measured against the full 2026-12-09 dataset.
FIXTURES = [
    (
        55.601067,
        12.971059,
        [(3930992, 0.0, 4, 12, 16), (3931583, 14.6, 3, 12, 16)],
        [(1453, 0.0), (1374, 14.6)],
    ),
    (
        55.598845,
        12.971748,
        [(3929693, 0.0, 18, 8, 12), (3929692, 9.3, 18, 8, 12)],
        [(310, 0.0)],
    ),
    (
        55.602857,
        12.977609,
        [(3930620, 0.0, 6, 12, 16), (3930921, 7.4, 15, 8, 12)],
        [(1060, 0.0), (1401, 7.4)],
    ),
]


def test_point_segment_distance_is_perpendicular_between_the_ends() -> None:
    # 100 m east of a 100 m north-south segment: distance is 100 m.
    assert point_segment_distance(100.0, 50.0, 0.0, 0.0, 0.0, 100.0) == pytest.approx(100.0)
    # Beyond the end of the segment: distance to the endpoint, not to the line's normal.
    assert point_segment_distance(30.0, 130.0, 0.0, 0.0, 0.0, 100.0) == pytest.approx(
        math.hypot(30.0, 30.0)
    )
    # Degenerate segment (a repeated point) is a plain point distance.
    assert point_segment_distance(3.0, 4.0, 0.0, 0.0, 0.0, 0.0) == pytest.approx(5.0)


def test_project_scales_degrees_to_metres() -> None:
    x, y = project(0.0, 0.0)
    assert (x, y) == (0.0, 0.0)
    _, lat_metres = project(0.0, 1.0)
    assert lat_metres == pytest.approx(M_PER_DEG_LAT)


def test_polyline_distance_uses_the_nearest_part() -> None:
    # Two parallel kerbs 9 m apart; a point on the first one is 0 m away.
    parts = [
        [[12.0000, 55.6000], [12.0010, 55.6000]],
        [[12.0000, 55.60008], [12.0010, 55.60008]],
    ]
    assert polyline_distance_m(12.0005, 55.6000, parts) == pytest.approx(0.0, abs=0.2)
    assert polyline_distance_m(12.0005, 55.60004, parts) == pytest.approx(4.4, abs=0.3)


def test_bbox_and_radius_box() -> None:
    parts = [[[12.0, 55.6], [12.1, 55.61]]]
    assert bbox_of(parts) == (12.0, 55.6, 12.1, 55.61)

    min_lon, min_lat, max_lon, max_lat = radius_box(12.0, 55.6, 20.0)
    assert min_lon < 12.0 < max_lon
    assert min_lat < 55.6 < max_lat
    assert (max_lat - min_lat) * M_PER_DEG_LAT == pytest.approx(40.0, rel=1e-6)


def test_bbox_of_rejects_empty_geometry() -> None:
    with pytest.raises(ValueError):
        bbox_of([])


@pytest.mark.parametrize("lat,lon,miljo,sections", FIXTURES)
def test_nearby_matches_the_plan_fixtures(
    loaded: Settings, lat: float, lon: float, miljo: list, sections: list
) -> None:
    conn = connect(loaded)
    try:
        result = nearby(conn, lon, lat, miljo_radius_m=20.0, section_radius_m=15.0, now=NOW)
    finally:
        conn.close()

    assert [(hit.gid, hit.distance_m) for hit in result.miljo] == [
        (gid, distance) for gid, distance, *_ in miljo
    ]
    assert [(hit.gid, hit.distance_m) for hit in result.sections] == sections
    for hit, (_, _, day, start, end) in zip(result.miljo, miljo, strict=True):
        assert (hit.day, hit.start_hour, hit.end_hour) == (day, start, end)
        assert hit.next_ban is not None
        assert hit.next_ban > NOW
        assert hit.next_ban.tzinfo is not None


def test_nearby_ignores_rules_that_are_not_monthly(loaded: Settings) -> None:
    """A stored weekday rule must not appear as a monthly ban."""
    conn = connect(loaded)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO miljo_rules (id, gid, day, start_hour, end_hour, tid_label, rule_text, "
            "kind, extra_bans, geom, min_lon, min_lat, max_lon, max_lat) "
            "VALUES (9001, 9001, 8, 8, 12, '0800 - 1200', 'vardagsregel', 'other', '[]', "
            "?, 12.9717, 55.5988, 12.9718, 55.5989)",
            (json.dumps([[[12.97174, 55.59884], [12.97175, 55.59885]]]),),
        )
        conn.execute(
            "INSERT INTO miljo_rules_rtree (id, min_lon, max_lon, min_lat, max_lat) "
            "VALUES (9001, 12.9717, 12.9718, 55.5988, 55.5989)"
        )
        conn.execute("COMMIT")
        result = nearby(
            conn, 12.971748, 55.598845, miljo_radius_m=20.0, section_radius_m=15.0, now=NOW
        )
    finally:
        conn.close()

    assert 9001 not in [hit.gid for hit in result.miljo]
    assert [hit.gid for hit in result.miljo] == [3929693, 3929692]


def test_nearby_reports_the_other_kerb(loaded: Settings) -> None:
    """The ambiguity that drives D6: 7.4 m away sits a different ban (15th, not the 6th)."""
    conn = connect(loaded)
    try:
        result = nearby(
            conn, 12.977609, 55.602857, miljo_radius_m=20.0, section_radius_m=15.0, now=NOW
        )
    finally:
        conn.close()

    other = next(hit for hit in result.miljo if hit.gid == 3930921)
    assert other.distance_m == pytest.approx(7.4, abs=0.2)
    assert (other.day, other.start_hour) == (15, 8)
    assert other.next_ban == datetime(2026, 12, 15, 8, 0, tzinfo=TZ)


def test_nearby_radius_filters_out_the_far_kerb(loaded: Settings) -> None:
    conn = connect(loaded)
    try:
        result = nearby(
            conn, 12.977609, 55.602857, miljo_radius_m=5.0, section_radius_m=5.0, now=NOW
        )
    finally:
        conn.close()

    assert [hit.gid for hit in result.miljo] == [3930620]
    assert [hit.gid for hit in result.sections] == [1060]


def test_permit_area_detection_uses_the_nearest_section(loaded: Settings) -> None:
    conn = connect(loaded)
    try:
        result = nearby(
            conn, 12.977609, 55.602857, miljo_radius_m=20.0, section_radius_m=15.0, now=NOW
        )
    finally:
        conn.close()

    nearest = result.nearest_section
    assert nearest is not None
    assert "GK-Z" in nearest.area_codes
    assert nearest.taxa is not None


def test_nearby_never_returns_nan_distances(loaded: Settings) -> None:
    conn = connect(loaded)
    try:
        result = nearby(
            conn, 12.977609, 55.602857, miljo_radius_m=50.0, section_radius_m=50.0, now=NOW
        )
    finally:
        conn.close()

    assert all(not math.isnan(hit.distance_m) for hit in result.miljo + result.sections)
    assert result.miljo == tuple(sorted(result.miljo, key=lambda hit: (hit.distance_m, hit.gid)))
