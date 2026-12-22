-- Carhelper schema (PLAN.md §8). Applied at boot by db.init_db(); every statement is
-- idempotent, so a restart never touches existing rows.
--
-- Conventions:
--   * timestamps are UTC ISO-8601 text ("2026-12-12T15:30:00+00:00");
--   * geometry is JSON text: a list of polyline parts, each a list of [lon, lat] pairs,
--     i.e. [[[12.97,55.60],[12.98,55.60]], …]. One part per LineString; a
--     MultiLineString keeps its parts separately so no phantom segment is created
--     between them when measuring a distance;
--   * bbox columns are filled by ingest and mirrored into the rtree tables.

CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id                   INTEGER PRIMARY KEY,
  username             TEXT NOT NULL UNIQUE COLLATE NOCASE,
  display_name         TEXT NOT NULL,
  password_hash        TEXT NOT NULL,
  is_admin             INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
  must_change_password INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0, 1)),
  email                TEXT,
  whatsapp_phone       TEXT,
  -- Per-channel opt-out (PLAN.md §7.1 settings page, phase 6). An address or a push
  -- subscription alone is not consent to be woken up.
  notify_push          INTEGER NOT NULL DEFAULT 1 CHECK (notify_push IN (0, 1)),
  notify_email         INTEGER NOT NULL DEFAULT 1 CHECK (notify_email IN (0, 1)),
  created_at           TEXT NOT NULL,
  created_by           INTEGER REFERENCES users(id),
  disabled_at          TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
  id           INTEGER PRIMARY KEY,
  token_hash   TEXT NOT NULL UNIQUE,
  user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  user_agent   TEXT,
  ip           TEXT
);

CREATE TABLE IF NOT EXISTS login_attempts (
  id       INTEGER PRIMARY KEY,
  username TEXT,
  ip       TEXT,
  at       TEXT NOT NULL,
  ok       INTEGER NOT NULL CHECK (ok IN (0, 1))
);
CREATE INDEX IF NOT EXISTS ix_login_attempts_at ON login_attempts(at);

CREATE TABLE IF NOT EXISTS cars (
  id               INTEGER PRIMARY KEY,
  name             TEXT NOT NULL,
  plate            TEXT,
  permit_area      TEXT,
  permit_max_days  INTEGER NOT NULL DEFAULT 7 CHECK (permit_max_days BETWEEN 1 AND 30),
  created_at       TEXT NOT NULL,
  created_by       INTEGER REFERENCES users(id),
  archived_at      TEXT
);

