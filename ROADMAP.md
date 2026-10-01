# ROADMAP

Ticket aperti. Fonti: `text-files/progress.md`, `text-files/ideas.txt`, `text-files/API-docs.md`.
I ticket completati vengono spostati in CHANGELOG.md.

## [TICKET-031] Fattore di stato nell'approssimazione della reservation price
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-10-01
- **Descrizione:** la simulazione ora ha un errore di stato condiviso (sd 3,7) oltre a quello nazionale; l'approssimazione a un fattore di `reservation_price` (usata quando si tengono contratti non House) non lo vede, e per distretti dello stesso stato sbaglia r fino a ~0,0014 contro penalità di ~0,002. Aggiungere un termine di stato (C_ij += cov di stato per distretti dello stesso stato) o usare la covarianza simulata per la parte House anche con posizioni miste.
- **Note:** con sole posizioni House si usa già la covarianza simulata, quindi oggi il problema riguarda solo portafogli misti. Test 6b confronta solo coppie di stati diversi.

## [TICKET-035] Calendario del capitale e deleveraging pre-elezioni
- **Stato:** Da fare
- **Priorità:** Alta
- **Creato:** 2026-10-01
- **Descrizione:** in `src/capital.py` sostituire i limiti fissi per fase con un cap sul capitale impegnato che dipende dal tempo (80% fino al 1/11 00:00 ET, poi lineare fino al 60% alle 18:00 ET del 3/11, 95% fino alla chiusura delle 12:00 ET del 4/11; sempre 5.000 liberi). Quando l'impegnato supera il cap: vendere prima le posizioni convergenti in utile, poi quelle con meno edge residuo per SUSQie, con limit al reservation price senza attraversare lo spread; solo nelle ultime 6 ore prima delle 18:00 ET del 3/11 attraversare con slippage massimo 0,02 dal fv. Mai vendere per liberare cash una posizione con edge residuo per SUSQie sopra la mediana (log se blocca). Check giornaliero di liquidità (quanto si vende entro 0,02 dal fv con la profondità SIG) con warning se non basta per il calendario.
- **Note:** dipende da TICKET-003 (`remaining_edge`, `converged`, P&L non realizzato).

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
- **Note:** dipende da TICKET-004. Da collegare: `TradingBot` (TICKET-034) con `BlendedFairValue`, `FactorModel`, `CapitalManager.refresh()` periodico. Sorgente dei book SIG risolta in TICKET-025: `SigBooks` + `RateLimiter` (bulk `GET /exchanges/prices`, 3 richieste per tutti i 237 mercati). Tutto ciò che chiama l'API deve girare nel processo di `src/main.py` con un solo limiter; la dashboard legge `src/files/bot_state.json`, che va scritto ogni 30 s.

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
- **Stato:** Bloccato
- **Priorità:** Media
- **Creato:** 2026-09-30
- **Descrizione:** costruire le classi di `InventoryManager` (con segni ±1) dalle relazioni dell'API invece di `assign_class` a mano.
- **Note:** serve prima vedere il formato reale della risposta (TICKET-002). Il cap di capitale per classe (TICKET-033, 8.000 / 12.000) usa queste classi. Soluzione provvisoria fatta il 2026-10-01: `src/relationship_classes.py` costruisce le classi dalla mappa dei mercati (una classe per gara: D +1, R −1, Independent 0 = niente netting ma capitale nel cap di classe), 117 classi, nessun mercato non assegnato. Resta: sostituirla (o confrontarla) con `GET /relationships` quando il formato è verificato.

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
