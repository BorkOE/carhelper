# Vart fan är bilen?!

En app för en bil, två användare och Malmös parkeringsregler: var står bilen, vem flyttade den
senast, och **när måste den flyttas** för att slippa bot?

**Status: planering.** Ingen applikationskod är skriven än. Läs `PLAN.md` (beslut, research,
faser) och `design.md` (ursprunglig idé).

## Kärnan

- Logga var bilen är parkerad (telefonens GPS, ~10 m, medelvärde av flera mätningar).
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

## Utvecklingsloop

Se `PLAN.md` §1 och §12. Kort: `uv sync`, `uv run pytest -q`, `uv run uvicorn carhelper.app:app`,
`uv run python -m carhelper.cli ingest`.
