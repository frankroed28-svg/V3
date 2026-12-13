# v3 Liquidation Hunter

**Kun papirpenge.** Ingen wallet, ingen nøgler og ingen kode, der kan sende en ordre. Starter med $500.

Se resultatet i [data/STATUS.md](data/STATUS.md). Det opdateres cirka hvert 5. minut.

Dashboard: https://frankroed28-svg.github.io/V3/ (siden ligger på branch `gh-pages`). Tryk på "15 min" øverst for 15-minutters forsøget.

## Sådan virker den

1. Lytter på tvangslukninger (likvidationer) i BTC, ETH, SOL, XRP, DOGE, HYPE og BNB fra OKX, Bybit, Binance og Gate.
2. En Hawkes-proces måler, om de kommer hurtigere og hurtigere: `λ(t) = μ + Σ α·e^(−β(t − tᵢ))`.
3. Ved en kaskade viser ordrebogen retningen: `OFI = (Q_bid − Q_ask) / (Q_bid + Q_ask)`.
4. Den regner sandsynligheden for op eller ned i Polymarkets 5-minutters marked og læser den rigtige ordrebog.
5. Den køber kun, hvis fordelen er mindst 2,25 cent pr. andel efter gebyr. Ellers gør den ingenting. Siden runde 3 handler den ikke kl. 18-24, ikke med mere end 200 sekunder tilbage, og kun når dens egen chance er mindst 10 point over prisen. Chancen er halvt modellens og halvt markedets, og prisen skal være 20-85 cent.
6. Handlen holdes til udløb og afregnes efter Polymarkets officielle resultat.

Fra 13/12 satser den fast 20 % af saldoen pr. handel og højst 60 % i alt (før: kvart Kelly, højst 2 % pr. handel og 5 % i alt). Er der ikke nok billige andele i ordrebogen, bliver handlen mindre.

## Ærligt talt

- Opslaget på X viser formlerne, men ikke indstillingerne. Tallene i `config.json` er mine startgæt og er ikke testet på historik.
- Prisen kommer fra OKX. Polymarket afgør på Chainlinks 60-sekunders gennemsnit, så tætte markeder kan falde anderledes ud.
- Børserne sender ikke alle likvidationer ud, og nogle kommer forsinket.
- Papirhandler er venligere end virkeligheden: ingen andre når at tage ordren først.

## Start og stop

- **Start:** sker af sig selv. Når en runde slutter, starter botten den næste. En vagt tjekker desuden, om den er gået i stå. Saldoen fortsætter.
- **Stop:** åbn Actions, vælg "v3 vagt", tryk ... og *Disable workflow*. Stop derefter kørslen af "v3 liquidation hunter" med *Cancel workflow*, så starter den ikke igen.
- **Nulstil:** slet `data/state.json`, mens botten er stoppet.

## 15-minutters forsøg

Kører ved siden af med egne $500 og egen saldo i `data15`. Samme regler, men den køber kun i rundens sidste 5 minutter. Se [data15/STATUS.md](data15/STATUS.md). Start igen ved at rette `START15`.

## Forsinkelses-forsøg

Kører ved siden af med egne $500 i `datalag`. Den jagter ikke kaskader. I de sidste 5-60 sekunder af en 5-minutters runde regner den ud, hvor sikkert udfaldet er ud fra gennemsnitsprisen indtil nu. Er den mindst 75 % sikker, og er Polymarkets pris mindst 4 cent lavere efter gebyr, køber den. Papirhandler er her ekstra venlige, for i virkeligheden er andre bots ofte hurtigere. Se [datalag/STATUS.md](datalag/STATUS.md).
