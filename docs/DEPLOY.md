# Deploying to the Raspberry Pi

The live instance runs on the homelab Pi (`192.168.1.14`) as one service in the shared
Compose stack at `/opt/docker-compose.yaml`, behind Nginx Proxy Manager on
**https://bil.broknet.duckdns.org**. Code lives in `/home/my_apps/carhelper`, state in
`/home/my_apps/carhelper/data` (one SQLite file plus its backups).

## What runs where

| Thing | Path / name |
|---|---|
| Checkout | `/home/my_apps/carhelper` (cloned from GitHub) |
| Secrets | `/home/my_apps/carhelper/.env` (mode 600, never in git) |
| Database | `/home/my_apps/carhelper/data/carhelper.db` (WAL) |
| Backups | `/home/my_apps/carhelper/data/backups/` (14 days) |
| Container | `carhelper`, image `carhelper:local`, port `127.0.0.1:8093` on the host only |
| Proxy | NPM: `bil.broknet.duckdns.org` → `carhelper:8000` (compose service name) |
| Timers | `carhelper-backup.timer` (03:20 daily) |

The container is never reachable from the LAN or the internet directly: the published port
is bound to loopback, and NPM reaches the app over the compose network by service name.

## The Compose service

```yaml
  carhelper:
    build:
      context: /home/my_apps/carhelper
    image: carhelper:local
    container_name: carhelper
    restart: unless-stopped
    networks:
      - default
    ports:
      - "127.0.0.1:8093:8000/tcp"
    env_file:
      - /home/my_apps/carhelper/.env
    volumes:
      - /home/my_apps/carhelper/data:/app/data
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
```

`data/` must be owned by the image's user, **uid 10001** (`sudo chown -R 10001:10001
/home/my_apps/carhelper/data`), or the app cannot create the database.

## Environment

`/home/my_apps/carhelper/.env` holds only what this install needs. The full list and defaults
are in `.env.example`; unset keys fall back to the documented defaults.

```ini
SECRET_KEY=<64-char url-safe secret>      # python3 -c "import secrets; print(secrets.token_urlsafe(48))"
DATA_DIR=/app/data
HOST=0.0.0.0
PORT=8000
LOG_LEVEL=INFO
WORKER_ENABLED=true                        # the 60 s notification loop + daily geodata refresh
TZ=Europe/Stockholm
COOKIE_SECURE=true                         # NPM terminates TLS; the app sees https
PUBLIC_BASE_URL=https://bil.broknet.duckdns.org
```

Push is deliberately unset (no VAPID keys): the app starts, logs the channel as unavailable
and the settings page says so.

E-mail goes through a free transactional relay (Brevo), because Proton offers SMTP only on
paid plans (Bridge, or submission tokens for a custom domain):

```ini
SMTP_HOST=smtp-relay.brevo.com
SMTP_PORT=587
SMTP_USER=<the relay login, e.g. 1234567@smtp-brevo.com>   # NOT the account address
SMTP_PASSWORD=<SMTP key from Brevo → SMTP & API → SMTP>
SMTP_FROM=<an address verified as a sender in Brevo>
SMTP_STARTTLS=true
```

Two traps worth knowing:

- the **login** is the one shown on Brevo's SMTP tab (`…@smtp-brevo.com`), not the address you
  signed up with; using the address returns `535 5.7.8 Authentication failed`;
- the **From** must be a sender verified in Brevo, and it should not be an address on a domain
  with a strict DMARC policy (`proton.me` is `p=quarantine`): Brevo's DKIM does not align with
  it, so those mails tend to land in spam.

Recipients are per account: `email` plus the `notify_email` switch on `/installningar`.

## First install

```bash
sudo -n mkdir -p /home/my_apps && sudo -n chown admin:admin /home/my_apps
git clone https://github.com/BorkOE/carhelper.git /home/my_apps/carhelper
cd /home/my_apps/carhelper && mkdir -p data && sudo -n chown -R 10001:10001 data
# write .env (above), chmod 600
sudo -n cp /opt/docker-compose.yaml /opt/docker-compose.yaml.bak.$(date +%Y%m%d-%H%M%S)
# append the service block, then:
sudo -n docker compose -f /opt/docker-compose.yaml config -q
cd /opt && sudo -n docker compose -f /opt/docker-compose.yaml build carhelper
cd /opt && sudo -n docker compose -f /opt/docker-compose.yaml up -d carhelper
docker compose -f /opt/docker-compose.yaml exec -T carhelper python -m carhelper.cli ingest
docker compose -f /opt/docker-compose.yaml exec -T -e CARHELPER_ADMIN_PASSWORD='…' \
  carhelper python -m carhelper.cli create-admin --username oskar --display-name "Oskar"
docker compose -f /opt/docker-compose.yaml exec -T carhelper \
  python -m carhelper.cli create-car --name KIA --owner oskar --permit-area GK-Z
```

**Bring up only `carhelper`.** A bare `docker compose up -d` recreates the whole stack —
Home Assistant, Zigbee2MQTT, Immich, Nextcloud — and takes the whole homelab down for
minutes. Diff `docker ps` before and after.

## Updating

```bash
cd /home/my_apps/carhelper && git pull
cd /opt && sudo -n docker compose -f /opt/docker-compose.yaml build carhelper \
  && sudo -n docker compose -f /opt/docker-compose.yaml up -d carhelper
```

The database lives outside the image, so a rebuild never touches the data. A schema bump
(`SCHEMA_VERSION`) still means "recreate the DB and re-ingest" — that has not happened since
the release.

## Reverse proxy

One vhost, `bil.broknet.duckdns.org`, reusing the existing `*.broknet.duckdns.org` Let's
Encrypt certificate (cert `id 2`) — never request a new one. Forward to **`carhelper:8000`**
by compose service name; NPM cannot reach a published port on its own host. The per-host
nginx conf must exist as well as the DB row (NPM only regenerates it on a UI save), so after
a direct-DB change run `docker exec nginx-proxy-manager nginx -t && docker exec
nginx-proxy-manager nginx -s reload`.

## Backups

`/usr/local/bin/carhelper-backup.sh`, run by `carhelper-backup.timer` daily at 03:20:

- `sqlite3 .backup`-style copy through Python's `sqlite3` module (the `sqlite3` CLI is not
  installed on the Pi) into `data/backups/carhelper-YYYYmmdd-HHMM.db`;
- keeps 14 days;
- logs to the journal (`journalctl -u carhelper-backup`).

Restore: stop the container, copy the chosen file over `data/carhelper.db`, remove the
`-wal`/`-shm` files, start the container.

## Rollback

```bash
cd /home/my_apps/carhelper && git checkout <previous-commit>
cd /opt && sudo -n docker compose -f /opt/docker-compose.yaml build carhelper \
  && sudo -n docker compose -f /opt/docker-compose.yaml up -d carhelper
```

Worst case, remove the service block from `/opt/docker-compose.yaml` (restore the `.bak.*`
copy) and `docker compose -f /opt/docker-compose.yaml up -d` re-reads the old stack; the data
directory is untouched.

## Health

- `curl --resolve bil.broknet.duckdns.org:443:192.168.1.14 https://bil.broknet.duckdns.org/healthz`
  → `{"ok":true,...,"dataset_age_hours":<24,"uptime_seconds":…}`
- `docker compose -f /opt/docker-compose.yaml ps carhelper` → `healthy`
- `/admin` in the app: dataset age per dataset, last ingest result and error text, DB size,
  the cars and their open parkings, the last 20 events.
- `journalctl -u carhelper-backup --since -2days`
