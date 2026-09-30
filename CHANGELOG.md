# CHANGELOG

## 2026-09-30
- [TICKET-019] Funzione `fair_value()` — unico punto che restituisce il fair value YES di un exchange; per ora prezzo Kalshi (mid bid/ask, altrimenti last, altrimenti None). `FairValue` accetta un `KalshiQuotes` condiviso e ha `many()`. 4 test offline. File: src/fair_value.py, tests/offline/test_fair_value_offline.py
- [TICKET-018] Quote Kalshi YES/NO per ogni mercato — `KalshiQuotes` legge `data/market_map.csv` e restituisce bid/ask YES e NO, last e size del mercato Kalshi equivalente per exchange id (`for_exchange`), market id (`for_market`) o tutti insieme (`all`, una chiamata bulk ogni 100 ticker), con cache `ttl`. `python src/kalshi_quotes.py` stampa la tabella. 6 test offline. File: src/kalshi_quotes.py, tests/offline/test_kalshi_quotes_offline.py
- [TICKET-017] Mappa Super Market → Kalshi (parte 1) — `data/build_market_map.py` legge i 237 mercati del torneo e le event Kalshi aperte (API pubblica), abbina per gara/stato/distretto/partito dal titolo (i ticker Kalshi non sono affidabili: SENATELA-26 è il Kentucky, GOVPARTYNH-28 è il 2026) e scrive `data/market_map.csv`. 237/237 abbinati; colonna `polymarket_id` ancora vuota. File: data/build_market_map.py, data/market_map.csv
- [TICKET-016] Stato dell'inventario salvato su disco — `InventoryManager` salva posizioni, ordini, classi e limiti in `src/files/inventory.pkl` (pickle, scelto con benchmark sulla velocità di lettura) dopo ogni report e sync, e li ricarica all'avvio. 5 nuovi test offline; i test usano un file temporaneo. File: src/inventory.py, tests/conftest.py, tests/offline/test_inventory_offline.py, .gitignore
- [TICKET-001] Setup repository e gestione ticket — creati ROADMAP.md e CHANGELOG.md dalle note in `text-files/`, `.gitignore` esclude anche `__pycache__/` e `.pytest_cache/`, primo commit. File: ROADMAP.md, CHANGELOG.md, .gitignore, text-files/progress.md
- Revisione del client contro `text-files/API-docs.md` — `get_prices` spezza liste oltre 100 id; `get_price_history`/`get_trades` con `from_`; `list_exchanges`, `get_relationships`, `get_relationship_graph` usano il torneo del client; risposta non-JSON → `INVALID_RESPONSE`; lettura di `priceLimit`; fill NO con `quantity` negativa contati in valore assoluto. File: src/supermarket_client.py
- Posizioni lette secondo i docs (`quantity` con segno +YES/−NO): `get_position`, `close_position` e il sync dell'inventario ora vedono le posizioni. File: src/supermarket_client.py, src/inventory.py
- Realtime: rilevamento dei batch persi da `payload.delivery.revision`/`previousRevision`. File: src/supermarket_realtime.py

## 2026-09-29
- Run dei test di trading — nessun ordine possibile: `midterm-elections` è `draft` fino al 2026-10-01 16:00 UTC. I test di ordini ora controllano stato/date del torneo e fanno skip. Confermati dal live: formato di errore batch (422, `data.error`), errore multi-leg (403 con `details.leg`), campi del torneo (saldo iniziale 100.000). File: tests/test_05_orders.py, tests/test_06_executor_inventory.py, src/executor.py
- Executor unico per tutti i bot, InventoryManager (inventario per contratto e per classe, `max_exposure`, sync REST), feed WebSocket, suite di test offline e live. File: src/executor.py, src/inventory.py, src/supermarket_realtime.py, tests/

## 2026-09-27
- Client REST `SuperMarket` e primi test live (auth, market data, portfolio). File: src/supermarket_client.py, tests/test_01..03_*.py
