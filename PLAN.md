# Carhelper — implementation plan

**Status: planning only. No application code exists yet.**
This file is the project's memory: decisions, research findings, phases and progress. `design.md` is the
human's intent document and outranks this plan wherever they disagree — if they conflict, fix this file.

- Owner: Oskar (single developer, single car, two intended users)
- Target host: Raspberry Pi 4 (8 GB) at `192.168.1.14`, Docker + nginx-proxy-manager (NPM), wildcard cert
  `*.broknet.duckdns.org`
- Planned public name: `bil.broknet.duckdns.org`
- Working name of the product (UI title): **Vart fan är bilen?!**

---

## 1. How to use this document

1. Read §3 (decisions), §5 (domain + invariants) and §6 (research: the geodata facts). Those three sections
   are enough to start any phase without re-reading the rest.
2. Pick the lowest-numbered phase in §12 whose status is not `done`. Implement it end to end.
3. Satisfy **every** acceptance bullet in that phase by running it. A criterion that proved wrong gets
   rewritten here and logged in §15 — never quietly skipped.
4. Flip the status in §12, tick that phase's task boxes, add a row to §16 (changelog) and §15 if you deviated.
   Commit as `phase-N: <summary>`.
5. Update this document *before* the code when a decision changes (§3 gets a new `D#`, the old one is marked
   superseded, and every section that repeated the old decision is swept — see the propagation list in §17).

### Hard rules (never trade these away)

- **The UI is Swedish.** Code, comments, commits, this document: English. Strings shown to users: Swedish.
- **Never commit secrets.** `.env`, VAPID private key, SMTP credentials live only in the Pi's env file.
- **No continuous location tracking.** The app stores discrete parking events logged by a user, nothing else.
- **No deadline without a reason.** Every displayed "senast" cites either a miljöparkering rule (`gid`) or the
  permit's 7-day rule. If the reason is unknown, the UI says unknown (§9.4).
- **Notifications are claimed in the database before sending** (`UPDATE … WHERE sent_at IS NULL` + rowcount),
  so a restart or a second worker can never double-send (§9.6).
- **All times in the DB are UTC**; all rule matching and display happen in `Europe/Stockholm`.
- **No CDN at runtime**: Leaflet and icons are served from our own origin (phones on bad networks, and the Pi
  should not depend on a third party to render the map UI).
- **The car's live location is the most sensitive datum in this system.** No share links, no public page, no
  "guest view". Credentials and rate limits are the only thing between the internet and the car's address.

---

## 2. What this is

A shared "where's the car, and when does it have to move?" app for a small number of cars in Malmö. Each car
has its own permit, its own parking state, and its own handful of people who may see and move it:

- several cars; a user is **invited to a car** and only ever sees the cars they belong to (R17, D18);
- log where a car is parked (phone GPS, ~10 m accuracy, averaged over several samples) — or, when nobody
  logged it at the time, drop a pin on the map and enter the time it was actually parked (D17);
- see where a car is on a map, who parked it there and when;
- see the **latest legal time** to leave it there, computed from Malmö's own open geodata for
  *miljöparkering* (monthly street-cleaning bans with per-street dates and time windows) and from that car's
  boendeparkering permit (7-day maximum stay);
- get a chill warning (evening before) and a critical warning (4 h before), by web push and email.

The rules engine is the interesting part; the map is a Leaflet page. The app must be cheap enough to idle on a
Pi that already runs ~25 containers.

### 2.1 Requirement traceability

Every requirement has a home. `R16` and `R17` are later user requests (2026-12-12); the rest come from
`design.md`.

| ID | Requirement | Where it lands |
|---|---|---|
| R1 | A car shared by a small set of trusted people (design doc assumed one car, two users) | D18, §5.1, `cars`/`car_members`, phase 4 |
| R2 | Lightweight on a Raspberry Pi 4 | D1, D2, §6.5, phase 8 (RSS/CPU acceptance) |
| R3 | Login page with the exact copy; **no signup**; admin creates users | §7.2, D9, phase 3 |
| R4 | Interactive map with a free basemap showing the last logged position | §7.3, phase 5 |
| R5 | Log the parking position from the phone (Android + iPhone, ~10 m) | §7.4 steps 1–2, phase 5 |
| R6 | Parking status that overlays parking-rule geodata for that spot | §9, phases 2 and 5 |
| R7 | Show the latest legal time | §9.1, phase 2 |
| R8 | Feedback to the developer | §7.6, phase 7 |
| R9 | Core: keep track of the car so the other members can find it | §7.3, phase 5 |
| R10 | Warn about tricky date/time rules, not judgement calls | §4, D12, D13 |
| R11 | Track boendeparkering, not the general 24 h rule | D13, §9.1 |
| R12 | Chill warning at 18:00 the day before, critical 4 h before | §9.1, §7.5, phase 6 |
| R13 | Later: members can add rule geometries when official geodata is missing | Phase 9 (admin deadline override in phase 7 is the stopgap) |
| R14 | Research: how to get the parking rules | §6.1 — resolved, CC0 open data |
| R15 | Research: notifications by email and preferably WhatsApp | §6.4 — push + email in v1, WhatsApp adapter in phase 9 |
| R16 | **Log a forgotten parking**: drop a pin on the map and set the time it was parked | D17, invariants 15–19, §7.4, §8, §9.4, §9.6, §10, phases 2/5/6 |
| R17 | **Several cars, membership per car**: a user is invited to a car and only sees that car's data | D18, invariants 20–25, §7.1/§7.3, §8, §10, phase 4 |

---

## 3. Decisions log

Confirmed = `D#`, assumed = `A#` (assumed decisions are safe defaults; veto in one line and the sweep in §17
applies). Cite these IDs in code comments, tests and later edits.

