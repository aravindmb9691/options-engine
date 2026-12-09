# Operations: backfill, schedule, secrets, processes

## Backfill = one-time catch-up, then small daily increments
| Step | Command (on the server) | When | Duration |
|---|---|---|---|
| 1. NSE history + universe | `docker compose run --rm jobs backfill --from 2018-01-01` | once, evening/weekend | several hours (~1 req/s to NSE); resumable |
| 2. FYERS expired options (Prime) | `docker compose run --rm jobs fyers prefetch --from <year>-01-01 --to <year>-12-31`, newest year first, back to 2022 | once per year of history, evenings | ~6–8 h per year; resumable |
| 3. Equity candles (volatility) | `docker compose run --rm jobs fyers equities --file data/symbols_fo.txt --res 5 --from 2025-01-01` | once | ~1–2 h |

All steps skip work already done (manifest), so interrupting and re-running is safe.
Run heavy jobs outside 09:00–15:40 so they don't compete with the live recorders.

## Daily / periodic schedule (IST)
| Time | What | How |
|---|---|---|
| 06:30–08:50 | Kite + FYERS login (tokens expire every morning) | `docker compose run --rm -it jobs login kite` / `login fyers` |
| 09:00–15:35 | Tick recorders (Kite, FYERS) | always-on services `kite-ticks`, `fyers-ticks` |
| 09:15–15:30, every 15 min | FYERS option-chain snapshots (IV/greeks) | always-on service `fyers-chain` |
| 15:35 | 1-minute bars from ticks; prune raw ticks older than 90 days | automatic at session end |
| 19:30 Mon–Fri | NSE incremental: bhavcopy, CM, indices/VIX, ban list, events, macro, universe | cron → `jobs backfill --from <7 days ago>` |
| Wednesday 21:15 | Prefetch recently expired contracts | cron → `jobs fyers prefetch --from <40 days ago>` |
| 23:30 daily | Backup: data/state + ticks + bars → Cloudflare R2 | cron (added in M9) |

### crontab (server, user aravind)
```cron
30 19 * * 1-5 cd ~/options-engine && docker compose run --rm jobs backfill --from $(date -d '7 days ago' +\%F) >> data/state/cron.log 2>&1
15 21 * * 3   cd ~/options-engine && docker compose run --rm jobs fyers prefetch --from $(date -d '40 days ago' +\%F) >> data/state/cron.log 2>&1
```
After FYERS Prime ends, expired-F&O intraday is limited to 10 requests/day, so the weekly prefetch
fills slowly; renew Prime for a month whenever a larger gap needs filling.

## Secrets
| Secret | Where | Notes |
|---|---|---|
| Kite API key/secret, FYERS app id/secret, Anthropic key, Telegram token | `~/options-engine/.env` on the server (chmod 600); a separate `.env` on the Mac for development | gitignored; passed to containers via `env_file`; never in code, chat, logs or screenshots; keep a copy in a password manager |
| Daily access tokens | `data/state/tokens/kite.json`, `fyers.json` (chmod 600) | written by `login`; expire each morning; gitignored (under data/) |
| GitHub | SSH key per machine (`~/.ssh/id_ed25519`) | no tokens in the repo |

Use separate API keys for the Mac and the server where the broker allows it, so one can be revoked alone.

## Processes (separate on purpose)
- Long-running services (own containers, `restart: unless-stopped`): `kite-ticks`, `fyers-ticks`,
  `fyers-chain`; later `api`, `bot`, `worker`, `postgres`.
- Batch jobs (one-off `jobs` container that exits when done): backfill, prefetch, equities, bars,
  prune, login.
- They share only the `./data` volume; the SQLite manifest (WAL mode) lets jobs and services run
  at the same time.
- A crash in a backfill can never stop tick recording, and vice versa.
