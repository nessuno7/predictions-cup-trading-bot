# ROADMAP

Ticket aperti. Fonti: `text-files/progress.md`, `text-files/ideas.txt`, `text-files/API-docs.md`.
I ticket completati vengono spostati in CHANGELOG.md.

## [TICKET-041] Backup: repo GitHub privato come remote
- **Stato:** Bloccato
- **Priorità:** Alta
- **Creato:** 2026-10-01
- **Descrizione:** creare un repo GitHub PRIVATO, aggiungerlo come remote e fare push di tutti i commit; `.gitignore` deve escludere chiavi API, `.env`, inventory `*.pkl`, log e il `.npz` grande.
- **Note:** `.gitignore` fatto. `gh` non è installato: serve l'URL di un remote da Nicola. La storia git è già pulita (nessuna chiave, pkl, npz o log mai committati).


## [TICKET-051] Comprare YES quando si hanno NO: vendere prima i NO
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-10-01
- **Descrizione:** `market_plan()` in `src/trading_bot.py` riceve solo `held_yes`. Il lato vendita è già giusto (`_sell` vende le YES detenute prima di comprare NO), ma il lato acquisto (take a ask e quote bid) compra sempre YES anche se si hanno NO. Si crea una coppia YES+NO che blocca capitale fino alla risoluzione (rischio nullo, nessun rendimento) e riduce l'headroom del cap. Simmetrico a `_sell`: con NO detenute, vendere NO (`side="no", action="sell"`, stesso prezzo YES) fino alle quote detenute.
- **Note:** da una review esterna (punto 4: il lato vendita era già corretto, il problema è quello opposto). Verificare live se SIG compensa da solo le coppie YES+NO (TICKET-002). `src/trading_bot.py` è in modifica nell'altra sessione: coordinarsi prima.

## [TICKET-052] sigma_N in funzione dei giorni alle elezioni
- **Stato:** Da fare
- **Priorità:** Bassa
- **Creato:** 2026-10-01
- **Descrizione:** `sigma_N` = 3,40 fisso (RMSE generic ballot pooled sui bin 0-60 giorni). Usare il bin dei giorni rimanenti da `eda_results.json` (midterm pooled: 31-60 giorni 2,89, 8-30 giorni 2,23, 0-7 giorni 1,94; 538: 3,74 / 3,20 / 2,93). L'errore dei sondaggi verso il risultato NON va a zero il giorno delle elezioni, quindi niente scala sqrt(giorni/33) a zero: l'incertezza si risolve solo con i risultati, già gestita da beta = 0 per le gare chiamate di notte.
- **Note:** da una review esterna (punto 3, valido in parte). Tocca `load_sigma_n` / `FactorModel` in `src/factor_exposure.py`; i beta market-implied usano sigma per ufficio, non sigma_N.

## [TICKET-037] Watchdog dei task in main
- **Stato:** Da fare
- **Priorità:** Alta
- **Creato:** 2026-10-01
- **Descrizione:** `main.run()` aspetta solo il segnale di stop: se il task executor o inventory muore, i bot continuano a mettere ordini in coda o a quotare con posizioni vecchie. Controllare `done()` e l'età dell'heartbeat di ogni loop; in caso di guasto cancel-all e uscita.
- **Note:** dal report `text-files/readiness_report.md` (punto 4).

## [TICKET-038] Alert su crash, kill e watchdog
- **Stato:** Da fare
- **Priorità:** Alta
- **Creato:** 2026-10-01
- **Descrizione:** notifica (telefono/email) quando il processo esce, scatta il kill switch o il watchdog, i feed esterni sono tutti stale o arrivano 429. Disattivare la sospensione del PC; valutare una VM sempre accesa per election night.
- **Note:** report punto 6.

## [TICKET-039] Fill simulati nel dry run
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-10-01
- **Descrizione:** `DryRunClient` tiene gli ordini finti aperti per sempre, quindi il percorso fill → posizione → P&L → capitale → deleverage non è mai stato eseguito end-to-end. Aggiungere un simulatore di fill (fill quando il book SIG passa il nostro prezzo).
- **Note:** report punto 7. Alternativa: primo live a size ridotta.

