# Server runbook (Hostinger KVM 4, Ubuntu 24.04) — data pipeline

Everything below runs on the server as user `aravind`. Market data only; nothing here places orders.

## One-time setup
```bash
git clone git@github.com:aravindmb9691/options-engine.git && cd options-engine
cp .env.example .env && chmod 600 .env && nano .env   # KITE_API_KEY/SECRET, FYERS_APP_ID/SECRET_KEY,
                                                      # KITE_REDIRECT_URL, FYERS_REDIRECT_URL
mkdir -p data && docker compose build
```
Redirect URLs must match the apps exactly (Kite developer console; FYERS API dashboard →
**non-trading app**, permission "Historical data, Quotes and market data").

## Every trading morning (after 06:30 IST, before 09:00)
```bash
cd ~/options-engine
docker compose run --rm -it jobs login kite    # open URL on your phone/laptop, log in,
docker compose run --rm -it jobs login fyers   # paste the redirect URL back
docker compose run --rm jobs login status
```
The recorders wait (retrying every minute) until a token for today exists.

## Long-running services
```bash
docker compose up -d --build        # kite-ticks, fyers-ticks, fyers-chain
docker compose ps
docker compose logs -f --tail 50 kite-ticks
cat data/state/ticks/kite.heartbeat.json
```

## Daily NSE end-of-day update (crontab -e)
```cron
# 19:30 IST weekdays: NSE bhavcopy, indices, ban list, events, macro, universe (last 7 days)
30 19 * * 1-5 cd ~/options-engine && docker compose run --rm jobs backfill --from $(date -d '7 days ago' +\%F) >> data/state/cron.log 2>&1
```

## FYERS Prime: bulk history while subscribed
```bash
docker compose run --rm jobs fyers prefetch --from 2018-10-01          # expired options (resumable)
docker compose run --rm jobs fyers equities --file data/symbols_nifty500.txt --res D --from 2016-01-01
docker compose run --rm jobs fyers equities --file data/symbols_fo.txt --res 5 --from 2025-11-01
docker compose run --rm jobs status                                     # progress per source
```
Re-run any command after an interruption: completed chunks are skipped. If FYERS rate limits
are hit twice, the job stops for the day (to avoid FYERS' day-long block); re-run tomorrow.

## Disk
```bash
du -sh data/parquet/* | sort -h | tail
docker compose run --rm jobs ticks prune kite     # raw ticks older than 90 days (bars kept)
```
