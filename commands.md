# Commands

Run everything from the project root (`C:\Users\nicol\programming_stuff\sig_trading`) in
PowerShell. `scripts\run_bot.bat` already uses the python of the `sigtrading` conda env.
For the other commands, activate the env first, once per terminal:

```powershell
conda activate sigtrading
```

Only **one** bot process at a time: the 100 requests/min limit is per API key, so a dry run
or the live tests must not run while the live bot is running.

---

## Stages at a glance

| Stage | What the bots do |
|---|---|
| 0 | No new orders at all (cancels still go out). Positions are held. |
| 1 | Main bot only: sizes ×0.10, at most 20 markets, takes only (no quotes), committed capital ≤ 25%. Arb bot off. |
| 2 | Sizes ×0.5, quoting on, all eligible markets, normal capital schedule. **Arb bot on** with its own 25% budget. |
| 3 | Full size, quoting, arb bot on. |

The stage is stored in `src/files/STAGE`. The bot never changes it by itself.

---

## Start the bot live

### Start live at stage 1
Starts the bot live and sets stage 1.

```powershell
scripts\run_bot.bat --live --stage 1
```

### Start live at stage 2
Starts the bot live at stage 2 (bigger sizes, quoting, arbitrage bot on).

```powershell
scripts\run_bot.bat --live --stage 2
```

### Start live at stage 3
Starts the bot live at full size.

```powershell
scripts\run_bot.bat --live --stage 3
```

### Start live with the stage already in the file
Starts the bot live and keeps whatever stage is in `src/files/STAGE` (missing file = stage 0).

```powershell
scripts\run_bot.bat --live
```

### Start live without the arbitrage bot
Same as above but the arbitrage bot is not started.

```powershell
scripts\run_bot.bat --live --stage 2 --no-arb
```

---

## Change the stage of the running bot
Run these from a **second terminal** while the bot is running. The bot picks up the new
stage on its next loop. The command writes the file and exits.

### Go to stage 0 (freeze: no new orders)
```powershell
scripts\run_bot.bat --stage 0
```

### Go to stage 1
```powershell
scripts\run_bot.bat --stage 1
```

### Go to stage 2
```powershell
scripts\run_bot.bat --stage 2
```

### Go to stage 3
```powershell
scripts\run_bot.bat --stage 3
```

---

## Dry runs (nothing is sent)
Real prices are read, the orders it would send are only written to the log. Stop the live
bot first.

### Dry run at stage 1 for 15 minutes
```powershell
scripts\run_bot.bat --dry-run --stage 1 --duration 900
```

### Dry run at stage 2 for 15 minutes (tests the arbitrage bot)
Look for `ARB candidate` / `ARB fired` lines in the log and no 429 errors.

```powershell
scripts\run_bot.bat --dry-run --stage 2 --duration 900
```

### Dry run with phone alerts
```powershell
scripts\run_bot.bat --dry-run --stage 1 --alerts
```

---

## Stop, kill and resume

### Normal stop
Press `Ctrl+C` in the bot's terminal. It cancels all its open orders and exits.

### Stop but keep the open orders
Start the bot with `--keep-orders`, then `Ctrl+C` leaves the resting orders in the book.

```powershell
scripts\run_bot.bat --live --stage 1 --keep-orders
```

### Kill switch (emergency)
Cancels every open order and pauses all bots (sends an urgent phone alert).

```powershell
scripts\run_bot.bat --kill
```

### Resume after a kill
Removes the pause file so the bots can trade again.

```powershell
python src/trading_bot.py resume
```

---

## Watch the bot

### Dashboard
Opens on http://localhost:8050. It only reads `src/files/bot_state.json`, never the API.

```powershell
python src/dashboard.py
```

### Dashboard on another port
```powershell
python src/dashboard.py --port 8060
```

### Follow the latest log
```powershell
Get-Content (Get-ChildItem src\files\logs\main_*.log | Sort-Object LastWriteTime | Select-Object -Last 1) -Wait -Tail 50
```

### Show only the arbitrage lines of the latest log
```powershell
Select-String -Path (Get-ChildItem src\files\logs\main_*.log | Sort-Object LastWriteTime | Select-Object -Last 1) -Pattern "ARB"
```

---

## Tests

### Offline tests (no API key, safe while the bot runs)
```powershell
python -m pytest -m offline
```

### Read-only live tests (stop the bot first)
```powershell
python -m pytest -m "not trading" -v
```

### Live order tests (places and cancels tiny real orders; stop the bot first)
```powershell
$env:SUPERMARKET_LIVE_TRADING = "1"; python -m pytest -m trading -v; Remove-Item Env:SUPERMARKET_LIVE_TRADING
```

### Test phone alerts
```powershell
python -m src.alerts test
```

---

## Other tools

### Kalshi quotes for every market
```powershell
python src/kalshi_quotes.py
```

### Relationship classes (races) from the market map
```powershell
python src/relationship_classes.py
```
