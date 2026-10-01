# ROADMAP

Ticket aperti. Fonti: `text-files/progress.md`, `text-files/ideas.txt`, `text-files/API-docs.md`.
I ticket completati vengono spostati in CHANGELOG.md.

## [TICKET-031] Fattore di stato nell'approssimazione della reservation price
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-10-01
- **Descrizione:** la simulazione ora ha un errore di stato condiviso (sd 3,7) oltre a quello nazionale; l'approssimazione a un fattore di `reservation_price` (usata quando si tengono contratti non House) non lo vede, e per distretti dello stesso stato sbaglia r fino a ~0,0014 contro penalità di ~0,002. Aggiungere un termine di stato (C_ij += cov di stato per distretti dello stesso stato) o usare la covarianza simulata per la parte House anche con posizioni miste.
- **Note:** con sole posizioni House si usa già la covarianza simulata, quindi oggi il problema riguarda solo portafogli misti. Test 6b confronta solo coppie di stati diversi.

## [TICKET-025] Rate limiter lato client per l'API Super Market
- **Stato:** Da fare
- **Priorità:** Alta
- **Creato:** 2026-09-30
- **Descrizione:** oggi `SuperMarket.request` reagisce solo dopo un 429 e poi dorme `Retry-After` (60 s) fino a 4 volte: un burst può bloccare tutti i thread, cancel compresi, per minuti. Serve un limiter condiviso che faccia aspettare le richieste prima del limite, con una riserva per i cancel.
- **Note:** misure del 2026-09-30 (`GET /account`, una connessione keep-alive): **100 richieste per finestra fissa di 60 s**, la finestra parte dalla prima richiesta (non allineata al minuto) e si azzera tutta insieme: sbloccato a +60,2 s dall'inizio anche se il 429 diceva `Retry-After: 60` 40 s prima; seconda raffica di nuovo 100. Nessun header `X-RateLimit-*` sulle risposte 200. Limite per API key (docs §4), quindi dashboard, inventory, executor e bot si dividono lo stesso budget anche se girano in processi diversi. Da verificare dopo l'apertura: se gli ordini contano nello stesso budget (probabile), se gli endpoint hanno limiti diversi. Realtime: `POST /realtime/token` costa 1 richiesta ogni 3 h; **max 100 canali per connessione WebSocket** (`ChannelRateLimitReached: Too many channels` al 101°), quindi i 237 `market:{id}` non ci stanno in una connessione: usare `tournament:{id}` (joinato ok) o più connessioni. `market_batch` manda solo `bookDirty[]`, non il book: ogni refresh del book costa una REST.

## [TICKET-002] Verificare i parser sul live appena apre il torneo
- **Stato:** Bloccato
- **Priorità:** Alta
- **Creato:** 2026-09-30
- **Descrizione:** eseguire `SUPERMARKET_LIVE_TRADING=1 python -m pytest -m trading` e sistemare i parser che falliscono. Da verificare: risposta batch in caso di successo (dove sta `orderId`), `orderId` nei fill/order update WebSocket e valori di `status`, un order id per gamba nelle multi-leg, nomi dei campi di posizioni/ordini usati da `InventoryManager.sync()`, nome evento del canale relationship-violation, oggetto `delivery` nei broadcast, segno di `quantity` su posizioni e fill, `priceLimit` sugli ordini.
- **Note:** il torneo `midterm-elections` è `draft` fino al 2026-10-01 16:00 UTC; prima ogni ordine dà `403 "Tournament has not started yet"`. Nuovi campi isolati da verificare (TICKET-033): `position_cost()` in `src/supermarket_client.py` legge `costBasis` / `avgCost` (avgCost di una posizione NO è prezzo YES o NO?); `CONFIG["cash_excludes_resting"]`: se il saldo di `get_available_balance()` esclude già il collaterale degli ordini resting, metterlo a True. Il costo dai fill usa il nostro prezzo limite, non il prezzo del fill.

## [TICKET-003] Controllo "già in profitto": cost basis e mark-to-market
- **Stato:** Da fare
- **Priorità:** Alta
- **Creato:** 2026-09-30
- **Descrizione:** per ogni contratto tenere quote e costo totale pagato (YES e NO separati), aggiornarli a ogni fill (sulle vendite togliere il costo in proporzione alle quote vendute, non il ricavato) e calcolare: P&L realizzato, P&L non realizzato valutato al best bid, profitto bloccato dalle coppie YES+NO (pagano 1$). Segnalare le posizioni già in profitto al netto delle fee. Da `ideas.txt`: "bought 0.50$ share, now at 0.60$".
- **Note:** `Position` (API-docs §schemi) ha già `avgCost`, `costBasis`, `currentPrice`, `unrealizedPnl` e `lots {side, quantity, entryPrice}`: `sync()` può leggere il costo da lì invece di perderlo. `quantity` è netto (+YES/−NO), quindi verificare se l'exchange compensa YES e NO da solo. `_apply_fill` oggi scarta il prezzo del fill.

