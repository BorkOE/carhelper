# Vart fan är bilen?!

En app för några bilar och människorna som delar dem: var står bilen, vem flyttade den senast, och
**när måste den flyttas** för att slippa bot? Man blir inbjuden till en bil och ser bara de bilar man
tillhör.

**Live: <https://bil.broknet.duckdns.org>** (körs på Raspberry Pi:n, se [`docs/DEPLOY.md`](docs/DEPLOY.md)).

**Status: fas 8 klar** — appen gör sitt jobb: karta, loggning av parkering (GPS eller nål + tid), nedräkning
till senast lagliga tid, historik, de två påminnelserna (push + e-post, en gång, även efter omstart), en adminvy
med datans hälsa, feedback och rättelse av felaktiga parkeringar. Den går att installera på hemskärmen och
kör skarpt på Pi:n sedan 13 december 2026 (notiser aktiveras senare). På `/app` finns sedan
22 december en röd knapp, **"Bilen är inte parkerad här längre"**, som avslutar parkeringen och
nollställer positionen utan att skicka några påminnelser. Kartans regelrader har en större
träffyta, och regelns popup ligger kvar tills man stänger den. På bilsidan kan man skapa
publika delningslänkar (`/share/<token>`) med valfri giltighetstid — en karta med bilens
position, ingen inloggning. Sedan 25 december räknar arbetaren geodatas färskhet från senaste
koll hos källan (`checked_at`), så en oförändrad hämtning laddar inte ner och tolkar om båda
datamängderna varje minut längre — pollingen sker en gång per dygn och varnar bara när källan
inte har kunnat kollas på över 48 timmar.
Planen — beslut, research, faser — ligger i [`PLAN.md`](PLAN.md); den ursprungliga idén i [`design.md`](design.md);
datakällor och egenheter i [`docs/DATA.md`](docs/DATA.md).

## Kärnan

- Flera bilar, var och en med sina egna medlemmar (ägare bjuder in via engångslänk).
- Logga var en bil är parkerad (telefonens GPS, ~10 m, medelvärde av flera mätningar) — eller i
  efterhand: släpp en nål på kartan och ange tiden den parkerades.
- Interaktiv karta över bilens position.
- "Senast laglig tid" beräknad från Malmös öppna geodata för **miljöparkering**
  (gatustädning, fast datum per gaturegenskap) och boendeparkeringens **7-dagarsregel**.
- Varning kvällen innan (18:00) och 4 timmar innan (tidigast 07:00) — web push + e-post.
- Ingen registrering: admin skapar konton.

## Datakällor