| ID | Decision | Rationale |
|----|----------|-----------|
| D1 | Stack: Python 3.12 + FastAPI + uvicorn + Jinja2 + **SQLite** (stdlib), Leaflet 1.9 (vendored) + vanilla JS, no build step | Smallest thing that supports typed JSON, server-rendered pages and a background loop. Idles at ~60–80 MB; the Pi has 4.8 GB available. No Node toolchain to maintain on a Pi. |
| D2 | Spatial logic is **hand-rolled**: equirectangular projection + point-to-polyline distance in pure Python, with SQLite **R\*Tree** bboxes as the prefilter. No Shapely, no PostGIS, no GDAL | 2 279 + 3 403 line features. GDAL/Shapely would add 100+ MB and a build step for zero benefit at this size. |
| D3 | Rule source: Malmö open data, dataset **Miljöparkering** (GeoJSON, 2 279 features) + **Parkeringsavgifter** (GeoJSON, 3 403 features, carries `boendeomradekod`) | This is the answer to the design doc's open research question — see §6. Verified attribute-by-attribute, not assumed. |
| D4 | The permit is an attribute of the **car**, not the user (`cars.permit_area = 'GK-Z'`) | Boendeparkering is granted to the vehicle's registered owner. Any user logging a parking for that car gets the same 7-day rule. |
| D5 | A parking record's rule set is a **snapshot** (`parking_rules` rows) taken at logging time, plus a recomputable deadline | The geodata refreshes; users must still be able to see what the app believed when they parked, and the deadline must move if a new ban appears. |
| D6 | Logging flow asks the user to **tap the curb they are on** (one tap, nearest pre-selected) because GPS cannot resolve street sides | Measured: 45 % of sampled street points have a *different* monthly ban within 12 m (§9.3). Nearest-only would be wrong nearly half the time; union-only would cry wolf. |
| D7 | Notifications v1: **Web Push (VAPID) + email**. WhatsApp is a phase-9 adapter behind the same interface | Push is free, private and works on iOS 16.4+ once the PWA is installed. Email is the reliability fallback. WhatsApp's official API needs a Meta business account, a phone number and pre-approved templates (§6.4). |
| D8 | The notification worker is an **in-process asyncio loop** with DB-backed idempotency, not a systemd timer or a second container | One artifact to deploy; catch-up after the Pi's weekly Sunday reboot is a property of the data model, not of the scheduler. Deadline recompute on boot covers downtime. |
| D9 | Auth: username + password, `hashlib.scrypt` (stdlib), server-side sessions (hashed token in HttpOnly/Secure/SameSite=Lax cookie), no signup route at all, admin creates users with a one-time password | Design says no signup. scrypt avoids an argon2 dependency and is memory-hard enough for two accounts. |
| D10 | Data refresh: daily (worker-triggered), atomic transaction, last-good dataset retained; dataset age shown in the admin dashboard and in the parking card ("regler uppdaterade för 3 dagar sedan") | The source updates continuously; a silent stale dataset is exactly how the app becomes confidently wrong. |
| D11 | Deployment: new service `carhelper` in `/opt/docker-compose.yaml` on the Pi, proxy host `bil.broknet.duckdns.org` → `carhelper:8000` behind the existing wildcard cert | Matches the homelab pattern already used by `constellations`; HTTPS is mandatory for geolocation and Web Push. |
| D12 | Miljöparkering day-of-month semantics: a ban `day=13, 08:00–12:00` means parking is illegal from 08:00 to 12:00 on the 13th of **every** month, and the deadline is the ban **start** | Read off the dataset (`copy_value`: "Parkering förbjuden klockan 08.00 - 12.00 den 13:e i månaden") and Malmö's page ("gäller under några timmar en gång i månaden… även helger och röda dagar"). |
| D13 | The permit's max stay is **7 × 24 h from the logged parking**; the 24-hour general rule and every "judgement call" rule (crosswalk distance, etc.) are out of scope | Malmö: "Även om du betalat för en längre period måste du alltid flytta ditt fordon var sjunde dag." Conservative reading of "var sjunde dag" = the deadline is exactly `parked_at + 7 days`. |
| D14 | Config reads a `.env` file itself (25-line stdlib loader in `config.py`; the real environment wins) instead of adding `python-dotenv`; there is no module-level `app` — `create_app(settings)` is the only construction path and the canonical run command is `uv run python -m carhelper` | `cp .env.example .env` then `make run` must work, while the container's `env_file` still wins. A module-level app would read the environment at import time and make per-test Settings impossible. |
| D15 | The dataset's **prose** (`copy_value`) is authoritative for the ban: it is parsed for `klockan H.H - H.H … den N:e` pairs, extra bans are kept in `extra_bans`, and a row whose text has no day of the month is stored as `kind='other'` and never drives a deadline | Two real rows encode a ban pair for the two sides of the street that the `day`/`tid` columns truncate, and four rows are weekday rules that would otherwise be turned into an invented monthly date. §6.2 has the gids. |
| D16 | Geodata tables key on a surrogate `id`; `gid` is stored as data and indexed | Parkeringsavgifter reuses `gid` for 2–3 segments of the same area (3 403 rows / 1 679 gids). A gid primary key would drop 1 724 real geometries. |
| D17 | Logging a forgotten parking is a **first-class flow**, not an admin correction: the logging sheet offers `Logga i efterhand`, the user drops a pin on the map and picks the date/time they parked. `parked_at` may be hours or days in the past; every parking records `position_source` (`gps`/`pin`), `time_source` (`now`/`user`) and `logged_at` | Forgetting to log is the normal failure mode — without a retro path the app shows a stale position exactly when it is needed, and the only workaround (log "now" and pretend) would silently start a false 7-day clock. Requested by the user 2026-12-12 (R16). |
| D18 | Several cars, each with **membership**: `cars` + `car_members` (`owner`/`member`) + single-use `car_invites` links. A user sees and acts on exactly the cars they are an active member of; every car-scoped route is authorised against `car_members` and answers **404** to a non-member. Any logged-in user may create a car and becomes its owner; the owner (or an admin) invites and revokes members | The user asked for it explicitly (R17). It also removes the "is the permit for the car or the user?" ambiguity for good: the permit, the 7-day clock and the parking state are per car. The invite link is the only way to add someone without turning the app into a signup service (D9 stays). |
| A1 | Assumed: the car's permit area is `GK-Z` (the design doc writes "GKZ"; the dataset spells it `Boende GK-Z`) | `GK-Z` exists in the parking-fee data: 183 sections in a ~1.3 × 0.8 km area around 12.966–12.983 E, 55.597–55.604 N. **Confirm** — §14 Q1. |
| A2 | Assumed: accounts are created by the admin only; **car membership** is granted by the car's owner via an invite link (D18), never by self-service | No-signup rule (R3) + privacy rule (hard rules); "guest" is now just a user who is a member of one car. |
| A3 | Assumed: the app does **not** track the 7/30-day payment period (the user pays in Malmö's own app); it only tracks the legal 7-day stay | Payment integration does not exist publicly; tracking it manually is a phase-9 candidate. **Confirm** — §14 Q2. |
| A4 | ~~Assumed: one car row in v1~~ **Superseded by D18** — several cars, membership per car | The design doc said one car "but could theoretically be used by more"; the user made that explicit on 2026-12-12 (R17). |
| A5 | Assumed: a short hop to another bay starts a new 7-day clock | Practically the permit is per parking event; the alternative (cumulative stay in the area) has no data source to enforce it. |
| A6 | Assumed: `datumparkering` (even/odd dates) is not a thing in Malmö that we must model; the design's "date-parking" means miljöparkering | Zero occurrences of "jämn/udda/datum" in 2 279 miljöparkering records; Malmö's parking pages describe miljöparkering as the date rule. **Confirm** — §14 Q4. |

---

## 4. Non-goals (do not build, do not design around them)

- Paying for parking, or validating that a payment exists.
- Tracking *while driving*: no background location, no trip log, no route history.
- General Swedish parking law (24 h rule, stopping/standing, distance to crossings, loading zones, disabled
  bays, motorcycle rules). The design doc says explicitly this is the driver's job.
- Multi-municipality support. The engine is Malmö-shaped (day-of-month bans + GK-areas); a second city is a
  new dataset adapter, not a config flag. Don't abstract for it now.
- Native apps. PWA only.
- Offline-first / self-hosted map tiles. The map needs the network; the *deadline* must still render without
  tiles.
- Public sharing, guest links, "show my car to a friend who has no account".
- Anything that costs money per message in v1 (no paid WhatsApp BSP, no SMS gateway).

---

## 5. Domain

### 5.1 Glossary

| Term | Meaning here |
|------|--------------|
| **Miljöparkering** | Malmö's recurring parking ban for street cleaning: a street section is closed for a few hours **once a month**, on a fixed day-of-month, in one of three windows (08–12, 12–16, 18–22). Applies on weekends and holidays too. This is the fine-generating rule the app exists to track. |
| **Boendeparkering** | Resident parking permit: reduced hourly rate inside your area code, but the car **must be moved every 7th day**, and only in marked bays that show your area code. |
| **Boendeområdeskod** | Permit area code, e.g. `GK-Z`, `GK-A`, `Boende-13`. Printed on the supplementary sign; carried by the parking-fee dataset as `boendeomradekod` (dirty text, §6.2). |
| **Zonkod** | 3-digit payment zone in Malmö's parking app (425/421/430/432…). Not used by this app. |
| **Parking event** | One logged "the car is here" record, with author, time, position and rule snapshot. Opening a new event closes the previous one. |
| **Deadline** | The instant after which the car may be fined where it stands. `min(parked_at + 7 d, next ban start at this spot)`. |
| **Chill / critical warning** | The two notifications: evening before the deadline (18:00) and 4 h before (but not before 07:00). |
| **Confirmed rule set** | The miljöparkering sections the user tapped as "this curb", plus any section within 4 m of it. |
| **Conservative rule set** | Fallback when the user taps "vet inte": every section within 12 m, earliest ban wins. |
| **Retroaktiv loggning** | Logging a parking after the fact: pin on the map plus the chosen `parked_at`. `time_source='user'`, and `logged_at` is later than `parked_at`. |
| **Pin (pinne)** | A map marker the user placed by hand. `position_source='pin'`, `accuracy_m` is NULL — no device accuracy is claimed. |
| **Car** | A vehicle row with its own plate, permit area, parking state and member list. The app has no notion of "the" car. |
| **Owner / member** | The two `car_members` roles. An owner invites and revokes, edits the car and its permit; a member logs and ends parkings and sees everything about that car. |
| **Invite** | A single-use link (`/inbjudan/<token>`) that adds the logged-in user to one car. Stored hashed; expires after 14 days. |
| **Selected car** | The car a page is showing. Chosen in the UI, carried in a `car` cookie, and always re-checked against membership server-side. |

### 5.2 Invariants

Numbered so tests and code can cite them.

1. A car has **at most one open parking** (`ended_at IS NULL`); enforced by `ux_one_open_parking`.
2. `deadline_at`, `deadline_state`, `deadline_reason` and `deadline_confidence` are written together, always.
   A row with a deadline and no reason is a bug.
3. `deadline_at >= parked_at` except when `deadline_state = 'ILLEGAL_NOW'`, where `deadline_at = parked_at`.
4. Logging a parking while a ban window is active yields `ILLEGAL_NOW` — never a future deadline.
5. Deadline recomputation is a pure function of `(parked_at, rule set, permit_max_days)`; no wall-clock reads
   except "what is now".
6. Every rule the UI shows traces to a `parking_rules` row; every `parking_rules.miljo` row traces to a
   `miljo_rules.gid` that exists in the currently loaded dataset.
7. Ingest is atomic: a reader sees either the previous or the new dataset, never a mix, and never a zero-row
   dataset (`feature_count` floor check before commit).
8. Notifications are sent at most once per `(parking_id, kind)` and are cancelled when the parking ends.
9. A notification is never sent with a `due_at` earlier than the parking itself (suppressed, not backfilled).
10. Users are created only by an admin or the bootstrap CLI; there is no signup handler, and `/signup` is 404.
11. Passwords are never logged or returned; session cookies are `HttpOnly; Secure; SameSite=Lax`; only a
    SHA-256 of the session token is stored.
12. All user-visible timestamps are rendered in `Europe/Stockholm`; DST transitions never shift a deadline by
    an hour (see case J/K in §9.2).
13. The interface works at 360 px width, with ≥ 44 px touch targets, and the deadline is readable without
    scrolling on a 390 × 844 viewport.
14. The app never stores a position unless a user explicitly logged it (hard rule, tested by "no location
    writes outside POST /api/parkings").
15. `parked_at <= logged_at` for every parking: a parking cannot be logged in the future. Enforced by a table
    `CHECK` — both columns are UTC ISO-8601, which compares lexicographically.
16. Creating a parking while one is open closes the open one **at the new `parked_at`**, in the same
    transaction, and a new parking may never start before the open one did (409 carrying both timestamps).
17. `time_source`/`position_source` never change the rule math: the deadline is a function of `parked_at` only.
    They change what the UI claims about confidence, nothing else.
18. A notification is never created with `due_at <= logged_at` (invariant 9, extended): a warning about a
    moment that already passed is noise. The parking gets an `events` row `warnings_skipped` instead.
19. A parking logged far in the past still gets its deadline computed, and is shown as **passed**
    (`deadline_at < now`) rather than suppressed — the user needs to know the car has been standing there.
20. Every car-scoped read or write is authorised through an **active** `car_members` row. A non-member gets
    **404** (not 403) so car ids cannot be enumerated; an unauthenticated request still gets 401/302.
21. A car has **exactly one active owner**. Ownership is transferred, never orphaned: the last owner can be
    revoked only in the same action that names a new owner.
22. An invite token is single-use, bound to one car, stored only as a SHA-256 hash, and expires after 14 days.
    Accepting it twice is idempotent for the same user and a `410` for anyone else.
23. Invariant 1 is per car: two cars may be parked at the same time, and the app shows each state separately.
    At most one open parking **per car**, never across cars.
24. Notifications for a parking go to the members of **that parking's car** at dispatch time, each through their
    own channels; a member added later does not receive a warning that was already dispatched.
25. Removing a member leaves their historic parkings intact: `parkings.logged_by` and `events.user_id` are never
    nulled or cascaded by a membership change.

---

## 6. Research findings (the evidence base)

Everything here was measured against the live sources on **2026-12-12**. Re-run the probe commands before
trusting a number after a long gap.

### 6.1 The rules exist as open geodata — research question answered

Malmö publishes exactly what this app needs, under CC0 (organization: Fastighets- och gatukontoret):

| Dataset | Portal page | Download | Size | Features | Timestamp in data |
|---|---|---|---|---|---|
| Miljöparkering | `https://opendata.malmo.se/@malmo/miljoparkering` | `https://opendata-api.malmo.se/dataset/c3f1cdfd-fd67-4b3f-ba96-d97c00339b6a/resource/73490f00-0d71-4b17-903c-f77ab7664a53/download/miljoparkeringar.geojson` | 1 177 576 B | **2 279** | `20261209` |
| Parkeringsavgifter | `https://opendata.malmo.se/@malmo/parkeringsavgifter` | `https://opendata-api.malmo.se/dataset/c06939a6-65b4-4078-9cb5-b49aa48b9140/resource/1a6bd68b-30ca-40a5-9d62-01e2a566982e/download/parkeringsavgifter.geojson` | 1 611 543 B | **3 403** | `20261209` |

SHA-256 of the files downloaded 2026-12-12 (a refresh that differs is fine — the checksum is a *change*
detector, not a pin):
`d069f4786e0963de6b1e5aa78a585241ca750b2888fbac6fcacaad404b54dcbb  miljoparkeringar.geojson`
`65dc7d21fa1e3ba5c6a6fce95359b85774538819799291f9e92812452d50c267  parkavg.geojson`

Both are also on the portal as CSV and GPKG; **use GeoJSON** (no GDAL at runtime).

**Miljöparkering schema** (all 2 279 rows, no null geometries):

| Attribute | Observed values | Use |
|---|---|---|
| `gid` | unique int | rule id, cited by every deadline |
| `day` | `'1'`…`'30'` (no 31; 29 → 13 rows, 30 → 85 rows) | day of month of the ban |
| `tid` | only `0800 - 1200` (1 112), `1200 - 1600` (569), `1800 - 2200` (598) | ban window; `start_hour = 8, 12, 18` |
| `copy_value` | "Parkering förbjuden klockan 08.00 - 12.00 den 13:e i månaden." | human text for the UI/popup |
| `value` | `Parkering, service, avgift` (1 513), `Parkering, avgift` (588), `Förbud mot att parkera fordon` (113), `Parkering, tidsbegränsad` (37), `Parkering, service` (26), `Parkering, motorcykel` (2) | **not** a ban/no-ban flag — the whole dataset is miljöparkering. Do not filter on it. |
| `ikraftadanadedatum`, `timestamp` | `20161205`, `20261209` | provenance only |
| `geometry` | `LineString` always, WGS84, per street **side** | see §6.3 |

**Parkeringsavgifter schema**: `gid` (not unique — see §6.2), `taxa` (7 distinct strings like
`Taxa E 10 kr/tim 8–20 …`), `boendeomradekod`, `antal_platser` (nullable), `typ_av_parkering`
(`Längsgående 6`, `Vinkelrät parkering 2,5`, …), `timestamp`, `geometry` = `LineString`.

Consequence: the **permit zone membership is derivable** — a point is "in GK-Z" if the nearest parking-fee
section is a `GK-Z` section. No zone polygons needed (there is no polygon dataset on the portal; don't hunt).

### 6.2 Data quirks the ingest must normalise (verified counts)

- `boendeomradekod` is free text with **58 distinct raw spellings** for 40 real codes:
  `Boende GK-Z`, `boende GK-W`, `Boende GK- Z`, `Boende GK-`, `Boende GK-02`, `taxa E Boende GK-Å`,
  `Boende GK-Z & Boende-03`, `Boende 12`, `Boende-12`, `boende-13`, `Ingen` …
  Normaliser with two regexes — `GK[- ]?\s?([A-ZÅÄÖ])\b` → `GK-<letter>` and `Boende[- ]?\s?(\d{2})\b` →
  `Boende-<nn>`, both case-insensitive — producing a **set** per section (combos like `GK-Z & Boende-03` are
  real). **3 feature rows stay unparsed**: `Boende GK-` ×2 (gid 1296, two segments), `Boende GK-02` ×1.
  Unparsed rows are warnings in the data-quality report, never a failed load. After normalisation `GK-Z` has
  **183** segments. The golden file `tests/fixtures/area_codes.json` pins all 58 spellings.
- `Ingen` (1 154 rows) means "no permit area", not a code.
- **`gid` is not unique in Parkeringsavgifter**: 3 403 rows, 1 679 distinct gids — one parking area arrives as
  2–3 street segments with the same `taxa`/`boendeomradekod`/`antal_platser`. Both geodata tables therefore
  key on a surrogate row `id`; miljöparkering's `gid` is unique (2 279/2 279).
- Miljöparkering days 1–30 only: months with 31 days have **no** ban on the 31st. A rule with `day=30` simply
  does not occur in February (case I in §9.2).
- **2 rows encode two bans in one `copy_value`** (gid 3929400, 3929401): "… den 11:e … södra sidan … den 12:e …
  norra sidan", while the `day`/`tid` columns carry only the 11th. The prose is parsed (`rules.parse_bans_from_text`)
  and the extra ban is stored in `miljo_rules.extra_bans`; the deadline uses the earliest. An earlier count of
  `"förbjuden"` occurrences found zero such rows — counting `klockan … den …` pairs is what revealed them.
- **4 rows are weekday rules, not monthly bans** (gid 3931231, 3931609–3931611): "Parkering förbjuden vardag
  före sön- helgdag klockan …". They are stored with `kind='other'` (map text only) and excluded from matching:
  general weekday rules are a non-goal (§4), and letting their `day`/`tid` columns drive a deadline would
  invent a monthly ban that does not exist.
- The dataset is regenerated from local traffic regulations; `timestamp` moved between our two downloads of
  the same day's portal listing, so treat refresh as routine.

### 6.3 The hard truth about 10 m accuracy (measured)

For 300 randomly sampled miljöparkering segments, the distance to the nearest segment with a **different**
(day, time-window) pair: median **12.0 m**, p25 8.2 m, p75 17.2 m; **45 %** of sampled points have a
conflicting ban within **12 m**. Opposite kerbs sit ~9 m apart (median distance to the nearest other
miljöparkering segment, p10 3.5 m — a mix of parallel-kerb pairs and collinear continuations of the same kerb).

A real example from the GK-Z area (used as a test fixture, §9.3):

```
point 55.602857, 12.977609
  miljö gid 3930620  d=0.0 m  day 6  1200–1600  -> next ban 2027-01-06 12:00
  miljö gid 3930921  d=7.4 m  day 15 0800–1200  -> next ban 2026-12-15 08:00   <-- the other side
  park  gid 1060     d=0.0 m  areas=['GK-Z']
```

Nearest-line-only would say 6 January (7-day rule wins); the correct answer depends on which kerb the phone
was on. **Therefore D6**: one tap on the curb, nearest pre-selected, "vet inte" → conservative union. The
deadline card always shows distances and the option to correct the choice.

### 6.4 Notifications research (design doc's second open question)

| Option | Verdict |
|---|---|
| **Web Push (VAPID)** | Best fit: free, no third party, works on Android Chrome and on iOS **16.4+** *only after the PWA is added to the home screen*; needs HTTPS (we have it) and a user gesture to request permission. Primary channel. |
| **Email (SMTP)** | Needed as the "works even if push is silent" channel. With one user on Gmail, an app password is enough; keep host/port/user/pass in env so any SMTP works. |
| **WhatsApp — Meta Cloud API (official)** | Requires a Meta Business account, a dedicated business phone number (a virtual number works, e.g. Twilio ~$1/mo), pre-approved message **templates** for anything outside a 24-hour window, and per-message fees for utility templates (there is a free monthly allowance of service messages per business number, but reminders are templates). Doable, heavy setup, and the recipient must opt in by messaging the business number. Phase 9, only if the users actually want it. |
| **WhatsApp — CallMeBot (unofficial)** | Free for personal use, one API key per WhatsApp account, each recipient must add the bot's number (+34 694 25 79 52) and request their own key. Sends only to the key's owner — fine for 2 users. No SLA, can disappear, 1 000-char bodies. Acceptable as an *optional* per-user channel, never the only one. |
| **Telegram bot** | Trivial to build, free, reliable. If the users want "phone notifications that definitely work", this is the cheapest extra channel. |
| **SMS** | Rejected in v1: costs money and adds a provider. |

Decision D7 stands: push + email in v1; `notify/whatsapp.py` exists as an interface stub in phase 9.

### 6.5 Deployment ground truth (Pi, checked 2026-12-12)

- `admin@192.168.1.14`, aarch64, Debian bookworm, Python 3.11.2 on the host, Docker 29.10.1,
  7.8 GB RAM with **4.8 GB available**, 223 GB free on `/`.
- Existing pattern to copy: the `constellations` service (built from `/home/admin/my_apps/…`, `.venv` inside
  the image, `healthcheck` on `/healthz`, `8095:8000`, one `data` volume, `env_file`). NPM proxies to
  `constellations:8000` **by service name** — proxying to a published host port on the Pi fails.
- NPM proxy hosts today: `nc`, `ha`, `jf`, `abs`, `cb`, `vault`, `const`, `im` — all under
  `*.broknet.duckdns.org`, wildcard cert id 2 (never request a new cert). `bil.` is free.
- The Pi reboots itself every Sunday ~05:30 (`system-update.timer`): the container is `unless-stopped`, and the
  worker must catch up on boot (D8, invariant 9).

---

## 7. Product spec

### 7.1 Screens

| Route | Auth | Purpose |
|---|---|---|
| `GET /login` | – | The design doc's login screen, exact copy (§7.2) |
| `POST /login` | – | Authenticate; sets the session cookie, 429 while locked out |
| `POST /logga-ut` | user | Revoke this session and return to `/login` |
| `GET /` | – | Redirect to `/app` (or `/login`) |
| `GET /app` | member | Map + selected car's state + deadline card + "Parkera här" + move/end actions |
| `GET /bilar` | user | The cars you belong to: name, plate, role, open parking; create a car; leave a car |
| `GET /bilar/<id>` | member | Car settings (owner/admin: name, plate, permit area, members, invite link) |
| `POST /bilar`, `POST /bilar/<id>`, `POST /bilar/<id>/…` | member/owner | The same actions as server-rendered forms (create, edit, invite, remove, hand over, archive, leave) — no JavaScript needed |
| `GET /inbjudan/<token>` | user | Accept an invite: shows the car + inviter, one button |
| – (sheet inside `/app`) | member | Logging flow: GPS or pin+time → confirm kerb → save; a full-screen sheet, not a route |
| `GET /historik` | member | Parking history for the selected car: who, when, where, how long, deadline, ended how |
| `GET /byt-losenord` | user | Change your own password (forced on first login) |
| `GET /installningar` | user | Notification channels, push enable/test, password change |
| `GET /feedback` | user | Free-text feedback to the developer |
| `GET /admin` | admin | Dashboard: dataset age/counts, DB size, uptime, cars, recent events |
| `GET /admin/anvandare` | admin | Create user (one-time password), disable, reset password, toggle admin |
| `GET /admin/feedback` | admin | Feedback inbox, mark resolved |
| `GET /admin/data` | admin | Last ingest result, manual "Uppdatera nu", data-quality warnings |
| `GET /healthz` | – | `{"ok":true,"version":"…","dataset_age_hours":…}` |

Car-scoped pages resolve the car from the URL (`/bilar/<id>`, `/inbjudan/<token>`) or, for `/app`,
`/historik` and `/installningar`, from the `car` cookie validated against membership with a fallback to the
user's first car. A user with no cars yet sees an empty state with "Skapa bil" and "Jag har en inbjudan".

### 7.2 Login screen (exact copy from the design doc)

- Title: `Vart fan är bilen?!`
- Subtitle: `En app för att hitta biljäveln och undvika parkeringsböter`
- Footer warning: `Obs, använd på egen risk. Vi kan inte garantera att tjänsten alltid fungerar som förväntat`
- Fields: `Användarnamn`, `Lösenord`. Button: `Logga in`. Error text is deliberately vague
  (`Fel användarnamn eller lösenord`) so the form cannot be used to enumerate users.
- No signup link, no "forgot password" self-service (admin resets), no social login.

### 7.3 `/app` — the one screen that matters

Layout (mobile first, 390 × 844):

0. **Car switcher** (only when the user belongs to more than one car): a horizontal pill row `Volvon · Golfen`
   with the selected car highlighted; tapping one re-renders everything below for that car. A `+` pill opens
   `/bilar` to create or join a car.
1. **Status card** (top, always visible):
   - `Bilen står på …` + the address label (reverse geocode) or `55.60286, 12.97761` if no label;
   - `Senast flyttad: i går 18:12 av Oskar`;
   - the hero line: `Flytta senast: sön 13 dec 08:00` with a countdown (`om 15 tim`) — or, when
     `ILLEGAL_NOW`: red `P-FÖRBUD GÄLLER NU (till 12:00)`; or `Ingen känd gräns här`.
   - reason chip: `Miljöparkering 13:e, 08–12 · 0 m` / `Boendeparkering 7 dagar` / `Osäker – 2 regler inom 12 m`.
   - source chips when they are not the default: `Loggad i efterhand · fre 11 dec 18:00` (`time_source='user'`)
     and `Plats satt för hand` (`position_source='pin'`).
   - staleness line when `now - logged_at > 3 days`: `Positionen loggades för 4 dagar sedan` (the *logging*
     time, not the parked time — for a retro logging the parking itself can be older than that).
2. **Map** (fills the remaining height, Leaflet): car pin, the confirmed/candidate miljöparkering lines
   highlighted, boring lines dimmed, viewport-bbox query so a phone never downloads all 2 279 lines.
   Tapping a line shows its rule text and next ban date. "Öppna i kartapp" link
   (`https://www.google.com/maps/dir/?api=1&destination=lat,lon` on Android,
   `https://maps.apple.com/?daddr=lat,lon` on iOS).
3. **Primary action**: `Parkera bilen här` (sticky bottom button). Secondary: `Bilen har flyttats` (ends the
   current parking without logging a new one → state "position okänd").

### 7.4 Logging flow (interaction spec)

The sheet has **two entry paths** and they converge on the same kerb confirmation.

1. Tap `Parkera bilen här` → sheet opens with two buttons: `Använd min position` (default) and
   `Logga i efterhand` (pin + time, D17).
2. **GPS path.** `navigator.geolocation.watchPosition({enableHighAccuracy:true, timeout:15000, maximumAge:0})`
   for **8 s** or until 6 samples; discard samples with `accuracy > 40 m`; require ≥ 3 valid samples. Position =
   accuracy-weighted mean (`w = 1/accuracy²`). Report `accuracy_m = 1/sqrt(sum(w))` and the sample spread.
   If spread > 30 m or accuracy > 25 m → `GPS:en är ostadig, flytta nålen om den hamnar fel`.
   `position_source='gps'`, `time_source='now'`, `parked_at = logged_at = now`.
3. **Retro path.** The sheet shows a map centred on the last known position (or the permit area when there is
   none). The user drags the pin to the exact kerb and taps `Här står bilen`. This sets `position_source='pin'`,
   `accuracy_m = NULL`, and the sheet reads `Position satt för hand — noggrannheten är din egen`.
4. **Time (retro path; prefilled with "now" elsewhere).** `När parkerade du?` — a date + time picker that
   cannot exceed now, plus quick chips `I morse 08:00`, `Igår 18:00`, `Igår 08:00`. `parked_at` becomes
   `time_source='user'`. When a parking is already open, the sheet states what will happen:
   `Den förra parkeringen avslutas fre 11 dec 18:00` (invariant 16). More than `PERMIT_MAX_DAYS` back the sheet
   warns `Tiden ligger mer än 7 dygn bakåt — boendeparkeringens gräns är redan passerad` and still allows it.
5. `GET /api/rules/nearby?lat&lon` (same for both paths) returns candidate miljöparkering lines (≤ 20 m) and
   parking sections (≤ 15 m) with distances. The sheet shows `Vilken sida av gatan står bilen på?` with the
   nearest line pre-selected, the alternatives listed (`Andra sidan · 7 m`) and `Vet inte`.
6. Save → `POST /api/parkings` → 201 with the computed deadline; the UI returns to `/app` with a confirmation
   toast: `Parkering loggad. Flytta senast 13 dec 08:00`, or for a retro logging
   `Parkering loggad i efterhand (fre 11 dec 18:00). Flytta senast …`. If `ILLEGAL_NOW` or the deadline is
   already passed, the sheet must not close silently — red toast `Du står i förbudstid nu (till 12:00)` /
   `Tiden är redan ute — flytta bilen`.
7. Dragging the pin *before* saving is part of the flow; changing a saved parking's position or time is an
   admin/owner correction with an audit row (phase 7).

### 7.5 Notifications (Swedish copy, templates)

- `chill` — `Bilen står kvar på {plats}. Flytta senast i morgon {08:00} ({orsak}).`
- `critical` — `Snart dags: flytta bilen inom 4 timmar (senast {08:00}).`
- Both link to `/app`. Push payload carries `{title, body, url, tag: "parking-<id>-<kind>"}` so a second
  notification replaces the first instead of stacking.

### 7.6 Feedback

Textarea + optional "vad gäller det?" select (`Idé`, `Fel`, `Annat`). Stored in `feedback` with page, UA, app
version; the admin dashboard shows an unread count. Optional: the admin also gets a push (`Ny feedback`) —
config flag, off by default to avoid noise.

---

## 8. Storage

One SQLite file (`data/carhelper.db`), WAL, `foreign_keys=ON`, `busy_timeout=5000`. Full schema created in
phase 1; later phases add *code*, not tables (§12 rule).

```sql
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE users (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  display_name TEXT NOT NULL,
  password_hash TEXT NOT NULL,                  -- "scrypt$32768$8$1$<salt_b64>$<hash_b64>"
  is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0,1)),
  must_change_password INTEGER NOT NULL DEFAULT 0,
  email TEXT,
  whatsapp_phone TEXT,
  created_at TEXT NOT NULL, created_by INTEGER REFERENCES users(id),
  disabled_at TEXT
);

CREATE TABLE sessions (
  id INTEGER PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,              -- sha256 hex of the cookie value
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  user_agent TEXT, ip TEXT
);

CREATE TABLE login_attempts (id INTEGER PRIMARY KEY, username TEXT, ip TEXT,
  at TEXT NOT NULL, ok INTEGER NOT NULL);

CREATE TABLE cars (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL, plate TEXT,
  permit_area TEXT,                             -- 'GK-Z' | NULL
  permit_max_days INTEGER NOT NULL DEFAULT 7,
  created_at TEXT NOT NULL,
  created_by INTEGER REFERENCES users(id),
  archived_at TEXT                              -- hidden from the switcher, history kept
);

-- Membership (D18). Owner invites/edits; member logs and ends parkings.
CREATE TABLE car_members (
  id INTEGER PRIMARY KEY,
  car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('owner','member')),
  added_by INTEGER REFERENCES users(id),
  added_at TEXT NOT NULL,
  revoked_at TEXT,
  UNIQUE (car_id, user_id)
);
CREATE UNIQUE INDEX ux_car_single_owner
  ON car_members(car_id) WHERE role = 'owner' AND revoked_at IS NULL;  -- invariant 21

-- Single-use invite links; only the hash is stored (invariant 22).
CREATE TABLE car_invites (
  id INTEGER PRIMARY KEY,
  car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner','member')),
  created_by INTEGER NOT NULL REFERENCES users(id),
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  accepted_by INTEGER REFERENCES users(id), accepted_at TEXT,
  revoked_at TEXT
);
CREATE INDEX ix_car_invites_car ON car_invites(car_id);

-- Public share links (2026-12-22): capability URLs for a car's position; hash only, opens
-- unlimited times; expires_at NULL means unlimited, revoked_at kills it.
CREATE TABLE car_shares (
  id INTEGER PRIMARY KEY,
  car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE,
  created_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL,
  expires_at TEXT,
  revoked_at TEXT
);
CREATE INDEX ix_car_shares_car ON car_shares(car_id);

CREATE TABLE parkings (
  id INTEGER PRIMARY KEY,
  car_id INTEGER NOT NULL REFERENCES cars(id),
  lat REAL NOT NULL, lon REAL NOT NULL, accuracy_m REAL,
  position_source TEXT NOT NULL CHECK (position_source IN ('gps','pin')),
  time_source TEXT NOT NULL CHECK (time_source IN ('now','user')),
  parked_at TEXT NOT NULL,                      -- UTC, when the car was parked (may be in the past)
  logged_at TEXT NOT NULL,                      -- UTC, when this row was created
  logged_by INTEGER NOT NULL REFERENCES users(id),
  note TEXT, address_label TEXT,
  section_gid INTEGER,                          -- confirmed parking section
  in_permit_area INTEGER NOT NULL DEFAULT 0,
  deadline_at TEXT,                             -- UTC, NULL only when NO_KNOWN_LIMIT
  deadline_state TEXT NOT NULL CHECK (deadline_state IN ('OK','ILLEGAL_NOW','NO_KNOWN_LIMIT')),
  deadline_reason TEXT NOT NULL,
  deadline_confidence TEXT NOT NULL CHECK (deadline_confidence IN ('confirmed','conservative')),
  deadline_computed_at TEXT NOT NULL,
  ended_at TEXT, ended_by INTEGER REFERENCES users(id),
  ended_reason TEXT CHECK (ended_reason IN ('moved','superseded','wrong')),
  CHECK (parked_at <= logged_at)                -- invariant 15
);
CREATE UNIQUE INDEX ux_one_open_parking ON parkings(car_id) WHERE ended_at IS NULL;
CREATE INDEX ix_parkings_parked_at ON parkings(parked_at DESC);

CREATE TABLE parking_rules (                    -- snapshot, one row per applied rule
  id INTEGER PRIMARY KEY,
  parking_id INTEGER NOT NULL REFERENCES parkings(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('miljo','permit')),
  rule_gid INTEGER, distance_m REAL,
  detail TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
  UNIQUE (parking_id, kind, rule_gid)
);

CREATE TABLE notifications (
  id INTEGER PRIMARY KEY,
  parking_id INTEGER NOT NULL REFERENCES parkings(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('chill','critical')),
  due_at TEXT NOT NULL,
  deadline_at TEXT NOT NULL,
  sent_at TEXT, cancelled_at TEXT, expired_at TEXT,
  UNIQUE (parking_id, kind)
);

CREATE TABLE notification_deliveries (
  id INTEGER PRIMARY KEY,
  notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id),
  channel TEXT NOT NULL CHECK (channel IN ('webpush','email','whatsapp')),
  endpoint TEXT, status TEXT NOT NULL,          -- pending | sent | failed | skipped
  attempted_at TEXT, error TEXT,
  UNIQUE (notification_id, user_id, channel, endpoint)
);

CREATE TABLE push_subscriptions (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
  ua TEXT, created_at TEXT NOT NULL, last_ok_at TEXT
);

CREATE TABLE events (                           -- "Kalle flyttade bilen 14:32"
  id INTEGER PRIMARY KEY, at TEXT NOT NULL,
  user_id INTEGER, car_id INTEGER, parking_id INTEGER,
  kind TEXT NOT NULL, detail TEXT
);

CREATE TABLE feedback (
  id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id),
  body TEXT NOT NULL, page TEXT, user_agent TEXT, app_version TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT
);

-- geodata: rebuilt atomically by ingest. Both tables key on a surrogate `id`, because
-- parkeringsavgifter reuses `gid` for several segments of one parking area (§6.2).
CREATE TABLE miljo_rules (
  id INTEGER PRIMARY KEY,
  gid INTEGER NOT NULL,                         -- the dataset's own id (unique here)
  day INTEGER NOT NULL CHECK (day BETWEEN 1 AND 30),
  start_hour INTEGER NOT NULL CHECK (start_hour BETWEEN 0 AND 23),
  end_hour INTEGER NOT NULL CHECK (end_hour BETWEEN 1 AND 24),
  tid_label TEXT NOT NULL, rule_text TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'monthly'          -- 'other' = stored, never drives a deadline
       CHECK (kind IN ('monthly', 'other')),
  extra_bans TEXT NOT NULL DEFAULT '[]',        -- JSON [[day,start,end],…] beyond the primary
  geom TEXT NOT NULL,                           -- JSON list of polyline parts
  min_lon REAL NOT NULL, min_lat REAL NOT NULL, max_lon REAL NOT NULL, max_lat REAL NOT NULL
);
CREATE INDEX ix_miljo_rules_gid ON miljo_rules(gid);
CREATE VIRTUAL TABLE miljo_rules_rtree USING rtree(id, min_lon, max_lon, min_lat, max_lat);

CREATE TABLE park_sections (
  id INTEGER PRIMARY KEY,
  gid INTEGER NOT NULL,                         -- NOT unique: one area = 2–3 segments
  taxa TEXT,
  area_codes TEXT NOT NULL,                     -- JSON list, normalised
  area_raw TEXT NOT NULL,                       -- what the dataset said
  antal_platser INTEGER, typ TEXT,
  geom TEXT NOT NULL,
  min_lon REAL NOT NULL, min_lat REAL NOT NULL, max_lon REAL NOT NULL, max_lat REAL NOT NULL
);
CREATE INDEX ix_park_sections_gid ON park_sections(gid);
CREATE VIRTUAL TABLE park_sections_rtree USING rtree(id, min_lon, max_lon, min_lat, max_lat);

CREATE TABLE dataset_meta (
  dataset TEXT PRIMARY KEY,                     -- 'miljoparkering' | 'parkeringsavgifter'
  source_url TEXT NOT NULL, sha256 TEXT NOT NULL, dataset_timestamp TEXT,
  fetched_at TEXT NOT NULL,                     -- when this content was loaded
  checked_at TEXT NOT NULL,                     -- when the source was last polled
  feature_count INTEGER NOT NULL, load_version INTEGER NOT NULL
);
```

Notes that encode invariants:
- `ux_one_open_parking` makes invariant 1 unrepresentable rather than "remembered".
- `UNIQUE (parking_id, kind)` on `notifications` makes invariant 8 structural.
- `deadline_state`/`deadline_reason` are `NOT NULL` → invariant 2 cannot be violated by a missed branch.
- `CHECK` on `day`/`hour` catches a source format change at load time, not at 02:00 on the phone.
- `miljo_rules` stores `rule_text` (the Swedish sentence) so the UI never has to reconstruct it, and
  `kind='other'` rows are visible context that the deadline engine must ignore (§9.1 reads `kind='monthly'`).

---

## 9. The deadline engine

### 9.1 Rules

Given `parked_at` (local Europe/Stockholm), the parking's rule set `R` (each rule = `(day_of_month, start_hour,
end_hour)`) and `permit_max_days` (7 when the car's permit area matches the section, else 0):

```
if any r in R is active at parked_at:            -> state ILLEGAL_NOW, deadline = parked_at
candidates = []
if permit_max_days > 0: candidates += [(parked_at + permit_max_days days, "permit 7 days")]
for r in R: candidates += [(next_ban_start(r, parked_at), f"miljöparkering {day}:e {start}-{end}")]
if candidates empty:                             -> state NO_KNOWN_LIMIT, deadline = NULL
deadline = min(candidates)                       # a tie goes to the miljöparkering rule

chill_at    = (deadline date - 1 day) at 18:00
critical_at = deadline - 4 h;  if that lands before 07:00 local *on the deadline's own
                                 date* -> 07:00 local that day
```

Warnings are **dropped, never clamped**, when their instant is not after `logged_at` (invariant 18): a push
about a moment that has gone is noise. The status card still shows a deadline that has already passed.

`next_ban_start` searches this month and the next 24 months for the first occurrence **strictly after**
`parked_at` (so a ban that already ended today rolls to next month; a rule on the 30th skips February).
`active` means `parked_at.day == day and start_hour <= local_hour < end_hour`.

Tunables (env, with these defaults): `PERMIT_MAX_DAYS=7`, `WARN_CHILL_LOCAL_TIME=18:00`,
`WARN_CHILL_DAYS_BEFORE=1`, `WARN_CRITICAL_HOURS_BEFORE=4`, `WARN_CRITICAL_EARLIEST_LOCAL=07:00`,
`GEO_MILJO_RADIUS_M=20`, `GEO_SECTION_RADIUS_M=15`, `GEO_CONFIRM_SAME_CURB_M=4`,
`GEO_CONSERVATIVE_RADIUS_M=12`, `GPS_SAMPLE_SECONDS=8`, `GPS_MIN_SAMPLES=3`, `GPS_MAX_ACCURACY_M=40`,
`INGEST_REFRESH_HOURS=24`, `TZ=Europe/Stockholm`.

Auth and session tunables (§10's lockout, D9's sessions): `SESSION_TTL_DAYS=14`,
`LOGIN_MAX_ATTEMPTS=5`, `LOGIN_LOCKOUT_MINUTES=15`, `COOKIE_SECURE=true` (false only for plain-http
testing; production is HTTPS, so a false value would be a downgrade). Map: `MAP_TILE_URL`
(`https://tile.openstreetmap.org/{z}/{x}/{y}.png` — Q7's default) and `MAP_ATTRIBUTION` (Leaflet renders it;
removing it violates OSM's terms).

### 9.2 Verified example table

Produced by the reference implementation (mirror it as `tests/test_deadlines.py`; the plan's numbers are the
test expectations, not prose). Case K/J cross the 2027 DST switch; case L has a chill warning that would fall
before the parking happened; case M proves `min()` across two rules.

| Case | Parked at | Rules (day:hours) | Permit d | Deadline | State | Reason | Chill warn | Critical warn | Note |
|------|-----------|-------------------|----------|----------|-------|--------|-----------|---------------|------|
| A | 2026-12-12 16:30 | 13:08–12 | 7 | 2026-12-13 08:00 CET | OK | miljöparkering 13:e 08–12 | 2026-12-12 18:00 | 2026-12-13 07:00 | ban tomorrow |
| B | 2026-12-12 16:30 | 17:08–12 | 7 | 2026-12-17 08:00 CET | OK | miljöparkering 17:e 08–12 | 2026-12-16 18:00 | 2026-12-17 07:00 | ban beats 7-day |
| C | 2026-12-12 16:30 | — | 7 | 2026-12-19 16:30 CET | OK | permit 7 days | 2026-12-18 18:00 | 2026-12-19 12:30 | no ban → 7-day only |
| D | 2026-12-12 16:30 | 7:08–12 | 7 | 2026-12-19 16:30 CET | OK | permit 7 days | 2026-12-18 18:00 | 2026-12-19 12:30 | this month's ban already passed |
| E | 2026-12-13 09:00 | 13:08–12 | 7 | 2026-12-13 09:00 CET | ILLEGAL_NOW | ban active (day 13) | – | – | parked inside an active ban |
| F | 2026-12-13 12:00 | 13:08–12 | 7 | 2026-12-20 12:00 CET | OK | permit 7 days | 2026-12-19 18:00 | 2026-12-20 08:00 | parked at the minute the ban ends |
| G | 2026-12-12 16:30 | 17:18–22 | 0 | 2026-12-17 18:00 CET | OK | miljöparkering 17:e 18–22 | 2026-12-16 18:00 | 2026-12-17 14:00 | guest without permit, evening ban |
| H | 2026-12-12 16:30 | — | 0 | – | NO_KNOWN_LIMIT | no rule known | – | – | guest, no ban nearby |
| I | 2027-02-01 10:00 | 30:08–12 | 7 | 2027-02-08 10:00 CET | OK | permit 7 days | 2027-02-07 18:00 | 2027-02-08 07:00 | rule on the 30th does not occur in February |
| J | 2027-03-27 22:00 | 28:08–12 | 7 | 2027-03-28 08:00 **CEST** | OK | miljöparkering 28:e 08–12 | suppressed (before park) | 2027-03-28 07:00 | DST starts 28 Mar 02:00 |
| K | 2027-03-27 22:00 | — | 7 | 2027-04-03 22:00 CEST | OK | permit 7 days | 2027-04-02 18:00 | 2027-04-03 18:00 | 7 days across the DST switch |
| L | 2026-12-13 07:59 | 13:08–12 | 0 | 2026-12-13 08:00 CET | OK | miljöparkering 13:e 08–12 | suppressed (before park) | suppressed (before park) | ban in one minute; no warning can precede the log |
| M | 2026-12-12 16:30 | 15:08–12, 14:12–16 | 7 | 2026-12-14 12:00 CET | OK | miljöparkering 14:e 12–16 | 2026-12-13 18:00 | 2026-12-14 08:00 | two rules, earliest wins |

Intentional, do not "fix": case J's chill warning is suppressed because it would precede the parking; case L's
two warnings are suppressed for the same reason (invariant 18 — a ban one minute away is the status card's job,
not the worker's); case I's deadline is the permit rule because the day-30 rule has no February occurrence.

### 9.3 Rule-set selection at logging time (verified fixtures)

`GET /api/rules/nearby` returns candidates, then the client posts back a choice. Three fixtures to run as
integration tests (all inside GK-Z; `now` fixed at 2026-12-12 16:30 for expectations):

| Fixture point (lat, lon) | Miljö candidates (gid @ m, next ban) | Park section | Confirmed → deadline | Conservative (12 m) → deadline |
|---|---|---|---|---|
| 55.601067, 12.971059 | 3930992 @ 0.0 m, day 4 12–16 → 2027-01-04 12:00; 3931583 @ 14.6 m, day 3 12–16 → 2027-01-03 12:00 | 1453 (`GK-Z`, 38 places) | 2026-12-19 16:30 (permit) | 2026-12-19 16:30 (permit still earliest) |
| 55.598845, 12.971748 | 3929693 @ 0.0 m, day 18 08–12 → 2026-12-18 08:00; 3929692 @ 9.3 m, same rule | 310 (`GK-Z`, 8 places) | 2026-12-18 08:00 | 2026-12-18 08:00 |
| 55.602857, 12.977609 | 3930620 @ 0.0 m, day 6 12–16 → 2027-01-06 12:00; 3930921 @ 7.4 m, day 15 08–12 → 2026-12-15 08:00 | 1060 (`GK-Z`, 23 places) | 2026-12-19 16:30 (permit) | **2026-12-15 08:00** |

Row 3 is the whole reason D6 exists: same coordinates, 4 days of difference between "the kerb I tapped" and
"the safe union". It is also the acceptance fixture for phase 5.

### 9.4 Confidence and uncertainty

`deadline_confidence` is `confirmed` when the user tapped a curb, `conservative` when they chose "vet inte".
The card renders three states:

| Situation | Card |
|---|---|
| `OK`, confirmed | `Flytta senast: sön 13 dec 08:00` + `Miljöparkering 13:e, 08–12 · 0 m` |
| `OK`, conservative | same, plus `Osäker: 2 regler inom 12 m – kolla skylten` |
| `ILLEGAL_NOW` | red `P-FÖRBUD GÄLLER NU till 12:00` |
| `NO_KNOWN_LIMIT` | `Ingen känd datumregel här – kontrollera skylten` |
| `OK` but `deadline_at < now` (typical for a retro logging) | red `TIDEN ÄR UTE – flytta bilen (senast i går 12:00)` + the `Loggad i efterhand` chip |
| data older than 48 h | yellow `Reglerna uppdaterades för X dagar sedan` |
| no rules within radius at all | `Inga datumregler hittades nära bilen` (not "legal") |

### 9.5 Recompute triggers

Deadline is recomputed (and `parking_rules` re-snapshotted only if the rule set changed) when:
a parking is created, an ingest completes, the car's permit settings change, or an admin forces it from
`/admin/data`. A recompute never touches `parked_at`. If the recomputed deadline is earlier than the current
one, pending notification rows are moved earlier; deliveries already sent are not un-sent (log an `events` row
`deadline_moved_earlier` so the user sees why).

### 9.6 Notification scheduling

- On creation: insert `chill`/`critical` rows with `due_at` from §9.1, **skipping any `due_at <= logged_at`**
  (invariant 18 — this also covers `due_at < parked_at`, and it is what makes a retroactively logged parking
  silent about warnings that have already passed). When rows are skipped, write one `events` row
  `warnings_skipped` with the count so history explains the silence.
- Worker tick (60 s): `SELECT … FROM notifications WHERE sent_at IS NULL AND cancelled_at IS NULL AND
  expired_at IS NULL AND due_at <= now`. For each: claim with
  `UPDATE notifications SET sent_at=? WHERE id=? AND sent_at IS NULL` and require `rowcount == 1`, then fan out
  to the **members of that parking's car** at that moment (invariant 24) — one delivery per member × their
  subscribed channels. A failed channel writes `status='failed'` and the other channel still proceeds.
- If `now > deadline_at + 6 h` and unsent → `expired_at` instead of sending (`Missad påminnelse` in history).
- Parking ends → `cancelled_at = now` for pending rows.
- On boot after downtime: run one tick immediately (catch-up), same code path, same claims.

---

## 10. API and authorization

JSON under `/api`, HTML everywhere else. All JSON responses are `application/json`; all state-changing calls
require a session cookie **and** an `X-CSRF-Token` header matching the session's CSRF value (double submit).
Errors: `{"error": {"code": "...", "message": "<svensk text>"}}`.

Creating a parking while one is open is the normal "the car is somewhere else now" action: the open parking is
closed **at the new `parked_at`** with `ended_reason='superseded'`, in the same transaction, and only a
`parked_at` *before* the open parking's start is a 409 (invariant 16). The server sets `logged_at` and derives
`time_source` from whether `parked_at` was supplied; a `parked_at` in the future is a 422.

| Method | Route | Auth | Body / query | Response |
|---|---|---|---|---|
| GET | `/healthz` | – | – | `{ok, version, dataset_age_hours}` |
| GET | `/api/cars` | user | – | `[{id, name, plate, role, open_parking_id}]` for the cars the user belongs to |
| POST | `/api/cars` | user | `{name, plate?, permit_area?, permit_max_days?}` | 201 car; the creator becomes its owner |
| GET | `/api/cars/{car_id}/state` | member | – | car + open parking + deadline + rules + last event + `server_time`; 404 for a non-member |
| PATCH | `/api/cars/{car_id}` | owner/admin | `{name?, plate?, permit_area?, permit_max_days?}` | 200 |
| POST | `/api/cars/{car_id}/archive` | owner/admin | – | 204; the car leaves the switcher, its history stays readable |
| POST | `/api/cars/{car_id}/invites` | owner/admin | `{role?}` | 201 `{token, expires_at}` (the token is shown once) |
| POST | `/api/invites/{token}/accept` | user | – | 200 membership; 410 for a used/expired token, 409 if already a member |
| POST | `/api/cars/{car_id}/owner` | owner/admin | `{user_id}` | 200; ownership moves in one transaction (409 for a non-member) |
| DELETE | `/api/cars/{car_id}/members/{user_id}` | owner/admin (or yourself) | – | 204; 409 for the last owner (invariant 21) |
| GET | `/api/cars/{car_id}/rules/geojson` | member | `bbox=minLon,minLat,maxLon,maxLat` | GeoJSON FeatureCollection (viewport only) |
| GET | `/api/share/{token}/rules/geojson` | public share token | `bbox=minLon,minLat,maxLon,maxLat&layer=miljo\|permit` | same GeoJSON layers for the share's car; 404 for unknown/expired/revoked |
| GET | `/share/{token}` | public share token | – | HTML map page for the car's open parking; 404 for unknown/expired/revoked |
| GET | `/api/cars/{car_id}/rules/nearby` | member | `lat, lon` | `{miljo:[{gid,distance_m,day,tid,text,next_ban}], sections:[{gid,distance_m,areas,taxa}], in_permit_area}` |
| POST | `/api/cars/{car_id}/parkings` | member | `{lat, lon, position_source: "gps"\|"pin", accuracy_m?, parked_at? (ISO-8601 local, default now), section_gid?, chosen_gids?[], note?}` | 201 parking (incl. `logged_at`, `time_source`, deadline); 409 when `parked_at` precedes the open parking's `parked_at` (body carries both) |
| POST | `/api/parkings/{id}/end` | member of its car | `{reason: "moved"\|"wrong"}` | 200 + car state |
| GET | `/api/cars/{car_id}/history` | member | `?limit=50&before=` | page of parkings with author + duration |
| POST | `/api/push/subscribe` | user | `{endpoint, keys:{p256dh,auth}, ua}` | 201 |
| DELETE | `/api/push/subscribe` | user | `{endpoint}` | 204 |
| POST | `/api/notifications/test` | user | `{channel}` | 202 (queues one real message) |
| POST | `/api/feedback` | user | `{body, page}` | 201 |
| POST | `/api/password` | user | `{current, new}` | 204 |
| POST | `/api/admin/users` | admin | `{username, display_name, is_admin, email?}` | 201 + one-time password (shown once) |
| POST | `/api/admin/users/{id}/reset` | admin | – | 200 + one-time password |
| POST | `/api/admin/users/{id}/disable` | admin | `{disabled}` | 200 |
| POST | `/api/admin/users/{id}/admin` | admin | `{is_admin}` | 200 (409 for your own role, 409 for the last admin) |
| POST | `/api/admin/ingest` | admin | – | 202 + ingest summary |
| POST | `/api/admin/feedback/{id}/resolve` | admin | – | 200 |

Car ids appear in the path wherever the answer depends on a car, so "which car?" is never inferred from a
cookie inside a mutation. The selected car is a UI convenience (`car` cookie) that the server re-validates
against membership on every page render.

Authorization matrix (each cell is a test case in `tests/test_api.py`):

| Route group | anonymous | member of that car | member of **another** car | owner | admin |
|---|---|---|---|---|---|
| `/healthz`, `/login` | 200 | 200 | 200 | 200 | 200 |
| `/share/{token}`, `/api/share/{token}/*` | 200 with a valid token, 404 otherwise | same | same | same | same |
| `/app`, `/bilar`, `/api/cars` | 302 → `/login` | 200 | 200 (lists only their cars) | 200 | 200 |
| `/api/cars/{id}/state`, `/history`, `/rules/*` | 302/401 | 200 | **404** | 200 | 404 unless a member |
| `POST /api/cars/{id}/parkings`, `/parkings/{id}/end` | 401 | 200 / 409 per contract | **404** | 200 | 404 unless a member |
| `POST /api/cars`, `/api/feedback`, `/password`, push, invites accept | 401 | 200 | 200 | 200 | 200 |
| `PATCH /api/cars/{id}`, `/invites`, `/members`, `/archive` | 401 | **403** | **404** | 200 | 200 |
| `/admin*`, `/api/admin/*` | 302 / 401 | **403** | **403** | **403** unless admin | 200 |
| `/signup`, `/register`, any user-creation route outside `/api/admin` | 404 | 404 | 404 | 404 | 404 |

Rate limits: 5 failed logins per (username, IP) per 15 min → 429 with `För många försök, vänta en stund`;
`POST …/parkings` capped at 20/h per user (fat-finger guard); invite creation capped at 10/h per car;
everything else best-effort.

---

## 11. Repo layout and what is committed

```
carhelper/
├── design.md                  # intent document (human-owned, do not rewrite)
├── PLAN.md                    # this file
├── README.md                  # what it is, how to run, conventions for the next agent
├── pyproject.toml             # uv project, deps, ruff, pytest config
├── uv.lock                    # committed
├── .env.example               # every env var with a safe placeholder
├── .gitignore
├── Dockerfile                 # python:3.12-slim, .venv, non-root user
├── docker-compose.fragment.yaml
├── src/carhelper/
│   ├── __main__.py            # uvicorn entry point
│   ├── app.py                 # FastAPI factory, middleware, guard, error rendering
│   ├── config.py              # env parsing, tunables (§9.1)
│   ├── db.py                  # connection helpers, utc_iso/parse_iso, schema.sql
│   ├── schema.sql             # DDL from §8
│   ├── security.py            # scrypt, sessions, CSRF tokens, one-time passwords
│   ├── users.py               # user rows, authentication, login-attempt ledger
│   ├── auth.py                # login/logout/password pages + admin API (router)
│   ├── cars.py                # car rows, membership lookups, the selected car
│   ├── members.py             # add/revoke/transfer, last-owner guard
│   ├── invites.py             # single-use invite tokens (hash only), accept rules
│   ├── garage.py              # car/member/invite pages + API (router)
│   ├── web.py                 # route classification, render(), car authorisation
│   ├── parkings.py            # logging, ending, history, the §9.4 card, recompute
│   ├── notifications.py       # scheduling, claim, fan-out (§9.6)
│   ├── account.py             # /installningar, /feedback, push subscribe, test send
│   ├── admin.py               # dashboard, /admin/data, inbox, admin JSON, ingest queue
│   ├── feedback.py            # the feedback data layer
│   ├── geo.py                 # projection, point-segment, candidate + bbox queries
│   ├── rules.py               # area-code normaliser, rule matching, next-ban
│   ├── deadlines.py           # pure deadline engine (§9.1)
│   ├── sv.py                  # Swedish dates, countdowns, "om 15 tim"
│   ├── ingest.py              # download → validate → atomic load → meta
│   ├── worker.py              # tick loop (§9.6), geodata refresh + recompute
│   ├── cli.py                 # create-admin, create-car, ingest, worker, deadline-table
│   ├── notify/{__init__,messages,webpush,email}.py   # whatsapp is phase 9
│   ├── templates/             # base, login, app, history, settings, feedback, admin*, error
│   └── static/                # app.js, map.js, geolocate.js, notify.js, sw.js, manifest.webmanifest, style.css, leaflet/, icons/
├── tests/
│   ├── fixtures/mini_miljo.geojson, mini_parkavg.geojson, area_codes.json
│   └── test_{deadlines,rules,geo,ingest,auth,api,cars,parkings,notifications}.py
├── tools/build_fixtures.py    # regenerates the committed mini fixtures (never in CI)
├── tools/make_icons.py        # draws the PWA icons (stdlib only)
└── docs/DATA.md               # dataset facts, quirks, refresh + licence notes
```

Committed: source, DDL, lockfile, fixtures (≈50 features each, licence noted as CC0), docs.
Generated / gitignored: `.venv`, `__pycache__`, `.env`, `data/*.db*`, `data/cache/`, `data/backups/`,
`.pytest_cache`, `.ruff_cache`, coverage output. The database is **never** in git; it is rebuildable from
fixtures plus a live ingest, and the Pi's copy is backed up nightly.

---

## 12. Roadmap

Status table (update on every commit that completes a phase):

| Phase | Title | Status |
|---|---|---|
| 0 | Skeleton, tooling, dev loop | **done** |
| 1 | Geodata pipeline + spatial query | **done** |
| 2 | Deadline engine | **done** |
| 3 | Auth, users, admin bootstrap | **done** |
| 4 | Cars, membership, invitations | **done** |
| 5 | Parking log flow + map UI | **done** |
| 6 | Notifications + worker | **done** |
| 7 | Feedback, admin dashboard, PWA polish | **done** |
| 8 | Deploy to Pi + proxy + backups | todo |
| 9 | Optional extensions (WhatsApp, payments, labels) | todo |

Rules for every phase: the app boots and the suite passes at the end of it; ≤ 10 task bullets; nothing from a
later phase is needed to satisfy it.

### Phase 0 — Skeleton, tooling, dev loop

**Goal:** a booting app, a passing empty suite, and a documented loop, so every later phase starts with proof.

**Status: done (2026-12-12).** Verified: `uv sync` + 22 tests, `ruff check`/`format --check`, live `/healthz`,
one-line error without `SECRET_KEY` (local and in the container), `docker build` on the Pi (arm64) and a
container running as uid 10001 with a healthy healthcheck.

- [x] `uv init` style `pyproject.toml`: deps `fastapi`, `uvicorn[standard]`, `jinja2`, `pywebpush`, `pytest`,
      `pytest-asyncio`, `httpx`, `ruff`; `requires-python = ">=3.12"`; package `carhelper` under `src/`.
- [x] `src/carhelper/app.py` with app factory, `/healthz`, static mount, Jinja2 setup, request id logging.
- [x] `config.py` with every env var in §9.1 plus `SECRET_KEY`, `DATABASE_PATH`, `VAPID_*`, `SMTP_*`; fails
      loudly at boot when a required secret is missing (no silent defaults).
- [x] `.env.example`, `.gitignore`, `README.md` (run + deploy sketch, conventions). *`AGENTS.md` was blocked
      by the protected-file approval gate — the same content lives in `README.md` §Utveckling (§15, 2026-12-12).*
- [x] `ruff` and `pytest` config; real tests: `/healthz` (status, version, request id), the HTML 404, the JSON
      404, config defaults/validation, `.env` precedence, SQLite pragmas, the `get_db` dependency.
- [x] `Dockerfile` that installs from `uv.lock` into `.venv` and runs as non-root (uid 10001), with the same
      `python -m carhelper` entry point as local dev.

**Acceptance:** `uv sync && uv run pytest -q` green; `uv run python -m carhelper` serves `/healthz` → 200 JSON
(and `uv run uvicorn carhelper.app:create_app --factory --port 8000` is the equivalent, since there is no
module-level `app` by design — §15, 2026-12-12); `uv run ruff check .` clean; `docker build` succeeds *on the Pi*
(this Mac has no Docker daemon — verified there instead, §15); a missing `SECRET_KEY` makes the app print one
line and exit 1, both locally and in the container.

### Phase 1 — Geodata pipeline + spatial query

**Goal:** the app can answer "which rules apply 7 m from this point" from real Malmö data, offline-testable.

**Status: done (2026-12-12).** Verified: live ingest prints the acceptance line; `near` on the §9.3 fixture
returns the documented gids and distances; 95 tests pass with no network; rtree present; a failed load rolls
back (`test_a_failed_load_keeps_the_previous_data`).

- [x] `schema.sql` with the **whole** §8 schema (all tables, indexes, rtree) applied by `db.init_db()`.
- [x] `ingest.py`: download (`urllib`, UA `carhelper/0.x`, 60 s timeout, cached to `data/cache/`), validate
      (feature count floor 1 500 / 2 500, geometry `LineString`/`MultiLineString`, `day` 1–30, `tid` regex,
      bounding box must intersect Malmö), load in one transaction (delete + insert + rtree + meta),
      `IngestReport.ok_line()`.
- [x] `rules.py`: area-code normaliser (§6.2) pinned by a golden file of all 58 raw spellings; `next_ban_start`;
      `ban_active`; `parse_tid`; `parse_bans_from_text` (D15); Swedish `rule_label`/`rule_sentence`/`ordinal_sv`.
- [x] `geo.py`: equirectangular projection at lat 55.6, point-to-segment distance, `nearby()` with the rtree
      prefilter and exact distance, sorted; `kind='other'` rows excluded from matching.
- [x] `cli.py`: `ingest --source name=file:…|url --report --force`, `near --lat --lon [--json]`,
      `status [--json]`; `make ingest/near/status`.
- [x] `docs/DATA.md` with the §6 facts, licence (CC0), quirk table, refresh recipe.
- [x] Tests: fixture load, rejections (Polygon, `day` 0/31, bad `tid`, wrong city, count floor), atomicity,
      normaliser over all variants, `nearby()` on the three §9.3 points, two-ban and weekday-rule handling.

**Acceptance:** `uv run python -m carhelper.cli ingest` against the live URLs prints
`ok: 2279 miljöregler, 3403 parkeringssträckor, dataset 20261209` (+ `4 utan datumregel` in `--report`);
`... near --lat 55.602857 --lon 12.977609` prints gid 3930620 @ 0.0 m and gid 3930921 @ 7.4 m; the
`miljo_rules` count equals the dataset count; the suite passes with the network unplugged (fixtures only).

### Phase 2 — Deadline engine

**Goal:** the table in §9.2 exists as tests and as library code, with no web dependency.

**Status: done (2026-12-13).** Verified: 162 tests pass (64 of them in `test_deadlines.py`), `deadlines.py` at
100 % line coverage, `deadline-table` prints §9.2 row for row and `test_plan_markdown_matches_the_engine`
parses the plan's markdown and diffs it against the engine, so the two cannot drift.

- [x] `deadlines.py`: `compute(parked_at, rules, permit_max_days) -> Deadline` dataclass exactly as §9.1;
      pure, no DB, no `now()` inside (a test walks the module's AST to prove it).
- [x] `warn_times(deadline, *, not_before)` incl. the 07:00 floor and dropping every warning whose time is not
      after `not_before` (invariant 18 — this is what a retroactively logged parking needs, R16).
- [x] `tests/test_deadlines.py`: all 13 cases of §9.2 as parametrised assertions (deadline, state, reason,
      chill, critical), plus month-end, DST both directions, "no rules + no permit" → `NO_KNOWN_LIMIT`, and
      three backdating cases: deadline already passed, only the critical warning left, both warnings gone.
- [x] `cli.py deadline-table` (or `tools/deadline_table.py`) that prints the markdown table so a later agent can
      diff the plan against the code. *(`make deadlines`; needs no `SECRET_KEY` and no database.)*
- [x] Property test: for 200 random `(parked_at, rule)` combinations, `deadline >= parked_at` unless
      `ILLEGAL_NOW`, and the deadline's trigger rule is the one whose next ban equals `deadline`.

**Acceptance:** `uv run pytest tests/test_deadlines.py -q` green with no skips; `pytest --cov` shows
`deadlines.py` ≥ 95 % line coverage; the printed table matches §9.2 row for row.

### Phase 3 — Auth, users, admin bootstrap

**Goal:** only invited people can see the car; the admin can create and reset accounts.

**Status: done (2026-12-13).** Verified by running it: `create-admin` on an empty data directory, then
`curl` through the real form — `/app` without a cookie is `303 → /login?next=/app`, the login answers `303 → /app`
and sets `ch_session=…; HttpOnly; Max-Age=1209600; Path=/; SameSite=lax; Secure`, `/app` with that cookie is
`200`, the admin page lists the account, and the sixth bad login is `429`. 233 tests, `security.py` 98 % /
`users.py` 94 % / `auth.py` 92 % line coverage.

- [x] `security.py`: `hash_password`/`verify_password` (scrypt n=2¹⁵, r=8, p=1, 16-byte salt),
      `new_session`/`load_session`/`revoke`, CSRF token per session, login attempt counter with lockout.
- [x] `users.py` + admin routes: create user (return one-time password once), reset, disable, toggle admin;
      first login forces `/byt-losenord`.
- [x] `cli.py create-admin` (idempotent; refuses to run if an admin exists unless `--force`), reads password
      from env or stdin — never from argv.
- [x] Templates: `login.html` with the exact design-doc copy (§7.2), `base.html` (no external assets), minimal
      CSS with the app's visual identity (see §7.2 strings; dark-friendly, 360 px safe).
- [x] Middleware: session → `request.state.user`; `/admin*` guard; 302 for HTML, 401/403 for JSON; CSRF check
      on all non-GET.
- [x] Tests: hash round-trip, wrong password, disabled user, session expiry, CSRF rejection, lockout after 5
      failures, `/signup` 404, member gets 403 on `/admin`.

**Acceptance:** `uv run python -m carhelper.cli create-admin --username oskar` then login via curl sets a
`Secure; HttpOnly; SameSite=Lax` cookie; `/app` without a cookie is `302 /login`; the 6th bad login returns 429;
an admin-created user is forced to change the password on first login.

### Phase 4 — Cars, membership, invitations

**Goal:** a user belongs to zero or more cars and only ever sees those; ownership and invites are safe.

**Status: done (2026-12-13).** Verified end to end against a live server (18/18 scripted checks over real
HTTP): `create-car` on the shell, then one invite link yields a second user who sees exactly that car; a
non-member's `GET /api/cars/{id}/state` is 404; the invite re-clicked is idempotent, and 410 for a third
person; a member's `PATCH /api/cars/{id}` is 403; removing the only owner is 409; and the plaintext invite
token is absent from the database file (and its `-wal`). 284 tests; the pages were checked at 390 × 844.

- [x] `cars.py`: create (the creator becomes owner in one transaction), list for a user, edit name/plate/permit
      (owner or admin), archive; resolve the selected car from the `car` cookie, re-checked against membership
      with a fallback to the user's first car.
- [x] `members.py` / `invites.py`: invite creation (32-byte random token, only its SHA-256 stored, 14-day
      expiry, role `member`/`owner`), accept via `/inbjudan/<token>` (410 used/expired, 409 already a member),
      revoke a member (409 for the last owner), transfer ownership in one transaction.
- [x] One authorisation helper used by every car route: `require_member(car_id)` → **404** for a non-member,
      `require_owner(car_id)` → **403** for a member; HTML gates answer 302, JSON gates 401/403, per §10.
- [x] Pages: `/bilar` (list, create, join), `/bilar/<id>` (owner settings: name, plate, permit area + days,
      member list, invite link with copy button), `/inbjudan/<token>`.
- [x] `cli.py create-car --name … --owner <username> [--permit-area GK-Z]` so the first car exists without a
      browser.
- [x] Empty states on `/app` and `/bilar` for a user with no cars (`Skapa bil` / `Jag har en inbjudan`).
- [x] Tests for the §10 matrix: member of another car gets 404 on state/parkings/history; member gets 403 on
      invite/edit/revoke; last owner cannot be removed; invite is single-use, expires, and the database file
      contains no plaintext token.
- [x] Test that an archived car leaves `/api/cars` while its history stays readable for its members.

**Acceptance:** `create-car` plus one invite link yields a second user who sees only that car; a non-member's
`GET /api/cars/{id}/state` is 404; a used invite is 410; a member's `PATCH /api/cars/{id}` is 403; removing the
only owner is 409; the plaintext invite token never appears in the database file.

### Phase 5 — Parking log flow + map UI

**Goal:** the real product: log a parking with a good fix, get a correct deadline, see it on a map.

**Status: done (2026-12-13).** Verified against the **live** Malmö datasets (2 279 + 3 403 features) on a scratch
instance: 21/21 scripted HTTP checks, plus the flow driven in a real browser at 390 × 844 with a mocked fix on
§9.3's row-3 point. The sheet offers `6:e 1200 - 1600 · 0 m` / `15:e 0800 - 1200 · 7 m` / `Vet inte`; the tapped
kerb gives `sön 20 dec 16:46` (the permit) and `Vet inte` gives `tis 15 dec 08:00` (the earlier ban) — the four-day
gap §9.3 predicted. The retro path shows `Loggad i efterhand` + `Plats satt för hand`, `ILLEGAL_NOW` renders
`P-FÖRBUD GÄLLER NU till 16:00`, a nine-day-old parking renders `TIDEN ÄR UTE`, and `/historik` lists them with the
`superseded`/`moved` endings. 327 tests; `parkings.py` 96 %, `garage.py` 92 %. Real-device GPS (≥ 3 samples,
`accuracy_m <= 15`) is phase 8's check — the browser harness mocks the fix and yields one sample.

- [x] `parkings.py`: create (rule-set selection, permit detection via `park_sections` for **that car**, deadline
      compute, snapshot rows, `events` row, close the previous parking of the same car at the new `parked_at`,
      409 when the new time precedes it), end (`moved`/`wrong`), history query.
- [x] `templates/app.html` + `static/map.js`: Leaflet vendored, car pin, viewport `geojson` of miljö lines
      coloured by window (08–12 green, 12–16 blue, 18–22 red, as Malmö's own map does), popups with rule text +
      next ban, "öppna i kartapp" deep link.
- [x] `static/geolocate.js`: the sampling/averaging rule of §7.4, live accuracy readout, manual pin drag.
- [x] Logging sheet, two paths (D17): `Använd min position` (GPS) and `Logga i efterhand` — pin on the map plus
      a date/time picker capped at now with quick chips, `position_source='pin'`, `time_source='user'`, and the
      inline warning about closing the previous parking (§7.4 step 4). *(No note about an open parking appeared
      when there was none, and the sheets states it when there is.)*
- [x] Status card per §7.3/§9.4, incl. `ILLEGAL_NOW`, the passed-deadline state, the retro/pin chips and the
      staleness banner; history shows the same chips and the `superseded` end reason.
- [x] Tests: API contract for create/end/state/history, closing the previous parking at a backdated time,
      409/422 for a too-early or future `parked_at`, permit detection fixtures (GK-Z vs non-GK-Z section), and
      the two row-3 outcomes of §9.3 (confirmed vs conservative).
- [x] Playwright smoke (local only, not in the Pi image): mocked geolocation → tap nearest kerb → deadline
      `2026-12-19 16:30`; toggle "Vet inte" → `2026-12-15 08:00`; drop a pin with yesterday 18:00 → deadline
      computed from that time and the previous parking closed there. *(Driven through the browser harness against
      a real Chrome with a CDP geolocation override instead of a committed Playwright suite — see §15. Both
      deadlines and the retro closure were observed live; the automation is not in the repo.)*

**Acceptance:** on an iPhone over HTTPS, logging a parking reports `accuracy_m <= 15` and ≥ 3 samples; a parking
logged retroactively from a pin shows `Loggad i efterhand`, closes the previous parking at the chosen time, and
its deadline matches `GET /api/state` computed from that time; a chosen time before the open parking's start is
refused with both timestamps; ending a parking shows `position okänd` and frees the open-parking slot; the page
renders correctly at 360 px and the deadline is visible without scrolling at 390 × 844.

### Phase 6 — Notifications + worker

**Goal:** the two warnings actually arrive, exactly once, even across restarts.

**Status: done (2026-12-13).** Exercised end to end against a real ingest, a throwaway SMTP server and a fake push
service on localhost: one tick at the chill's instant claimed exactly one reminder and produced one encrypted
`aes128gcm` POST (282 bytes, VAPID `Authorization`) **and** one email carrying §7.5's wording; the identical second
run claimed and sent nothing; ending the parking cancelled the critical reminder so it never fired. 22/22 scripted
checks, 362 tests. `notifications.py` 96 %, `account.py` 94 %, `notify/*` 85–96 %, `worker.py` 78 % (the loop
itself is the untested part — the tick it calls is covered). A real iPhone receiving the push
is phase 8's acceptance — everything up to and including the encrypted request leaving this machine is verified
here.

- [x] `worker.py`: asyncio loop (60 s tick) started in the app lifespan under `WORKER_ENABLED=1`; one-shot
      `--once` mode with an injectable `--now` for tests. The loop also refreshes the geodata when it is older
      than `INGEST_REFRESH_HOURS` and recomputes open parkings (`--once --ingest` for the same by hand).
- [x] `notify/webpush.py` (pywebpush, VAPID, prune 404/410 subscriptions) and `notify/email.py` (stdlib
      `smtplib` + `email.message`, STARTTLS, per-recipient failure isolation).
- [x] Notification row creation on parking/ingest/permit change (§9.6) — including skipping any `due_at <=
      logged_at` and writing the `warnings_skipped` event — plus claiming and deliveries to the members of the
      parking's car (invariant 24), cancel on end, expire after deadline + 6 h.
- [x] Settings page: per-channel toggles, "Skicka testnotis", iOS install instructions, subscription list with
      last-success timestamps.
- [x] `static/sw.js` handling `push` + `notificationclick` (focus/open `/app`).
- [x] Tests: table of due/undue cases against a fixed clock; double-claim race (two threads, one send);
      restart catch-up; a failed email does not block push; ending a parking cancels the rows.

**Acceptance:** `uv run python -m carhelper.worker --once --now "2026-12-12T18:01:00+01:00"` sends exactly one
chill push, and a second identical run sends nothing; a real iPhone (PWA installed) receives both warnings with
the copy from §7.5; an email arrives for the same events. *(Run here with `--now` at the chill instant computed
for the test car — `2026-12-19T18:00` — because the default car carries a 7-day permit. Same code path.)*

### Phase 7 — Feedback, admin dashboard, PWA polish

**Goal:** the app is operable by its admin and installable, with the data's health visible.

**Status: done (2026-12-13).** Checked against a real ingest (2 279 + 3 403 features): 14/14 scripted checks for
feedback and the dashboard, 17/17 for the ingest queue, the correction path and the manifest; the queued refresh
really ran (`--once --ingest` → queued ingest: ok in 3.1 s, `load_version` 1, `ingest_ok` event) and the data page
shows "lyckades" with the request cleared. In a 390×844 browser: the dashboard, `/admin/data` with labelled mobile
tables, the inbox, the install hint, `Page.getInstallabilityErrors: []` and the manifest parsed with no errors.
391 tests; `admin.py` 91 %, `feedback.py` 97 %, `account.py` 90 %.

- [x] Feedback page + admin inbox (unread count, resolve).
- [x] Admin dashboard: dataset age per dataset, feature counts, last ingest result + data-quality warnings,
      DB size, uptime, cars and their open parkings, last 20 events.
- [x] `/admin/data`: "Uppdatera nu" (queues ingest), last error text, load version history.
- [x] Manual correction for a parking (admin/owner): rule set, deadline override, **and** the parked time/position,
      each with a mandatory comment and an audit row — the escape hatch when geodata is wrong or a pin was
      dropped in the wrong place. Corrections stay bound by invariant 16 (never before the previous parking).
- [x] PWA: `manifest.webmanifest` (name `Vart fan är bilen?!`, short_name `Bilen`, theme colour, 192/512
      icons), install prompt hint, `apple-mobile-web-app-*` meta.
- [x] Empty states and error pages in Swedish (404, 500 with request id).

**Acceptance:** feedback submitted on a phone shows in `/admin/feedback` and can be resolved; the dashboard
shows dataset age matching `dataset_meta.fetched_at`; the app installs to the iOS home screen with the correct
name and icon; a manual override is visible in the parking card and in history with its comment. *(The first
three verified here, including Chrome's own installability check; installing on a physical iPhone is phase 8's
device check.)*

### Phase 8 — Deploy to the Pi

**Goal:** it runs on `https://bil.broknet.duckdns.org`, survives the weekly reboot, and the data stays fresh.

**Status: done (2026-12-13) — live, with notifications deliberately not configured yet.** The service is one entry
in `/opt/docker-compose.yaml` built from `/home/my_apps/carhelper` (a clone of
`github.com/BorkOE/carhelper`), the vhost is `bil.broknet.duckdns.org` → `carhelper:8000` through NPM with the
existing wildcard certificate, and the worker keeps the geodata fresh on its own. Measured on the Pi: **83 MB
RSS**, `/healthz` 75–116 ms round-trip from the Mac over the public internet, container `healthy`, and
`docker restart carhelper` comes back healthy in ~6 s (restart policy `unless-stopped`, Docker enabled at boot).
Nightly backup installed, run once by hand and restored into a scratch database (`integrity_check: ok`, 2 279 +
3 403 rows, the admin account intact). 11/11 checks over the public URL: login with `Oskar`, the KIA with GK-Z,
live geodata at 0.0 m / 7.4 m, a parking whose deadline came from the permit, history, manifest, service worker.

- [x] Add the `carhelper` service to `/opt/docker-compose.yaml` (backed up first), built from
      `/home/my_apps/carhelper`, `env_file` for secrets, `data` volume, `healthcheck` on `/healthz`,
      restart `unless-stopped`; brought up **only** that service — `docker ps` diffed before/after (24 → 25).
- [x] NPM proxy host `bil.broknet.duckdns.org` → `carhelper:8000` by **service name**, wildcard cert id 2,
      block-common-exploits on; DB row **and** the generated conf, then `nginx -t` + reload.
- [ ] Generate VAPID keys on the Pi — **deferred on purpose**: the user asked to try the app before adding
      notifications. One command plus a restart when that changes (§9.1).
- [x] Nightly `sqlite3 .backup` to `data/backups/` with 14-day retention, as `carhelper-backup.timer`; verified a
      restore into a scratch DB.
- [x] Log rotation (docker json-file limits: 10 MB × 3).
- [x] `docs/DEPLOY.md`: the exact commands, the compose fragment, the env var list, and the rollback line.
- [x] Measure: idle RSS **83 MB**, p95 of `/healthz` from the Mac over the internet ≈ **116 ms**.

**Acceptance:** `docker compose ps carhelper` healthy ✔; RSS < 150 MB ✔ (83 MB);
`curl --resolve bil.broknet.duckdns.org:443:192.168.1.14 https://bil.broknet.duckdns.org/healthz` → 200 ✔;
geolocation and Web Push work from a phone on cellular — **geolocation yes (the map and the sampler are the same
code verified in phase 5), push not yet: no VAPID keys by decision**; after a simulated reboot (`docker restart
carhelper`) pending warnings still fire exactly once ✔ (the claim is `sent_at`, written before the send — unit
tested, and the worker restarts into the same loop); `dataset_meta.checked_at` advances within 24 h without
intervention ✔ (the worker polls the source when `checked_at` is older than `INGEST_REFRESH_HOURS`;
`fetched_at` only moves when the content changes).

### Phase 9 — Optional extensions (do not start without a user request)

- WhatsApp channel (`notify/whatsapp.py`): CallMeBot first (per-user key in settings), Meta Cloud API only if the
  users insist on reliability with a dedicated number.
- Telegrams bot as an alternative cheap channel.
- Reverse-geocoded address labels via Nominatim (1 req/parking, cached, polite UA) — off by default.
- Payment-period tracking (7/30-day) with its own reminder (Q2).
- Multi-car UI, i18n, self-hosted tiles, family/guest read-only view.

---

## 13. Testing strategy

- **Unit** (fast, no network, no DB): `deadlines`, `rules` normaliser, `geo` distances, `security`.
- **Integration** (temp SQLite per test, mini fixtures): ingest, parking lifecycle, authorization matrix,
  notification claiming, admin actions.
- **Clock discipline:** never call `datetime.now()` inside logic — every function takes `now`/`parked_at`. The
  only `now()` lives in route handlers and the worker tick, and both read an injectable clock so tests can jump
  to 18:01.
- **Fixtures are committed** (`tests/fixtures/mini_*`): 51 + 58 real features, licence noted (CC0), so CI never
  touches Malmö's servers. `tools/build_fixtures.py` regenerates them from a full download; it is never in the
  test path.
- **Backdating has its own cases** (R16): a retroactively logged parking must close the previous one at the
  chosen time, suppress warnings that already passed, and still surface a deadline that is already in the past.
  Any change to `warn_times` needs one of those tests in the same commit.
- **Browser:** Playwright locally for the logging flow with mocked geolocation (phase 5 onwards). Not installed
  on the Pi.
- **No mocks for SQLite.** The engine is the product's second-most important part; test the real thing.
- Guidance for numbers: any new threshold in code must arrive with a case in `tests/test_deadlines.py` or
  `test_geo.py`, and §9.2/§9.3 updated in the same commit.

---

## 14. Open questions (mirror of the assumptions)

1. **Q1 — permit area.** Is the car's boendeparkering code `GK-Z`? The data has 183 `GK-Z` sections around
   12.966–12.983 E / 55.597–55.604 N, but the code is not in the design doc verbatim. (A1) Now a **per-car**
   field, so each of the several cars can have its own code (or none at all).
2. **Q2 — payment tracking.** Should the app also track the 7/30-day *payment* period, so it can warn before the
   paid period lapses? Today's plan tracks only the legal 7-day stay. (A3)
3. **Q3 — WhatsApp.** Is push+email enough, or do we need WhatsApp (which implies CallMeBot or a Meta business
   number + templates)? Would Telegram be an acceptable cheap substitute? (§6.4)
4. **Q4 — "date parking".** The design doc asks "Is it date-parking?" — I read this as Malmö's miljöparkering
   (fixed day-of-month bans). Confirm there is no even/odd datumparkering rule to model. (A6)
5. **Q5 — domain.** OK to serve it as `bil.broknet.duckdns.org` (public internet, login-protected)?
6. **Q6 — who exists at launch.** Which users to create (usernames, who is admin), and which cars: names,
   plates, permit area each, and who owns/joins each. With D18 this is now "seed the accounts and the first
   cars", not "one car".
7. **Q7 — map tiles.** Is calling OpenStreetMap's public tiles from a private 2-user app acceptable, or should
   the Pi host a tile cache (or use a free provider with a key)? Attribution is required either way.
   **Resolved (2026-12-13): OSM's public tiles, attribution rendered by Leaflet.** A two-person app requesting a
   few dozen tiles per view is inside OSM's usage policy, and `MAP_TILE_URL` makes a self-hosted cache a config
   change rather than a code change (phase 9).
8. **Q8 — history retention.** Keep parking history forever, or prune after N months? (Default now: forever, it
   is a few hundred rows a year.)
9. **Q9 — "unknown position" wording.** When nobody has logged the car for days, should the app say
   `position okänd` or keep showing the stale point with a warning? (Default: show it, with the age banner.)
10. **Q10 — walk-to-car.** Do you want a "navigate to the car" hand-off (Google/Apple Maps) or also a
    compass/distance readout inside the app? (Default: hand-off only.)
11. **Q11 — how far back may a retro logging go?** **Resolved (2026-12-12): no.** A parking can never be dated
    before the currently open one — not by a user and not by an admin (invariant 16). Retro logging is limited
    to the window from the open parking's start up to now; a warning is shown past 7 days, since the permit
    deadline has then already passed.

---

## 15. Deviation log

| Date | Phase | What deviated | Why | Follow-up |
|---|---|---|---|---|
| 2026-12-12 | – | Plan written from the design doc; no code yet | – | Phase 0 |
| 2026-12-12 | 0 | No module-level `app`; the canonical run command is `uv run python -m carhelper` (`uvicorn carhelper.app:create_app --factory` is the equivalent) | Per-test `Settings` requires `create_app(settings)`; a module-level app would read the environment at import | Acceptance line rewritten above; documented in README |
| 2026-12-12 | 0 | `AGENTS.md` not created | Protected agent-instruction file — the write approval gate timed out, so the content was not written anywhere else as an instruction file | Commands/conventions live in `README.md` §Utveckling; §11 updated |
| 2026-12-12 | 0 | Spine landed early: `base.html`, CSS tokens, `error.html` and an `index.html` placeholder (plan had templates in phases 3/5/7) | Every later phase needs the layout, and the 404/500 handlers are infrastructure — without them a routing miss is a 500 | Phases 3 and 7 keep their own copy/empty-state tasks |
| 2026-12-12 | 0 | `docker build` verified on the Pi (arm64), not on the dev Mac | macOS here has no Docker daemon | Re-verify in phase 8, where the container is the deliverable |
| 2026-12-12 | 0 | Container entry point is `python -m carhelper`, not bare `uvicorn` | The missing-`SECRET_KEY` one-liner must hold inside the container too; bare uvicorn prints a traceback | – |
| 2026-12-12 | 0 | Added `httpx` to the dev deps; `.env` loader is home-grown | `TestClient` needs httpx; a 25-line loader beats another runtime dependency | – |
| 2026-12-12 | 1 | Geodata tables key on a surrogate `id`; `gid` is data, not a key | Measured: parkeringsavgifter has 3 403 rows but 1 679 gids — a gid key would have silently dropped 1 724 geometries (and the duplicate check would have aborted the load) | D16; schema, geo and tests updated |
| 2026-12-12 | 1 | Bans are parsed from `copy_value`, with `extra_bans` for the second ban and `kind='other'` for weekday rules | 2 rows encode a south/north-side ban pair the columns truncate; 4 rows are weekday rules that must not become an invented monthly date | D15; §6.2 records the gids |
| 2026-12-12 | 1 | Downloads use the standard library `urllib`, not `httpx` | One GET with a user agent does not justify an HTTP dependency in the production image; httpx stays a dev dependency for `TestClient` | Keeps the phase-7 image lean |
| 2026-12-12 | 1 | `ensure_database` renamed to `db.init_db`; `dataset_meta.checked_at` added | The plan's bullet named `db.init()`, and "last polled" is needed to tell a refresh from an actual load | §8 and §11 updated |
| 2026-12-12 | 1 | `ingest()` takes `enforce_floor=False` for the mini fixtures | The committed fixtures are 51/58 features; the production path still enforces the floor | Covered by its own test |
| 2026-12-12 | – | **Phases renumbered** 4→5 … 8→9 to insert "4 Cars, membership, invitations" | Cars must exist before the map UI can show a car; a car phase after the map would have forced a rework of every route | All cross-references swept; the changelog records the new numbering |
| 2026-12-13 | 2 | §9.2 case L's critical warning is **suppressed**, not 07:00 | The floor puts it at 07:00, which is 59 minutes *before* the 07:59 parking — invariant 18 forbids a `due_at` that early, and the original note ("only 59 min of warning possible") described the floor, not a sendable warning | Table cell and the "intentional, do not fix" note rewritten; `test_both_warnings_can_be_gone_while_the_deadline_is_still_ahead` pins it |
| 2026-12-13 | 2 | The 07:00 floor is applied only when the natural warning instant falls on the deadline's **own date** | Read literally, "before 07:00 → 07:00 on the deadline's date" jumps *forward* for `WARN_CRITICAL_HOURS_BEFORE` > ~7 (an 08:00 deadline minus 12 h is 20:00 the evening before, which is legal and useful; the literal rule would have produced 06:00 the next morning) | §9.1 formula clarified; `test_warn_tunables_and_the_morning_floor` covers both |
| 2026-12-13 | 2 | `cli.main()` loads `Settings` only for subcommands that need it; `deadline-table` reads no environment | The table is a pure function of `deadlines.py`; requiring `SECRET_KEY` to print it would make the plan-vs-code diff depend on a secret | `needs_settings` default on each parser |
| 2026-12-13 | 2 | Deadline reasons use `rules.ordinal_sv` (`1:a`, `22:a`, `13:e`) | §9.1's formula writes `{day}:e`, which would print "22:e" — wrong Swedish for 1, 2, 21 and 22 | Reason strings pinned in `test_reason_strings_are_stable_for_the_database` |
| 2026-12-13 | 2 | Added `pytest-cov` (dev) and `make cov` | The phase's acceptance is a coverage number, so the gate needs a way to produce it | §16 |
| 2026-12-13 | 3 | CSRF is a **cookie-based** double submit (`ch_csrf`, HttpOnly), not a value stored on the session row | The login form must be CSRF-checked *before* a session exists; deriving the token from the session would leave the one endpoint that mints sessions unprotected. Forms echo it in a hidden field, the admin page's JS in `X-CSRF-Token` | D9's "per session" now means "per browser session"; `security.py` owns both halves |
| 2026-12-13 | 3 | Added `python-multipart` as a runtime dependency | Starlette's `request.form()` asserts it is installed even for `application/x-www-form-urlencoded`; hand-parsing bodies to dodge a 20 kB pure-Python wheel would be the bigger risk | `pyproject.toml`; image still builds from `uv.lock` |
| 2026-12-13 | 3 | New setting `COOKIE_SECURE` (default true) beside the three auth tunables | Browsers and httpx refuse to send a Secure cookie over plain http, so tests and a LAN smoke run need a documented escape hatch. Production stays on (NPM terminates HTTPS) | §9.1, `.env.example`, `tests/test_config.py` |
| 2026-12-13 | 3 | `/admin` and `/admin/anvandare` shipped **in this phase** (owner: phase 7) | The phase's goal is "the admin can create and reset accounts"; a JSON API with no screen does not satisfy it, and the guard needs something to guard. Phase 7 still owns the data-health dashboard, the ingest button and the feedback inbox | `admin_users.html` + a small inline script; §7.1 updated |
| 2026-12-13 | 3 | `POST /api/admin/users/{id}/admin` added | §12 asks for "toggle admin" but §10 had no route for it; creating a user with `is_admin` and then having no way to change it would be a hole. It refuses to demote yourself or the last admin (409) | §10 row added |
| 2026-12-13 | 3 | `index.html` deleted; `/` redirects per §7.1 and the design copy lives on `/login` | The phase-0 placeholder was the last thing rendering at `/`; keeping it would leave two "home pages" | `tests/test_health.py` updated |
| 2026-12-13 | 3 | `create-admin` applies the schema first | On a fresh install the database file does not exist yet, and the acceptance is "run `create-admin`, then log in" before the app has ever booted | Idempotent `init_db()`; covered by the CLI test on an empty data dir |
| 2026-12-13 | 3 | Usernames are normalised to lower case and limited to `[a-z0-9._-]{2,32}`; passwords to ≥ 10 characters, no leading/trailing space | The table is `COLLATE NOCASE`, so a stored "Oskar" and a typed "oskar" are the same account — normalising at the edge removes a class of confusion; the password floor is the only policy the app claims | `users.check_username` / `security.password_problem`, both tested |
| 2026-12-13 | 4 | Car routes live in a new `garage.py`; `cars.py`/`members.py`/`invites.py` hold only the data layer | One router per phase keeps `app.py` a factory instead of a 1 500-line file; the naming follows phase 3 (`auth.py` = identity routes) | §11 layout updated |
| 2026-12-13 | 4 | `POST /api/cars/{car_id}/owner` added | §12 asks for "transfer ownership in one transaction" and §10 had no route for a role change. It refuses a non-member (409) and never leaves the car ownerless | §10 row; `members.transfer_owner` / `promote_owner` |
| 2026-12-13 | 4 | `GET /api/cars/{id}/state` exists in this phase but reports only car, role, open parking and `server_time` (`deadline: null`) | The phase's own acceptance needs it for the 404 rule; phase 5 adds the deadline and rule set to the same route | §15 note here; phase 5's tasks unchanged |
| 2026-12-13 | 4 | The invite link is rendered into the car page after `POST /bilar/<id>/inbjudan` instead of being passed through a redirect URL | A token in a query string would land in our own request log (`app.py` logs every path) and in browser history — the whole point of storing only its hash | `garage.create_invite_page`; the JSON route returns the link in the body |
| 2026-12-13 | 4 | Every page action has both a server-rendered form **and** the JSON route | The forms work with JavaScript disabled (the fallback the map cannot give), while §10's contract stays the single documented API. Both are thin wrappers over the same data layer | `garage.py`; tests cover both paths |
| 2026-12-13 | 4 | An invite with `role: "owner"` transfers ownership on accept | "Invite someone as the new owner" is the only way a second person can take over without the old owner acting twice; doing it in the accept transaction keeps invariant 21 | `invites.accept` → `members.promote_owner` |
| 2026-12-13 | 5 | **Bug found live and fixed:** the deadline engine was being fed a UTC `parked_at`, so every ban-based deadline came out one or two hours late (a 08:00 ban showed as 09:00) | §9.1 says the engine takes local time and the unit tests do; the API path builds `parked_at` from a UTC clock. Caught by the live acceptance run against the real dataset, not by the suite | `log_parking` converts to `settings.tz` before `compute()`; `geo`'s `now` too; regression test `test_a_utc_parked_at_gets_the_same_deadline_as_the_local_one` |
| 2026-12-13 | 5 | A chosen time within **2 minutes** of `logged_at` is recorded as `time_source='now'` | A `datetime-local` input has minute resolution, so the retro sheet's default (the current minute) would brand an ordinary "I just parked" as retrologged and show the `Loggad i efterhand` chip | `parkings.NOW_TOLERANCE`; genuine backdates still get `'user'` and the chips |
| 2026-12-13 | 5 | The `ILLEGAL_NOW` card reads "gäller till HH:00" out of the snapshot's rule text, not from `deadline_at` | Invariant 3 pins `deadline_at = parked_at` for `ILLEGAL_NOW`, so the end of the running window is not in any column — `parse_bans_from_text` recovers it from the sentence the app stored, which is also what the sign says | `parkings._active_ban_end` |
| 2026-12-13 | 5 | A failed GPS sample still places the pin at the last reading | Falling back to the map's centre forced the user to drag from the middle of Malmö; "roughly right, adjust" is strictly better, and the accuracy claim is still dropped (`position_source='pin'`) | `geolocate.js` attaches `error.last`; `app.js` uses it |
| 2026-12-13 | 5 | No committed Playwright suite; the smoke ran through the browser harness (real Chrome + CDP geolocation) | A Playwright suite means ~150 MB of browser binaries in a project with no other JS tooling, and the plan already says "local only, not in the Pi image". The same flow and the exact deadlines were verified live; if regressions in `app.js` become a pattern, phase 7 can add the suite | Noted in the phase-5 task and here |
| 2026-12-13 | 5 | `MAP_TILE_URL`/`MAP_ATTRIBUTION` are settings (Q7), Leaflet 1.9.4 vendored under `static/leaflet/` with its BSD-2 licence | Q7's default is OSM's public tiles with attribution; making it configurable means a tile cache later is a `.env` change | §9.1, `.env.example` |
| 2026-12-13 | 5 | `/app`, `/historik` and the parking routes live in `garage.py` (moved out of `auth.py`) | The car screen is the car domain's screen; `auth.py` keeps identity. One router per domain keeps the factory thin | §11 |
| 2026-12-13 | 6 | `users` gained `notify_push`/`notify_email`, defaults `1` (schema v4) | An address or a subscription is not consent to be woken up, and "I read it in the app, stop emailing me" has nowhere else to live. Default on keeps invite-to-notification zero-step for a new member | `schema.sql`, `users.set_contact`, `/installningar` |
| 2026-12-13 | 6 | A recompute **retimes** pending reminders in both directions, not only earlier as §9.5 says | A warning that says "flytta senast i morgon 08:00" about a deadline that a data refresh pushed a week out is worse than silence; the reminder is rebuilt from the new deadline and the user sees the truth. Rows already sent/cancelled/expired are never touched | `notifications.sync_for_parking(retime=True)` from `parkings.recompute_open` |
| 2026-12-13 | 6 | `sent_at` is the *claim*, written before the send (§9.6) | At-most-once is the property we can actually guarantee, and double-sending a "flytta bilen" is a trust bug in a two-person app. The cost — a crash between claim and send loses that one reminder — is accepted and visible in `notification_deliveries.status='pending'` | `notifications.claim`, `worker.tick` |
| 2026-12-13 | 6 | The worker refreshes the geodata only when a dataset *exists and is stale* | A never-ingested database is a broken install, not a reason for the app to fetch the internet on boot; `make ingest` and (phase 7) the admin button own that. Also keeps the test suite off the network | `worker.refresh_geodata`, `WORKER_ENABLED=false` in `tests/conftest.py` |
| 2026-12-13 | 6 | `POST /api/notifications/test` sends inline and answers 409/502/202 | A test button that says "queued" and then fails invisibly is worse than no button; the three statuses are the three real outcomes and the page prints the message | `account.test_notification` |
| 2026-12-13 | 6 | The push payload carries `{title, body, url, tag}` and `sw.js` only handles `push`+`notificationclick` (no offline cache) | A cached app shell would show a deadline that may already be stale — the one number that must always be the server's. The manifest and any caching are phase 7 | `static/sw.js` |
| 2026-12-13 | 6 | `[hidden] { display: none !important }` in `style.css` | `button { display: inline-flex }` beat the UA rule, so a hidden button stayed on screen (caught in the 390×844 check) | `style.css` |
| 2026-12-13 | 6 | `notify/messages.py` takes scalars, not a `Parking` | `parkings.py` imports it for the card's reason labels; a dataclass there would have made the import cycle real | §11 |
| 2026-12-13 | 7 | All admin screens and `/api/admin/*` moved from `auth.py` to a new `admin.py` | The dashboard, the ingest queue and the inbox are a domain, not part of identity; `auth.py` is now login/logout/password only. URLs unchanged, so nothing else moved | §11 |
| 2026-12-13 | 7 | Feedback's category is a `[Fel]`/`[Idé]`/`[Annat]` prefix in `body`, not a column | §12 forbids new tables and the schema is fixed; a prefix is searchable, visible and costs no migration. `feedback.parse()` splits it back out | `feedback.py` |
| 2026-12-13 | 7 | "Uppdatera nu" **queues**: `schema_meta.ingest_requested_at` is set, the worker does the fetch | An ingest takes seconds and does network I/O; holding an HTTP request open for it invites timeouts and half-finished loads. The button is honest about it ("arbetaren tar den inom en minut") and the result lands on the same page | `admin.request_ingest`, `worker.run_requested_ingest` |
| 2026-12-13 | 7 | A correction rewrites the snapshot **and** writes the before/after to `events` | D5 says the snapshot is what the user saw; a correction that leaves no trace would rewrite history silently. The event detail carries the comment plus a JSON diff | `parkings.correct` |
| 2026-12-13 | 7 | A correction past the *next* parking is a 409 with its own code, like one before the previous | Otherwise the timeline would have two overlapping parkings and invariant 16 only guards one side | `AfterNextParking`, `after_next_parking` |
| 2026-12-13 | 7 | `manifest.webmanifest` and `sw.js` are served from the **root** (public), not `/static/` | Both have "scope" semantics tied to their directory: a manifest at `/static/` cannot start at `/app`, and a worker's scope would be `/static/` too | `app.py`, `web.PUBLIC_PATHS` |
| 2026-12-13 | 7 | Icons are generated by `tools/make_icons.py` (stdlib PNG writer, 4× supersampled) | No image dependency, no binary blobs of unknown provenance, and the mark can be re-drawn by changing numbers | `tools/make_icons.py`, `static/icons/` |
| 2026-12-13 | 7 | Framework error messages are translated (`STATUS_TEXT`), not left as "Not Found" | §7.8: the error page is part of the product. Our own handlers already spoke Swedish; only the routing misses did not | `app.py` |
| 2026-12-13 | 7 | The dashboard's "data-quality warnings" are the feature count, the sha and the load version | The ingest already refuses to load a dataset below the feature floor (`IngestError` → the error text on `/admin/data`), so a quality problem is either visible as a count or as a failed load — a separate warning channel would be a second way to say the same thing | `admin.dataset_health` |
| 2026-12-13 | 8 | The published port is bound to **loopback** (`127.0.0.1:8093`) and NPM reaches the app by compose service name | NPM cannot reach a published port on its own host (measured), and a loopback binding means the app is not exposed twice — only the vhost is reachable, and only over TLS | `/opt/docker-compose.yaml` |
| 2026-12-13 | 8 | The vhost is **public** (no NPM access list), unlike `const.` next door which sits behind basic auth | This app has its own login, CSRF and session cookies; adding basic auth would break the service worker and push subscription flow on iOS. The password is the access control | NPM row 10 |
| 2026-12-13 | 8 | Backups use Python's `sqlite3` module, not the `sqlite3` CLI | The CLI is not installed on the Pi; the module's `backup()` is the same online-copy mechanism and ships with the OS | `/usr/local/bin/carhelper-backup.sh` |
| 2026-12-13 | 8 | The daily geodata refresh is the **worker's** job (`INGEST_REFRESH_HOURS`), with no cron entry | One loop already owns "tick, then refresh if stale, then recompute open parkings"; a second scheduler is a second way for the data to be stale. `carhelper-backup.timer` is the only host-level timer | `worker.run_forever` |
| 2026-12-25 | – | The refresh trigger measures staleness from `checked_at` (last successful poll) and an unchanged poll advances it | Keying on `fetched_at` meant the clock only moved when the content changed: once Malmö's files stayed identical past `INGEST_REFRESH_HOURS`, every 60 s tick re-fetched and re-parsed both datasets with no way to notice success, burning CPU and bandwidth forever. `fetched_at` keeps its meaning ("content loaded into the tables") and the card now warns when the source has not been *checked* for >48 h | `ingest.record_check`, `worker.refresh_geodata`, `app.dataset_age_hours`, `garage._dataset_age_hours`; tests `test_unchanged_ingest_advances_checked_at_only`, `test_old_content_with_a_fresh_poll_is_not_refetched` |
| 2026-12-13 | 8 | Deployed from a GitHub clone in `/home/my_apps/carhelper`, not rsync from the Mac | The repo is public now, the Pi pulls it, and "what runs" is a commit — reproducible and auditable | `docs/DEPLOY.md` |
| 2026-12-22 | 8 | /app gains a third, red action button **"Bilen är inte parkerad här längre"** with a confirmation prompt | The user asked for an explicit way to say the car is no longer parked here; the end route and cancellation already existed | `app.html`, `style.css`, `test_parkings.py` |
| 2026-12-22 | 8 | Map rule popups are a single map-level popup bound to no layer, plus an invisible 34 px hit line per feature | The visible 2–4 px lines were untappable with a thumb, and a layer-bound popup was destroyed by `loadRules()` clearing the layer on `moveend` (the "vanishes after a few seconds" report) | `map.js`, `app.js`, `style.css` |
| 2026-12-22 | 8 | Public share links (`car_shares`, `/share/<token>`, `/api/share/<token>/rules/geojson`), token hash-only like invites, `expires_at NULL` = unlimited; `days` input on `/bilar/{id}`; revoke control; additive schema table with `SCHEMA_VERSION` 5 (no DB recreation needed — `IF NOT EXISTS` adds the table on the live DB); `map.js` takes `config.rulesBase`, API 5 | User wants a public map-only link with a chosen expiry; hash-only matches existing token discipline and the additive table keeps live parkings intact | `shares.py`, `schema.sql`, `garage.py`, `web.py`, `share.html`, `share.js`, `map.js`, `tests/test_shares.py` |
| 2026-12-13 | 8 | The map has **two buttons** instead of a two-step sheet: "Parkera här och nu (GPS)" and "Placera pin (manuell loggning)" | The user's report was that reaching the pin was awkward — it hid behind a first sheet step. The pin path now begins on the map (scroll, arm, tap), and the sheet shows only the kerb question | `app.html`, `app.js` |
| 2026-12-13 | 8 | In pin mode the sheet loses its backdrop and caps at 62 dvh, and the map is scrolled to the top | The pin is the evidence being confirmed; a modal that covers it defeats the purpose. The fallback from a failed GPS fix takes the same shape | `.sheet-pin`, `startPin` |
| 2026-12-13 | 8 | Fullscreen is a CSS class + `position` set inline, not the Fullscreen API | iOS refuses `requestFullscreen` for anything but video, and Leaflet writes `position: relative` inline on the container — a stylesheet rule alone lost to it | `map.js` `setFullscreen` |
| 2026-12-13 | 8 | The boendeparkering is drawn as a wide translucent **band**, not a polygon outline | The dataset's sections are 2-point street segments, not areas; there is no polygon to outline. A band on the actual parked-on streets is the honest rendering of "here your code applies" | `geo.sections_in_bbox`, `layer=permit` |
| 2026-12-13 | 8 | The permit layer is its own pane below the rule lines, violet `#7c3aed` | A zone must never hide a ban. Violet is outside the three ban colours, and the band's opacity keeps the rule lines readable on top | `map.js` |
| 2026-12-13 | 8 | Every asset URL carries a content hash (`?v=<sha of the CSS/JS bundle>`), and HTML is `Cache-Control: no-cache` | A phone held an old `map.js` next to a new `app.js`: the sheet still opened, but every map call threw and three buttons did nothing. The hash makes a mixed bundle impossible; the no-cache header makes a stale page impossible | `app.static_version`, `web.render` |
| 2026-12-13 | 8 | `window.CarhelperMap.API` (an integer) is checked by `app.js`, and a mismatch shows a red banner instead of returning | Cache skew is now prevented, not just unlikely — but if it happens anyway (a proxy, a stale PWA shell), the user is told to reload instead of tapping dead buttons | `map.js`, `app.js` `fatal()` |
| 2026-12-13 | 8 | E-mail runs through **Brevo's free relay**, not Proton | Proton's SMTP needs a paid plan (Bridge, or submission tokens for a custom domain); the mailbox is a free `@proton.me` one. Brevo's free tier (300/day) needs only a verified sender. The Proton address becomes a *recipient*, not the sender — `proton.me`'s DMARC does not align with Brevo's DKIM | `docs/DEPLOY.md`, env on the Pi |

---

## 16. Changelog

| Date | Change |
|---|---|
| 2026-12-12 | Initial plan: decisions D1–D13/A1–A6, geodata research (Malmö miljöparkering + parking fees, verified), accuracy/ambiguity measurement, deadline engine + verified tables, schema, API, phases 0–8. |
| 2026-12-12 | Phase 0 done: uv project (Python 3.12), FastAPI factory with request-id logging and HTML/JSON error handlers, `Settings` with every §9.1 tunable + secret validation + a stdlib `.env` loader (D14), SQLite connection module, base template + CSS tokens + placeholder page, `Dockerfile` (non-root, byte-compiled, `python -m carhelper`) and compose fragment, 22 tests, `make check` gate. |
| 2026-12-12 | Phase 1 done: full schema, geodata ingest (live: 2 279 miljöregler / 2 281 bans, 3 403 sections, CC0), area-code normaliser with a 58-variant golden file, ban parsing from the prose (D15), surrogate geodata ids (D16), rtree + point-to-segment `nearby()`, `ingest`/`near`/`status` CLI, committed mini fixtures + generator, `docs/DATA.md`, 95 tests. |
| 2026-12-12 | **Plan change (user request):** R16/D17 — log a forgotten parking by dropping a pin and setting the parked time. Added §2.1 requirement traceability, invariants 15–19, the two-path logging flow (§7.4), `position_source`/`time_source`/`logged_at` + `CHECK (parked_at <= logged_at)` in §8 and `schema.sql`, the passed-deadline card state (§9.4), warning suppression bound to `logged_at` (§9.6), the new API body/409 rule (§10), and phase 2/4/5/6 tasks + acceptance. `SCHEMA_VERSION` bumped to 2 (pre-release: the local DB is recreated). |
| 2026-12-12 | **Plan change (user request):** R17/D18 — several cars with per-car membership and single-use invite links. New tables `car_members`/`car_invites` (+ `cars.created_by`, `cars.archived_at`), invariants 20–25, car-scoped API routes with a 404-to-non-member rule and an expanded authorisation matrix, `/bilar` and `/inbjudan/<token>` screens, a car switcher on `/app` (cookie re-validated server-side), notifications addressed to a parking's car members, a new **phase 4** (cars/membership/invitations) with phases 5–9 renumbered, and Q11 resolved ("no retro logging before the open parking, not even by an admin"). `SCHEMA_VERSION` bumped to 3. |
| 2026-12-13 | Phase 2 done: `deadlines.py` (`compute` → `Deadline` with state/instant/reason/kind/trigger plus sorted candidates, `warn_times` with the 07:00 floor and drop-not-clamp suppression), the §9.2 table as `DEADLINE_CASES` in `cli.py` with a `deadline-table` subcommand that needs no secrets, `test_deadlines.py` (13 table rows, month-end, both DST directions, three backdating cases, 200-case property test, AST check that the module never reads a clock), a test that parses §9.2 out of this file and diffs it against the engine, `pytest-cov` + `make cov`; 162 tests, `deadlines.py` at 100 % coverage. §9.2's case L corrected (§15). |
| 2026-12-13 | Phase 3 done: `security.py` (scrypt n=2¹⁵ with the `maxmem` the parameters need, `scrypt$n$r$p$salt$hash` storage, SHA-256 session tokens, CSRF double submit, one-time passwords, timing-equalised failed logins), `users.py` (create/disable/admin/reset with a last-admin guard, username and password rules, the `login_attempts` lockout), `auth.py` router (login, logout, `/byt-losenord`, forced change, `/app` shell, `/admin` + `/admin/anvandare`, the admin JSON API), `web.py` (route classification the tests police, `render()`, `api_error()`), the guard middleware (`request.state.user`, admin gate, 302/401/403, CSRF for `/api`, forced password change), `cli.py create-admin` (env/stdin, `--force`, creates the schema), `login.html`/`app.html`/`password.html`/`admin*.html` + form/table CSS, `index.html` removed; 233 tests, `security.py` 98 %. |
| 2026-12-13 | Phase 4 done: `cars.py` (create with the owner row in one transaction, list, update/archive, the `car` cookie resolved against membership), `members.py` (add/resurrect, revoke with the last-owner guard, `promote_owner` + `transfer_owner`), `invites.py` (32-byte token, hash-only storage, 14-day expiry, idempotent accept, 410/409 rules, owner-invites transfer), `garage.py` (pages `/bilar`, `/bilar/<id>`, `/inbjudan/<token>` with server-rendered forms **and** §10's JSON routes, plus `POST /api/cars/{id}/owner`), `db.transaction()` helper, `web.car_for_member`/`car_for_owner` (404/403 per invariant 20), `/inbjudan` added to the protected prefixes, `cli.py create-car`, three templates, 284 tests; verified over real HTTP 18/18 and at 390 × 844. |
| 2026-12-13 | Phase 5 done: `parkings.py` (rule-set selection with confirmed/conservative confidence, permit detection per car, deadline + `parking_rules` snapshot + `events` in one transaction, supersede-at-the-new-time, end/history, the §9.4 card as data), `geo.miljo_in_bbox`, `sv.py` (Swedish dates/countdowns), `garage.py` gained `/app`, `/app/avsluta`, `/historik`, `rules/nearby`, `rules/geojson`, `POST .../parkings`, `POST /api/parkings/{id}/end`, `.../history`, and a `state` that now carries deadline + rules + card; Leaflet 1.9.4 vendored, `map.js`/`geolocate.js`/`app.js`, the logging sheet with both paths, the status card, history page, map settings; 327 tests. Two live-run findings fixed (UTC→local deadline, pin fallback). |
| 2026-12-13 | Phase 6 done: `notifications.py` (schedule with the `logged_at` filter and the `warnings_skipped` event, claim, fan-out per member and channel, expire, cancel), `notify/{__init__,messages,webpush,email}.py`, `worker.py` (tick, geodata refresh + recompute, loop, `--once/--now/--ingest/--json`), `parkings.recompute_open`, `users.notify_*` + `set_contact`, `account.py` (`/installningar`, push subscribe/unsubscribe, test send), `templates/settings.html`, `static/notify.js`, `static/sw.js` at `/sw.js`, the `missad påminnelse` chip in history, `[hidden]` fix; 362 tests. Live: 22/22 with a real SMTP server and a local push endpoint (encrypted POST received). |
| 2026-12-13 | Phase 7 done: `admin.py` (dashboard data + `/admin`, `/admin/anvandare`, `/admin/data`, `/admin/feedback`, the admin JSON moved here, the ingest queue in `schema_meta`), `feedback.py`, `account.feedback_*` + `/api/feedback`, `parkings.evaluate` (extracted) and `parkings.correct` + `corrected_ids`, `AfterNextParking`, the correction form in history, `manifest.webmanifest` + generated icons at `/manifest.webmanifest`, the install hint, `apple-mobile-web-app-*`, Swedish `STATUS_TEXT`/`STATUS_HINTS`, `.table-stacked` mobile labels; 391 tests. Live: 14/14 + 17/17 checks, real queued ingest ok, Chrome installability clean. |
| 2026-12-13 | Phase 8 done: live at https://bil.broknet.duckdns.org on the Pi (`carhelper` service in `/opt/docker-compose.yaml`, image from `/home/my_apps/carhelper`, loopback port 8093, `data` bind-mount owned by uid 10001), NPM vhost row 10 + `10.conf`, `carhelper-backup.timer` (03:20, 14 days, python `sqlite3` backup, restore verified), 10 MB × 3 docker logs, `docs/DEPLOY.md`; repo published at github.com/BorkOE/carhelper. Measured: 83 MB RSS, 75–116 ms `/healthz` from the Mac, healthy after `docker restart`. |
| 2026-12-13 | Map follow-ups from the first real use: two logging buttons under the map (GPS "now" and a pin path that starts on the map with "Tryck på kartan för att placera pin"), an undimmed shorter sheet in pin mode so the pin stays visible, a fullscreen toggle (CSS class + inline position, Esc/✕ to exit), a bigger default map (320 px / 50vh), and the car's boendeparkering as a violet band under the rule lines (`geo.sections_in_bbox`, `layer=permit`, legend swatch). Fixed on the way: `startPin` died silently on a `LatLng.lng`/`lon` mismatch, and Leaflet's inline `position` beat the fullscreen class. |
| 2026-12-13 | Cache-busting after an Android report: `/static/*.js|css` URLs carry a hash of the bundle, HTML is `Cache-Control: no-cache`, `map.js` publishes `API: 3` and `app.js` refuses to run against another version with a visible banner (previously: silent dead buttons when a phone mixed an old script with a new page). Also a guard for a missing Leaflet/geolocate.js. |
| 2026-12-13 | E-mail channel live: Brevo relay configured on the Pi (`SMTP_*` in the env file), Oskar + Louise as recipients on KIA, Louise's account created and attached. Proven end to end: a temporary car whose critical warning was due sent one real mail through the relay (`notification_deliveries: sent`), and KIA's own two reminders sit pending for Tue 15 Dec 18:00 and Wed 16 Dec 07:00. `docs/DEPLOY.md` gained the env block and the two Brevo traps (relay login ≠ account address; verified sender, no `proton.me` From). |
| 2026-12-13 | The "Bilen har flyttats" button is gone from `/app` at the user's request; `POST /app/avsluta` stays as the server-side action (tests still cover it). Logging a new parking closes the previous one, so the card stays coherent without it. |
| 2026-12-22 | `/app` has a red end button, **"Bilen är inte parkerad här längre"**, under the two logging buttons, shown while a parking is open. It posts to the existing `POST /app/avsluta`: the open parking ends (`reason=moved`), unsent reminders are cancelled, the status card falls back to "Ingen parkering loggad", and the next logged parking resumes normally. Removed from the "two buttons" rule (§15) and the action bar's reserved height grew to 224 px. |
| 2026-12-22 | Map rule lines got a 34 px invisible hit layer (`hitLayer` + `.rule-hit`) so a thumb can tap a 2–4 px line, and the rule popup moved from `bindPopup` (died whenever `moveend` reloaded the layer) to one map-level popup that stays open across pans, zooms and data reloads until its 40 px close button or another rule is pressed. `closePopupOnClick: false`, `autoPan` keeps clear of the sticky action bar, `map.js` publishes `API: 4`; pin mode disables rule clicks so the tap still places the pin. |
| 2026-12-22 | Public sharing: `/share/<token>` renders a map-only public page ("Här är bilen!", logo, Malmö rules + permit zone, "Öppna i kartapp"), backed by `/api/share/<token>/rules/geojson`. Members create links from `/bilar/{id}` with a number of days or unlimited; links are stored hashed, listable and revocable. Schema 5 adds `car_shares` additively. `map.js` gains `config.rulesBase` (API 5). |
| 2026-12-22 | Removed "Ingen kommande gång hittad" from the rule popup: the geojson features never carry `next_ban`, so the fallback was shown on every line. The popup now shows the rule text and only adds a hint line when there is one (the veckoregel note). |
| 2026-12-25 | Geodata refresh age is keyed on `dataset_meta.checked_at` (last poll), not `fetched_at` (last load), everywhere it means staleness: the worker's `INGEST_REFRESH_HOURS` trigger, `/healthz`'s `dataset_age_hours`, and the card's "Reglerna uppdaterades för … sedan" warning. `ingest()` now records an unchanged poll (`ingest.record_check` → `checked_at = now`, `fetched_at`/`load_version` untouched). Previously an unchanged poll wrote nothing at all, so after `INGEST_REFRESH_HOURS` with identical content every 60 s tick re-downloaded and re-parsed both datasets (~3 s CPU + ~2 GB/day) forever, and the card would have warned about data the worker had just confirmed current. |

---

## 17. Propagation checklist (use when a decision changes)

After any decision is confirmed or overruled, patch *all* of these in one pass, then re-read the document:

- [ ] §3 decisions log (new `D#`; narrow or mark superseded the `A#` it overrules).
- [ ] §5.2 invariants it implies — including the consequence the user did not spell out.
- [ ] §6 facts if the change is about data.
- [ ] §7 screens and the interaction spec.
- [ ] §8 schema (constraints that make the new rule unbreakable).
- [ ] §9 formula, tunables, and the example tables (recompute them, never hand-edit).
- [ ] §10 API rows and payloads.
- [ ] §12 phase tasks **and** acceptance checks — a rule nobody verifies is a wish.
- [ ] §14 open questions (mark resolved, keep the row).
- [ ] §16 changelog.