-- Who may see and act on a car (PLAN.md D18). Role 'owner' can invite/revoke and edit
-- the car; 'member' can log and end parkings. The partial unique index is invariant 21.
CREATE TABLE IF NOT EXISTS car_members (
  id         INTEGER PRIMARY KEY,
  car_id     INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role       TEXT NOT NULL CHECK (role IN ('owner', 'member')),
  added_by   INTEGER REFERENCES users(id),
  added_at   TEXT NOT NULL,
  revoked_at TEXT,
  UNIQUE (car_id, user_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_car_single_owner
  ON car_members(car_id) WHERE role = 'owner' AND revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_car_members_user ON car_members(user_id);

-- Single-use invite links. Only the hash is stored (invariant 22).
CREATE TABLE IF NOT EXISTS car_invites (
  id          INTEGER PRIMARY KEY,
  car_id      INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
  token_hash  TEXT NOT NULL UNIQUE,
  role        TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner', 'member')),
  created_by  INTEGER NOT NULL REFERENCES users(id),
  created_at  TEXT NOT NULL,
  expires_at  TEXT NOT NULL,
  accepted_by INTEGER REFERENCES users(id),
  accepted_at TEXT,
  revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_car_invites_car ON car_invites(car_id);

-- Public share links (capability URLs) for a car's position on the map. Token hash only;
-- expires_at NULL means unlimited. An additive table, safe on an existing database.
CREATE TABLE IF NOT EXISTS car_shares (
  id          INTEGER PRIMARY KEY,
  car_id      INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
  token_hash  TEXT NOT NULL UNIQUE,
  created_by  INTEGER REFERENCES users(id),
  created_at  TEXT NOT NULL,
  expires_at  TEXT,
  revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_car_shares_car ON car_shares(car_id);

CREATE TABLE IF NOT EXISTS parkings (
  id                   INTEGER PRIMARY KEY,
  car_id               INTEGER NOT NULL REFERENCES cars(id),
  lat                  REAL NOT NULL CHECK (lat BETWEEN -90 AND 90),
  lon                  REAL NOT NULL CHECK (lon BETWEEN -180 AND 180),
  accuracy_m           REAL CHECK (accuracy_m IS NULL OR accuracy_m >= 0),
  -- position_source: how we know where. time_source: how we know when (D17).
  position_source      TEXT NOT NULL CHECK (position_source IN ('gps', 'pin')),
  time_source          TEXT NOT NULL CHECK (time_source IN ('now', 'user')),
  parked_at            TEXT NOT NULL,   -- UTC, when the car was parked (may be in the past)
  logged_at            TEXT NOT NULL,   -- UTC, when this row was created (invariant 15)
  logged_by            INTEGER NOT NULL REFERENCES users(id),
  note                 TEXT,
  address_label        TEXT,
  section_gid          INTEGER,
  in_permit_area       INTEGER NOT NULL DEFAULT 0 CHECK (in_permit_area IN (0, 1)),
  deadline_at          TEXT,
  deadline_state       TEXT NOT NULL
                       CHECK (deadline_state IN ('OK', 'ILLEGAL_NOW', 'NO_KNOWN_LIMIT')),
  deadline_reason      TEXT NOT NULL,
  deadline_confidence  TEXT NOT NULL
                       CHECK (deadline_confidence IN ('confirmed', 'conservative')),
  deadline_computed_at TEXT NOT NULL,
  ended_at             TEXT,
  ended_by             INTEGER REFERENCES users(id),
  ended_reason         TEXT CHECK (ended_reason IN ('moved', 'superseded', 'wrong')),
  -- Invariant 15: a parking is never logged in the future. Both are UTC ISO-8601,
  -- which compares lexicographically.
  CHECK (parked_at <= logged_at)
);
-- Invariant 1: at most one open parking per car.
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_open_parking
  ON parkings(car_id) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_parkings_parked_at ON parkings(parked_at DESC);

CREATE TABLE IF NOT EXISTS parking_rules (
  id         INTEGER PRIMARY KEY,
  parking_id INTEGER NOT NULL REFERENCES parkings(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL CHECK (kind IN ('miljo', 'permit')),
  rule_gid   INTEGER,
  distance_m REAL,
  detail     TEXT NOT NULL,
  confirmed  INTEGER NOT NULL DEFAULT 0 CHECK (confirmed IN (0, 1)),
  UNIQUE (parking_id, kind, rule_gid)
);

CREATE TABLE IF NOT EXISTS notifications (
  id           INTEGER PRIMARY KEY,
  parking_id   INTEGER NOT NULL REFERENCES parkings(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL CHECK (kind IN ('chill', 'critical')),
  due_at       TEXT NOT NULL,
  deadline_at  TEXT NOT NULL,
  sent_at      TEXT,
  cancelled_at TEXT,
  expired_at   TEXT,
  UNIQUE (parking_id, kind)
);

CREATE TABLE IF NOT EXISTS notification_deliveries (
  id              INTEGER PRIMARY KEY,
  notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
  user_id         INTEGER NOT NULL REFERENCES users(id),
  channel         TEXT NOT NULL CHECK (channel IN ('webpush', 'email', 'whatsapp')),
  endpoint        TEXT,
  status          TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'skipped')),
  attempted_at    TEXT,
  error           TEXT,
  UNIQUE (notification_id, user_id, channel, endpoint)
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
  id         INTEGER PRIMARY KEY,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  endpoint   TEXT NOT NULL UNIQUE,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  ua         TEXT,
  created_at TEXT NOT NULL,
  last_ok_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
  id         INTEGER PRIMARY KEY,
  at         TEXT NOT NULL,
  user_id    INTEGER,
  car_id     INTEGER,
  parking_id INTEGER,
  kind       TEXT NOT NULL,
  detail     TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_at ON events(at DESC);

CREATE TABLE IF NOT EXISTS feedback (
  id         INTEGER PRIMARY KEY,
  user_id    INTEGER REFERENCES users(id),
  body       TEXT NOT NULL,
  page       TEXT,
  user_agent TEXT,
  app_version TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);

-- Geodata, rebuilt atomically by carhelper.ingest.
--
-- Note (found in the 2026-12-09 dataset): parkeringsavgifter reuses `gid` for several
-- street segments of the same parking area (3 403 rows, 1 679 distinct gids), so both
-- geodata tables key on a surrogate `id`; `gid` is the dataset's own id and only the
-- miljöparkering one is unique (verified: 2 279/2 279).

CREATE TABLE IF NOT EXISTS miljo_rules (
  id         INTEGER PRIMARY KEY,
  gid        INTEGER NOT NULL,
  day        INTEGER NOT NULL CHECK (day BETWEEN 1 AND 30),
  start_hour INTEGER NOT NULL CHECK (start_hour BETWEEN 0 AND 23),
  end_hour   INTEGER NOT NULL CHECK (end_hour BETWEEN 1 AND 24),
  tid_label  TEXT NOT NULL,
  rule_text  TEXT NOT NULL,
  kind       TEXT NOT NULL DEFAULT 'monthly' CHECK (kind IN ('monthly', 'other')),
  extra_bans TEXT NOT NULL DEFAULT '[]',   -- JSON [[day, start, end], …] beyond the primary
  geom       TEXT NOT NULL,   -- JSON list of polyline parts
  min_lon    REAL NOT NULL,
  min_lat    REAL NOT NULL,
  max_lon    REAL NOT NULL,
  max_lat    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_miljo_rules_gid ON miljo_rules(gid);
CREATE VIRTUAL TABLE IF NOT EXISTS miljo_rules_rtree USING rtree(
  id, min_lon, max_lon, min_lat, max_lat
);

CREATE TABLE IF NOT EXISTS park_sections (
  id            INTEGER PRIMARY KEY,
  gid           INTEGER NOT NULL,
  taxa          TEXT,
  area_codes    TEXT NOT NULL,   -- JSON list of canonical codes
  area_raw      TEXT NOT NULL,
  antal_platser INTEGER,
  typ           TEXT,
  geom          TEXT NOT NULL,   -- JSON list of polyline parts
  min_lon       REAL NOT NULL,
  min_lat       REAL NOT NULL,
  max_lon       REAL NOT NULL,
  max_lat       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_park_sections_gid ON park_sections(gid);
CREATE VIRTUAL TABLE IF NOT EXISTS park_sections_rtree USING rtree(
  id, min_lon, max_lon, min_lat, max_lat
);

CREATE TABLE IF NOT EXISTS dataset_meta (
  dataset           TEXT PRIMARY KEY,
  source_url        TEXT NOT NULL,
  sha256            TEXT NOT NULL,
  dataset_timestamp TEXT,
  fetched_at        TEXT NOT NULL,   -- when this content was loaded into the tables
  checked_at        TEXT NOT NULL,   -- when the source was last polled (may be newer)
  feature_count     INTEGER NOT NULL,
  load_version      INTEGER NOT NULL
);