- [Miljöparkering](https://opendata.malmo.se/@malmo/miljoparkering) (2 279 gatuavsnitt, CC0)
- [Parkeringsavgifter](https://opendata.malmo.se/@malmo/parkeringsavgifter) (3 403 avsnitt, CC0)
- [Boendeparkering, Malmö stad](https://malmo.se/Bo-och-leva/Stadsmiljo-och-trafik/Parkering/Boendeparkering.html)

## Tänkt teknik

Python 3.12 + FastAPI + SQLite + Leaflet, ingen byggkedja, i Docker på Raspberry Pi 4
bakom befintlig nginx-proxy-manager (`bil.broknet.duckdns.org`).

## Utveckling

```bash
uv sync                      # Python 3.12 enligt .python-version
cp .env.example .env         # fyll i SECRET_KEY — kommandot för att generera en finns i filen
make check                   # lint + formatkontroll + tester (grinden före varje commit)
make cov                     # samma tester med täckning per modul
make run                     # http://127.0.0.1:8000
make ingest                  # ladda Malmös öppna geodata (kräver nät)
make near                    # visa reglerna kring en testkoordinat i GK-Z
make deadlines               # skriv ut PLAN.md §9.2-tabellen ur regelmotorn (ingen databas, inga hemligheter)
make status                  # vad som är inläst och när

# första kontot (det finns ingen registrering — invariant 10)
CARHELPER_ADMIN_PASSWORD='…' uv run python -m carhelper.cli create-admin --username oskar

# första bilen utan webbläsare (ägaren måste finnas)
uv run python -m carhelper.cli create-car --name Volvon --owner oskar --permit-area GK-Z
```

Första inloggningen: admin skapar konton på `/admin/anvandare` och får ett engångslösenord som visas **en**
gång; mottagaren tvingas byta det vid första inloggningen. Bilar skapas på `/bilar`, och en medlem bjuds in med
en engångslänk från bilens sida (`/bilar/<id>`).

Appen **vägrar starta** utan `SECRET_KEY` (≥ 32 tecken) och skriver en rad med kommandot som
genererar en. Testerna bygger sin egen `Settings` och rör aldrig repots `.env`.

### Konventioner (för nästa agent)

- `create_app(settings)` är enda vägen in; ingen modulnivå-`app`, så testerna kan bygga en app
  per test utan att röra miljön.
- `Settings` är enda stället som läser miljövariabler. Ny inställning → fält med dokumenterad
  default, rad i `.env.example`, rad i default-testet (`tests/test_config.py`).
- Tider i databasen är UTC (ISO 8601); regelmatchnings- och visningstider använder
  `settings.tz` (`Europe/Stockholm`).
- `deadlines.compute()` är ren: `(parked_at, regeluppsättning, permit_max_days)` in, ett `Deadline`
  ut, ingen klocka (ett test läser modulens AST för att bevisa det). Ett varsel vars tid redan passerat
  **hoppas över**, flyttas aldrig framåt (invariant 18); statuskortet visar ändå en passerad deadline.
- Varje ny rutt måste klassas i `web.py` (`PROTECTED_PREFIXES`/`ADMIN_PREFIXES`), annars failar
  `test_every_route_is_classified`. Skyddet sitter i middleware (`request.state.user`), inte i varje handler.
- Bilrutter går genom `web.car_for_member` (404 för icke-medlem, invariant 20) eller `web.car_for_owner`
  (404 för främling, 403 för medlem, admin släpps igenom). Ingen handler får räkna ut det själv.
- Flerstegsinvariants (ägarskap, inbjudningar, stängning av föregående parkering) skrivs i `db.transaction()` —
  anslutningen är i autocommit, så två satser är bara atomiska inuti den.
- **Tidszon:** lagra alltid UTC (`utc_iso`), men ge regelmotorn **lokal** tid — `deadlines.compute()` jämför
  väggklocka (08:00 på skylten), och att skicka UTC gör varje frist en timme fel. Samma gäller `geo.nearby(now=…)`.
- Kortet i `/app` byggs av `parkings.describe()` (data), inte i mallen; mallen skriver bara ut fälten. Allt som
  syns i gränssnittet ska kunna testas utan webbläsare.
- En påminnelse **claimas** (`notifications.claim`) innan den skickas, och claimet är ett enda `UPDATE … WHERE
  sent_at IS NULL` — därför kan två workers eller en omstartad worker aldrig skicka samma varning två gånger.
  Priset är medvetet: kraschar processen mellan claim och utskick tappas den varningen (den syns som
  `pending` i `notification_deliveries`), för dubbelskick är värre.
- Varningar som skulle ha gått före `logged_at` skapas aldrig (invariant 18); parkeringen får en
  `warnings_skipped`-händelse i stället, så tystnaden går att förklara i efterhand.
- En manuell rättelse skriver om ögonblicksbilden **och** lämnar en `parking_corrected`-händelse med kommentar
  och före/efter för varje fält. Den som rättar får inte tyst skriva om historien; invariant 16 gäller även
  efteråt (aldrig före parkeringen innan eller efter den som kom näst).
- Fel som ramverket själv reser (404, 405, 429) får svensk text ur `STATUS_TEXT`, inte "Not Found" — felsidan
  är en del av produkten.
- JSON-fel är alltid `{"error": {"code": …, "message": "<svensk text>"}}` via `web.api_error()`; sidor renderas
  via `web.render()` så att användare, CSRF-token och version alltid finns i kontexten.
- CSRF: formulär skickar `csrf_token` som dolt fält (handlern verifierar), `/api/*` skickar `X-CSRF-Token`.
  Kakan `ch_csrf` är HttpOnly — sidan lägger token i `<meta name="csrf-token">` åt JS.
- Användartexter är svenska. Kod, kommentarer, commits och dokumentation är engelska.
- Schemat ligger i `src/carhelper/schema.sql` (fas 1) och appliceras vid start med
  `IF NOT EXISTS`. Redigera aldrig Pi:ns databas för hand annat än vid återställning.
- Varje fascommit: kod + tester + status i `PLAN.md`, ikryssade rutor, changelog-rad och en
  avvikelserad om planen ändrades.

Läs `PLAN.md` §1, §3 (beslut), §5 (invariants) och §6 (research) innan beteenden ändras.