## [TICKET-040] Capitale bloccato dalle quote resting
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-10-01
- **Descrizione:** nel dry run delle 06:19 UTC: 399 ordini resting, 79.700 impegnati su un cap di 80.000, 0 posizioni. Le quote 500×2 su ~200 mercati riempiono il cap e ogni take deve prima cancellare quote. Quotare solo dove l'edge o lo spread lo giustificano, oppure un cap sul collaterale delle quote.
- **Note:** report punto 8; i numeri cambiano se `cash_excludes_resting` risulta True (TICKET-002).

## [TICKET-031] Fattore di stato nell'approssimazione della reservation price
- **Stato:** Da fare
- **Priorità:** Media
- **Creato:** 2026-10-01
- **Descrizione:** la simulazione ora ha un errore di stato condiviso (sd 3,7) oltre a quello nazionale; l'approssimazione a un fattore di `reservation_price` (usata quando si tengono contratti non House) non lo vede, e per distretti dello stesso stato sbaglia r fino a ~0,0014 contro penalità di ~0,002. Aggiungere un termine di stato (C_ij += cov di stato per distretti dello stesso stato) o usare la covarianza simulata per la parte House anche con posizioni miste.
- **Note:** con sole posizioni House si usa già la covarianza simulata, quindi oggi il problema riguarda solo portafogli misti. Test 6b confronta solo coppie di stati diversi.

## [TICKET-002] Verificare i parser sul live appena apre il torneo
- **Stato:** Bloccato
- **Priorità:** Alta
- **Creato:** 2026-09-30
- **Descrizione:** all'apertura seguire `scripts/live_check.md` (comandi esatti e cosa verificare, pronta dal 2026-10-01): eseguire `SUPERMARKET_LIVE_TRADING=1 python -m pytest -m trading` e sistemare i parser che falliscono. Da verificare: risposta batch in caso di successo (dove sta `orderId`), `orderId` nei fill/order update WebSocket e valori di `status`, un order id per gamba nelle multi-leg, nomi dei campi di posizioni/ordini usati da `InventoryManager.sync()`, nome evento e payload del canale relationship-violation, formato di `GET /relationships` (per sostituire le classi provvisorie di TICKET-008), formato di `bookDirty[]` sul canale `tournament:{id}`, oggetto `delivery` nei broadcast, segno di `quantity` su posizioni e fill, `priceLimit` sugli ordini, se gli ordini contano nello stesso budget del rate limit (TICKET-025), se il saldo esclude già gli ordini resting.
- **Note:** il torneo `midterm-elections` è `draft` fino al 2026-10-01 16:00 UTC; prima ogni ordine dà `403 "Tournament has not started yet"`. Nuovi campi isolati da verificare (TICKET-033/003): tutti i nomi dei campi di Position e Fill sono in `POSITION_FIELDS` / `FILL_FIELDS` di `src/supermarket_client.py`; `position_costs_by_side()` legge `lots` (side, quantity, entryPrice), poi `costBasis`, poi `avgCost`; `NO_COST_IS_YES_PRICE` (avgCost / entryPrice di una posizione NO sono prezzo YES o prezzo pagato per la quota NO?); il prezzo del fill (`price`) è preso come prezzo YES; `CONFIG["cash_excludes_resting"]`: se il saldo di `get_available_balance()` esclude già il collaterale degli ordini resting, metterlo a True. Checklist: `scripts/live_check.md`. Bot di arbitraggio (TICKET-004): `src/arb_bot.py` è solo uno scheletro, `VIOLATION_EVENT` e `legs_from_violation()` restano da scrivere quando si vedono nome evento e payload delle violazioni.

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
- **Note:** i valori di default in `src/fair_value.py` sono una prima stima, non tarati. Regola d'uso: tradare solo se |prezzo SIG − fv_prob| supera lo spread SIG più la banda di incertezza; allargare le quote dopo un flag di salto. Da TICKET-007/029: `quote_spread` in `src/factor_exposure.py` è una costante (0,02) da sostituire con un modello di spread; γ è tarato sullo spread mediano Kalshi/Polymarket (1¢), da rifare sui book SIG dopo l'apertura; scegliere E_MAX (`set_limit("NATIONAL", ...)`). Regola di trading implementata in TICKET-034 (`src/trading_bot.py`), E_MAX = 4.000 e γ = 2,5e−5 scelti. Parte (1) fatta il 2026-10-01 (vedi CHANGELOG): testo Info letto (risultati certificati, fusion), Georgia e controllo delle camere confermati da Nicola: nessun mercato escluso. Restano: (2) taratura di Q, R, k e staleness su snapshot registrati; modello di spread al posto di `quote_spread`.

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