## [TICKET-004] Strategy bot: classe base + bot di arbitraggio sulle relazioni
- **Stato:** Da fare
- **Priorità:** Alta
- **Creato:** 2026-09-30
- **Descrizione:** classe base per i bot (legge dati REST, crea `OrderRequest` con tutti i dati per la chiamata, attende la risposta dell'executor per decidere il passo dopo). Primo bot: reagisce alle violazioni di relazione, chiama `max_exposure` e invia.
- **Note:** l'executor inoltra solo ordini, non dati di mercato né violazioni: o il bot usa un suo `RealtimeFeed`, o si aggiunge quel routing.

## [TICKET-005] Script main
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** script che collega client, executor, inventory, bot, logging e shutdown pulito.
- **Note:** dipende da TICKET-004. Da collegare: `TradingBot` (TICKET-034) con `BlendedFairValue`, `FactorModel`, `CapitalManager.refresh()` periodico e una sorgente dei book SIG che non costi una REST per mercato a ogni loop (`sig_book` di default = `get_best_bid_ask`, 1 richiesta per mercato: con ~236 mercati non sta nei 100/min di TICKET-025).

## [TICKET-021] Polymarket per le gare dell'Alaska
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-09-30
- **Descrizione:** 4 mercati senza Polymarket in `data/market_map.csv`: Alaska Governor e Alaska Senate, D e R (sm 368, 369, 377, 378). Su Polymarket queste gare hanno solo mercati per candidato (primarie top-4), e Kalshi dà solo il partito, quindi il nome non si ricava in automatico.
- **Note:** decidere a mano quale candidato rappresenta ciascun partito (es. Senate: Mary Peltola D, Dan Sullivan R) oppure sommare i candidati dello stesso partito. `alaska-governor-election-winner` ha 22 candidati.

## [TICKET-023] Taratura del fair value e controllo delle regole di risoluzione
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** prima di tradare sul fair value di TICKET-022: (1) confermare che le regole di risoluzione di Kalshi e Polymarket coincidono con la tab "Info" del mercato SIG, altrimenti escludere o correggere la venue; (2) registrare snapshot dei book e scegliere `Q`, scala di `R`, `k` e soglia di staleness rigiocandoli.
- **Note:** i valori di default in `src/fair_value.py` sono una prima stima, non tarati. Regola d'uso: tradare solo se |prezzo SIG − fv_prob| supera lo spread SIG più la banda di incertezza; allargare le quote dopo un flag di salto. Da TICKET-007/029: `quote_spread` in `src/factor_exposure.py` è una costante (0,02) da sostituire con un modello di spread; γ è tarato sullo spread mediano Kalshi/Polymarket (1¢), da rifare sui book SIG dopo l'apertura; scegliere E_MAX (`set_limit("NATIONAL", ...)`). Regola di trading implementata in TICKET-034 (`src/trading_bot.py`), E_MAX = 4.000 e γ = 2,5e−5 scelti. Restano: (1) regole di risoluzione; (2) taratura di Q, R, k e staleness su snapshot registrati; modello di spread al posto di `quote_spread`.

## [TICKET-006] Fair value da Kalshi/Polymarket + EDA
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** studiare i mercati equivalenti (governatore, senato, distretti D/R) su Kalshi e Polymarket e creare un riferimento di fair value via API. In aggiunta, stimare il fair value dai dati correnti e da un'EDA sui prezzi passati (`get_price_history`). Trovare un modo per avere i dati in tempo reale.

## [TICKET-008] Classi di relazione automatiche da GET /relationships
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** costruire le classi di `InventoryManager` (con segni ±1) dalle relazioni dell'API invece di `assign_class` a mano.
- **Note:** serve prima vedere il formato reale della risposta. Il cap di capitale per classe (TICKET-033, 8.000 / 12.000) usa queste classi: finché non sono assegnate ogni contratto è una classe a sé e il cap vale per contratto.

## [TICKET-009] Wrapper per gli endpoint mancanti
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** `GET /tournaments/{slug}/markets`, `GET /tournaments/{slug}/markets/{id}` (ha `overround` e `hasArbitrageOpportunity`, utile per l'arbitraggio), `/tournaments/{slug}/seasons`, `/tournaments/{slug}/me/smart-score`.

## [TICKET-010] relationshipConstraint sulle multi-leg
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** supportare `relationshipConstraint` (uuid di una relazione attiva a cui devono appartenere tutte le gambe). Verificare la regola "una gamba per exchange per torneo": `test_multi_leg` mette YES e NO sullo stesso exchange.

## [TICKET-011] Parametri di query mancanti
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-09-30
- **Descrizione:** `get_pnl(period=)` (ora sempre "quarter"), `list_tournaments(status, limit, offset, marketId)`, leaderboard (`period, limit, offset, groupId, season, sort`).

## [TICKET-012] Paginazione a offset
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-09-30
- **Descrizione:** `/tournaments`, `/tournaments/{slug}/leaderboard` e `/leaderboards` paginano per `offset`, ma `paginate()` segue solo i cursor. `get_transactions`/`get_settlements` restituiscono solo la prima pagina.

## [TICKET-013] Canale realtime tournament:{tournament_id}
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-09-30
- **Descrizione:** helper `subscribe_tournament` e classificazione dei suoi eventi (ora etichettati `other`).

## [TICKET-014] expirationDate sugli ordini
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-09-30
- **Descrizione:** supportare una data ISO-8601 futura sugli ordini limit (solo limit) in `place_order`, batch e multi-leg.
- **Note:** ancora da decidere se serve.

## [TICKET-015] Controlli di rischio (opzionale)
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-09-30
- **Descrizione:** kill switch automatico e limiti globali.
- **Note:** non richiesto per ora. Kill switch manuale fatto in TICKET-034 (`python src/trading_bot.py kill` / `resume`); resta quello automatico.
