"""Spatial queries: which rules are near a point?

Hand-rolled on purpose (PLAN.md D2): an equirectangular projection at Malmö's
latitude is accurate to ~0.1 % over the few hundred metres that matter here, and it
keeps GDAL/Shapely out of a 25-container Raspberry Pi.

The prefilter is the SQLite R*Tree (built by ingest); when a database was created
without one the same query falls back to the bbox columns, which is fine at 6 000
rows but must not crash.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .rules import next_ban_start, tid_label_for

# One local plane for the whole city; metres per degree at 55.60 N.
LAT0 = 55.60
M_PER_DEG_LAT = 110_540.0
M_PER_DEG_LON = 111_320.0 * math.cos(math.radians(LAT0))


@dataclass(frozen=True)
class MiljoHit:
    gid: int
    distance_m: float
    day: int
    start_hour: int
    end_hour: int
    tid_label: str
    text: str
    next_ban: datetime | None


@dataclass(frozen=True)
class SectionHit:
    gid: int
    distance_m: float
    area_codes: tuple[str, ...]
    area_raw: str
    taxa: str | None
    places: int | None


@dataclass(frozen=True)
class Nearby:
    miljo: tuple[MiljoHit, ...]
    sections: tuple[SectionHit, ...]

    @property
    def nearest_section(self) -> SectionHit | None:
        return self.sections[0] if self.sections else None


def project(lon: float, lat: float) -> tuple[float, float]:
    """lon/lat to local metres around ``LAT0``."""
    return lon * M_PER_DEG_LON, lat * M_PER_DEG_LAT


def point_segment_distance(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx, dy = bx - ax, by - ay
    if dx == 0.0 and dy == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def polyline_distance_m(lon: float, lat: float, parts: list[list[list[float]]]) -> float:
    """Shortest distance from a point to a set of polyline parts, in metres."""
    px, py = project(lon, lat)
    best = math.inf
    for part in parts:
        if not part:
            continue
        projected = [project(point[0], point[1]) for point in part]
        if len(projected) == 1:
            best = min(best, math.hypot(px - projected[0][0], py - projected[0][1]))
            continue
        for i in range(len(projected) - 1):
            ax, ay = projected[i]
            bx, by = projected[i + 1]
            best = min(best, point_segment_distance(px, py, ax, ay, bx, by))
    return best


def bbox_of(parts: list[list[list[float]]]) -> tuple[float, float, float, float]:
    """(min_lon, min_lat, max_lon, max_lat) over all points."""
    lons = [point[0] for part in parts for point in part]
    lats = [point[1] for part in parts for point in part]
    if not lons or not lats:
        raise ValueError("geometry has no points")
    return min(lons), min(lats), max(lons), max(lats)


def radius_box(lon: float, lat: float, radius_m: float) -> tuple[float, float, float, float]:
    """Bounding box that certainly contains every point within ``radius_m``."""
    d_lat = radius_m / M_PER_DEG_LAT
    d_lon = radius_m / M_PER_DEG_LON
    return lon - d_lon, lat - d_lat, lon + d_lon, lat + d_lat


def _has_rtree(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (f"{table}_rtree",)
    ).fetchone()
    return row is not None


def _candidate_rows(
    conn: sqlite3.Connection, table: str, lon: float, lat: float, radius_m: float
) -> list[sqlite3.Row]:
    min_lon, min_lat, max_lon, max_lat = radius_box(lon, lat, radius_m)
    if _has_rtree(conn, table):
        sql = (
            f"SELECT r.* FROM {table}_rtree t JOIN {table} r ON r.id = t.id "
            "WHERE t.min_lon <= ? AND t.max_lon >= ? AND t.min_lat <= ? AND t.max_lat >= ?"
        )
    else:  # pragma: no cover - every database carhelper creates has the rtree
        sql = (
            f"SELECT r.* FROM {table} r "
            "WHERE r.min_lon <= ? AND r.max_lon >= ? AND r.min_lat <= ? AND r.max_lat >= ?"
        )
    if table == "miljo_rules":
        # Weekday rules ("vardag före sön- och helgdag") are stored for the map text but
        # must never drive a monthly deadline (PLAN.md §4 non-goals).
        sql += " AND r.kind = 'monthly'"
    return conn.execute(sql, (max_lon, min_lon, max_lat, min_lat)).fetchall()


def miljo_candidates(
    conn: sqlite3.Connection, lon: float, lat: float, radius_m: float, now: datetime
) -> tuple[MiljoHit, ...]:
    hits = []
    for row in _candidate_rows(conn, "miljo_rules", lon, lat, radius_m):
        parts = json.loads(row["geom"])
        distance = polyline_distance_m(lon, lat, parts)
        if distance > radius_m:
            continue
        distance = round(distance, 1)
        bans = [(row["day"], row["start_hour"], row["end_hour"])]
        bans.extend(tuple(ban) for ban in json.loads(row["extra_bans"] or "[]"))
        seen: set[tuple[int, int, int]] = set()
        for day, start_hour, end_hour in bans:
            if (day, start_hour, end_hour) in seen:
                continue
            seen.add((day, start_hour, end_hour))
            hits.append(
                MiljoHit(
                    gid=row["gid"],
                    distance_m=distance,
                    day=day,
                    start_hour=start_hour,
                    end_hour=end_hour,
                    tid_label=tid_label_for(start_hour, end_hour),
                    text=row["rule_text"],
                    next_ban=next_ban_start(day, start_hour, now),
                )
            )
    hits.sort(key=lambda hit: (hit.distance_m, hit.gid, hit.day, hit.start_hour))
    return tuple(hits)


def section_candidates(
    conn: sqlite3.Connection, lon: float, lat: float, radius_m: float
) -> tuple[SectionHit, ...]:
    hits = []
    for row in _candidate_rows(conn, "park_sections", lon, lat, radius_m):
        parts = json.loads(row["geom"])
        distance = polyline_distance_m(lon, lat, parts)
        if distance > radius_m:
            continue
        hits.append(
            SectionHit(
                gid=row["gid"],
                distance_m=round(distance, 1),
                area_codes=tuple(json.loads(row["area_codes"])),
                area_raw=row["area_raw"],
                taxa=row["taxa"],
                places=row["antal_platser"],
            )
        )
    hits.sort(key=lambda hit: (hit.distance_m, hit.gid))
    return tuple(hits)


def sections_in_bbox(
    conn: sqlite3.Connection,
    *,
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    area_code: str | None = None,
    limit: int = 600,
) -> list[sqlite3.Row]:
    """Parkeringsavgifter sections inside a viewport, optionally only one permit area.

    ``area_code`` filters on the canonical code list (``["GK-Z"]``), which is what lets the
    map draw "here your boendeparkering is valid" as a band instead of a guess. The rtree
    bounds the work; the code filter is a LIKE on a short JSON array, cheap at this size.
    """
    if _has_rtree(conn, "park_sections"):
        sql = (
            "SELECT r.* FROM park_sections_rtree t JOIN park_sections r ON r.id = t.id"
            " WHERE t.min_lon <= ? AND t.max_lon >= ? AND t.min_lat <= ? AND t.max_lat >= ?"
        )
    else:  # pragma: no cover - every database carhelper creates has the rtree
        sql = (
            "SELECT r.* FROM park_sections r"
            " WHERE r.min_lon <= ? AND r.max_lon >= ? AND r.min_lat <= ? AND r.max_lat >= ?"
        )
    params: list[object] = [max_lon, min_lon, max_lat, min_lat]
    if area_code:
        sql += " AND r.area_codes LIKE ?"
        params.append(f'%"{area_code}"%')
    sql += " ORDER BY r.id LIMIT ?"
    params.append(limit)
    return list(conn.execute(sql, params).fetchall())


def miljo_in_bbox(
    conn: sqlite3.Connection,
    *,
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    limit: int = 600,
) -> list[sqlite3.Row]:
    """The miljöparkering rows that intersect a viewport, for the map layer (§7.3).

    The rtree does the heavy lifting, so a phone asking for one city block never downloads
    the 2 279 lines. ``limit`` is a guard, not a pagination: it keeps a zoomed-out request
    from shipping the whole dataset to a device on 3G.
    """
    if _has_rtree(conn, "miljo_rules"):
        rows = conn.execute(
            "SELECT r.* FROM miljo_rules_rtree t JOIN miljo_rules r ON r.id = t.id"
            " WHERE t.min_lon <= ? AND t.max_lon >= ? AND t.min_lat <= ? AND t.max_lat >= ?"
            " ORDER BY r.id LIMIT ?",
            (max_lon, min_lon, max_lat, min_lat, limit),
        ).fetchall()
        return list(rows)
    return list(  # pragma: no cover - every database carhelper creates has the rtree
        conn.execute(
            "SELECT r.* FROM miljo_rules r"
            " WHERE r.min_lon <= ? AND r.max_lon >= ? AND r.min_lat <= ? AND r.max_lat >= ?"
            " ORDER BY r.id LIMIT ?",
            (max_lon, min_lon, max_lat, min_lat, limit),
        ).fetchall()
    )


def nearby(
    conn: sqlite3.Connection,
    lon: float,
    lat: float,
    *,
    miljo_radius_m: float,
    section_radius_m: float,
    now: datetime,
) -> Nearby:
    """Everything the logging sheet (PLAN.md §7.4) needs for one position."""
    return Nearby(
        miljo=miljo_candidates(conn, lon, lat, miljo_radius_m, now),
        sections=section_candidates(conn, lon, lat, section_radius_m),
    )
