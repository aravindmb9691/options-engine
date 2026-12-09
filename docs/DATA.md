# Data sources and tables

| Table (data/parquet/…) | Source | Granularity | Command |
|---|---|---|---|
| options_eod, futures_eod | NSE F&O bhavcopy | daily, 2018→ | `bhavcopy`, `backfill` |
| equity_eod, index_eod, vix | NSE CM bhavcopy, index closes | daily | `cm`, `indices` |
| fo_ban, board_meetings, announcements | NSE | daily / by announcement time | `banlist`, `events` |
| universe | derived (point-in-time top-N) | monthly | `universe` |
| macro | yfinance, FRED | daily, with available_date | `macro` |
| **candles_<res>/sym=<FYERS symbol>** | **FYERS history / expired F&O** | 1-min … daily; OI; IV+greeks for expired options | `fyers candles`, `fyers equities`, `fyers prefetch` |
| **chain_snapshots_fyers** | FYERS option chain | every 15 min; bid/ask, OI, IV, greeks | `fyers chain --loop` |
| chain_snapshots | Kite quotes | every 15 min; bid/ask, OI | `snapshot loop` |
| **ticks_kite**, **ticks_fyers** | Kite WebSocket (full: OI + depth), FYERS socket (no OI) | every tick, 09:00–15:35 | `ticks record kite|fyers` |
| **bars_1m** | built from ticks | 1 minute | automatic at session end; `ticks bars` |

## On-demand candles (Python)
```python
from datetime import date
from engine.data.common import Paths
from engine.data.store import Store
from engine.data.manifest import Manifest
from engine.data.fyers_api import FyersApi
from engine.data.fyers_history import get_candles

paths = Paths.default(); store = Store(paths); man = Manifest(paths.state / "manifest.sqlite")
api = FyersApi.from_env(paths)                       # or None for cache-only
spot = get_candles(api, store, man, "NATIONALUM", "15", date(2025, 11, 1), date(2026, 11, 9))
opt  = get_candles(api, store, man, "NSE:NATIONALUM25OCT330CE", "5", date(2025, 9, 1),
                   date(2025, 10, 28), expired=True, greeks=True)
```
Only missing chunks are requested; everything else comes from Parquet. Chunks touching the
last 2 days are refreshed once per day.

## Limits worth knowing
- FYERS Prime: ~10 req/s, 500/min, 500k/day (we pace at 8/400/400k). Standard: 5/s, 50/min,
  5k/day, expired-F&O intraday only 10 requests/day, intraday history 1 year, 100 socket symbols.
- Exceeding FYERS' per-minute limit >3 times blocks the user for the day; the client stops at 2.
- Kite: no history for expired options (hence the tick recorder); WebSocket ~3,000 instruments per
  connection.
- FYERS' SDK drops OI from its WebSocket feed; use Kite ticks or FYERS candles for OI.
