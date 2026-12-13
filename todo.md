

## TODO

## Done

- **"Bilen har flyttats" borttagen** (2026-12-13): knappen på /app är borta. Att logga en ny
  parkering stänger den förra automatiskt, och rutten `/app/avsluta` finns kvar för API-vägen.

- **Manuell pin-loggning** (2026-12-13): två knappar under kartan — "Parkera här och nu (GPS)"
  och "Placera pin (manuell loggning)". Pin-knappen scrollar kartan till toppen, visar
  "Tryck på kartan för att placera pin" och armerar ett tryck; nästa tryck sätter nålen och
  öppnar gatusidefrågan med tidsfälten. Panelen dimmar inte kartan i det läget och är kortare,
  så nålen syns medan man svarar — även när GPS:en faller tillbaka till nål.
- **Helskärm för kartan** (2026-12-13): ⛶ uppe till höger (Esc eller ✕ stänger), och kartan är
  större i normalläge (320 px / 50vh i stället för 250 px / 40vh).
- **Boendeparkeringen syns på kartan** (2026-12-13): de gator där bilens boendekod gäller ritas
  som ett violett band under regellinjerna, med en förklaring i tecknet ("GK-Z"). Bara
  sektioner vars `area_codes` innehåller bilens kod skickas (`layer=permit`).
