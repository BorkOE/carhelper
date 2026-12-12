# Geodata: what we load, what is odd about it, how to refresh

All measurements below were taken on **2026-12-12** against the live portal. Re-run
`uv run python -m carhelper.cli ingest --report` before trusting a number after a long gap.

## Sources

| Dataset | Portal | Resource (what we download) | Features | Licence |
|---|---|---|---|---|
| Miljöparkering | <https://opendata.malmo.se/@malmo/miljoparkering> | `https://opendata-api.malmo.se/dataset/c3f1cdfd-fd67-4b3f-ba96-d97c00339b6a/resource/73490f00-0d71-4b17-903c-f77ab7664a53/download/miljoparkeringar.geojson` | 2 279 | CC0 |
| Parkeringsavgifter | <https://opendata.malmo.se/@malmo/parkeringsavgifter> | `https://opendata-api.malmo.se/dataset/c06939a6-65b4-4078-9cb5-b49aa48b9140/resource/1a6bd68b-30ca-40a5-9d62-01e2a566982e/download/parkeringsavgifter.geojson` | 3 403 | CC0 |

Publisher: Fastighets- och gatukontoret, Malmö stad (`gis.fgk@malmo.se`). Both datasets carry a
`timestamp` property (`20261209` in the files of 2026-12-12) that we store as
`dataset_meta.dataset_timestamp`; the files are regenerated continuously from the local
traffic regulations.

Why these two:

- **Miljöparkering** is the monthly street-cleaning ban — the rule that produces fines and the
  reason this app exists. Each feature is one street *side* segment with `day` (1–30) and
  `tid` (`0800 - 1200`, `1200 - 1600`, `1800 - 2200`).
- **Parkeringsavgifter** carries `boendeomradekod` (the permit area, e.g. `Boende GK-Z`), so the
  app can tell whether a parking spot is inside the car's permit area without any zone polygons
  (none are published).

## Quirks that are handled

| Quirk | Measured | Handling |
|---|---|---|
| `boendeomradekod` is free text | 58 distinct spellings for 40 real codes; 3 feature rows unparsable (`Boende GK-` ×2, `Boende GK-02`) | `rules.normalize_area_codes` (case-insensitive, handles `Boende GK- Z`, `taxa E Boende GK-Å`, `GK-Z & Boende-03`); unparsable rows are warnings, never fatal |
| `gid` is **not unique** in parkeringsavgifter | 3 403 rows, 1 679 distinct gids — one parking area arrives as 2–3 street segments | both geodata tables key on a surrogate row `id`; `gid` is the dataset's id and is only unique for miljöparkering (2 279/2 279) |
| Two rows encode **two bans** in one sentence | `gid` 3929400/3929401: "… den 11:e … södra sidan … den 12:e … norra sidan", columns carry only the 11th | `rules.parse_bans_from_text` reads both from the prose; the second is stored in `miljo_rules.extra_bans`; deadlines use the earliest |
| Four rows are **weekday rules**, not monthly bans | `gid` 3931231, 3931609–3931611: "Parkering förbjuden vardag före sön- helgdag klockan …" | stored with `kind='other'` (map text only) and excluded from matching — the general weekday rules are a documented non-goal |
| Day of month never exceeds 30 | days 1–30; 29 → 13 rows, 30 → 85 rows | a rule on the 30th simply has no February occurrence; `next_ban_start` skips it |
| No even/odd "datumparkering" | zero occurrences of `jämn`/`udda`/`datum` in 2 279 rows | not modelled (PLAN.md A6) |
| `value` is not a ban flag | `Parkering, service, avgift` (1 513), `Parkering, avgift` (588), `Förbud mot att parkera fordon` (113), … while `copy_value` always says "förbjuden" | ignored; every row in this dataset is a miljöparkering ban |
| The prose is authoritative | `copy_value` is the sign text | the parser prefers it and reports disagreements with the `day`/`tid` columns as warnings |

`geom` is stored as JSON: a list of polyline parts, each a list of `[lon, lat]` pairs. A
`MultiLineString` keeps its parts separate so no phantom segment is created between them.

## Refresh

```bash
uv run python -m carhelper.cli ingest --report   # download, validate, load (atomic)
uv run python -m carhelper.cli ingest --force    # reload even if the bytes are unchanged
uv run python -m carhelper.cli status            # what is loaded, with timestamps
uv run python -m carhelper.cli near --lat 55.602857 --lon 12.977609
```

- Downloads go to `data/cache/<dataset>.geojson` and are the fallback when the portal is
  unreachable (the summary then says `cached:`).
- A load is one transaction over both datasets: a validation or constraint failure leaves the
  previous rules untouched (`tests/test_ingest.py::test_a_failed_keep_the_previous_data`).
- An unchanged file is not re-inserted; only `checked_at` moves. `--force` bumps `load_version`.
- The daily worker (phase 5) calls the same `ingest()` function.

## Fixtures

`tools/build_fixtures.py` regenerates the committed mini datasets (51 miljö features and 58
parking sections within ~100 m of the three PLAN.md §9.3 points) plus `area_codes.json`, a
golden file of every raw area-code spelling. Tests load them with
`ingest(..., enforce_floor=False)`; the production path always enforces the feature-count floor
(1 500 / 2 500), so a truncated download can never replace the tables.

## SQLite requirements

The spatial prefilter uses R*Tree virtual tables. Python's bundled SQLite (macOS 3.50.4,
Debian bookworm, the `python:3.12-slim` image) has them; `sqlite3` must be compiled with
`SQLITE_ENABLE_RTREE`. `geo` falls back to a bbox scan when the rtree table is missing, which is
correct but slower — `status` prints `rtree: ja/nej`.
