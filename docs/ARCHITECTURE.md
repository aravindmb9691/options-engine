# Architecture (as of 2026-12-09)

Status legend: ✅ built · 🟡 partly built · ⏳ planned

## 1. File architecture
```
options-engine/
├── CLAUDE.md · README.md · pyproject.toml · uv.lock · .env.example
├── Dockerfile · docker-compose.yml · .mcp.json · .github/workflows/ci.yml
├── config/              market · risk · strategies · signals · data · llm (.yaml)
├── docs/                SPEC · BUILD_PLAN · DATA · ARCHITECTURE · OPERATIONS
├── infra/               SERVER.md (runbook)
├── kb/                  playbook.md · research/strategy_evidence.md · sources/ (gitignored)
├── engine/              the Python package (to move to src/engine — see §4)
│   ├── data/       ✅ NSE · FYERS · Kite · ticks · store · schemas · manifest · login · CLI
│   ├── features/   🟡 signals.py
│   ├── risk/       ✅ rules.py (sizing 2.5%/₹20k, caps, no averaging/re-entry, safety exits)
│   ├── backtest/   🟡 gate.py (promotion gate)
│   ├── strategies/ 🟡 base.py · long_strangle.py
│   ├── execution/  🟡 broker.py (paper; Kite broker in M6)
│   └── models/ selector/ agent/ llm/ kb/ api/ bot/   ⏳
├── app/                 Streamlit v0
├── research/            notebooks / scratch (exploration only)
├── tests/               unit + data tests (fixtures, no network)
└── data/ (gitignored)   raw/ (bronze) · parquet/ (silver; gold later in parquet/derived/) · state/
```

## 2. Process architecture
```
                 ┌──────────── INGEST (adapters) ────────────┐
NSE archives ───►│ nse_* (daily, 19:30 cron)                  │
FYERS API ──────►│ fyers_history (on-demand + prefetch)       │──► data/raw     (immutable)
FYERS chain ────►│ fyers_chain (every 15 min)                 │──► data/parquet (pandera-validated)
Kite/FYERS WS ──►│ streams → ticks (09:00–15:35) → bars_1m    │──► data/state   (manifest, tokens)
                 └────────────────────────────────────────────┘
 Universe ─► Features/Signals ─► Selector ─► Strategy legs ─► RISK ENGINE ─► Approval ─► Execution
 (monthly)   (IV, RV−IV, events)  (matrix)    (plug-ins)      (sizing, caps)  (Telegram)  (paper → Kite)
 Backtester runs the SAME strategies + risk code; results → MLflow → promotion gate.
 Agent (LLM + KB) explains and proposes; it never sizes or places orders.
```
Runtime on the server (Docker Compose): always-on `kite-ticks`, `fyers-ticks`, `fyers-chain`;
one-off/cron `jobs` container for backfills, prefetch, bars, prune. See docs/OPERATIONS.md.

## 3. Validation against published practice (Dec 2026)
| Area | Ours | Reference | Verdict |
|---|---|---|---|
| Package layout | flat `engine/` | Python Packaging Guide: src layout prevents importing the uninstalled copy | 🟡 move to `src/` |
| Data layers | raw → validated parquet → derived | Databricks medallion: bronze/silver/gold | ✅; separate gold later |
| DS conventions | raw immutable, data gitignored, .env secrets, notebooks vs package | Cookiecutter Data Science | ✅ |
| Strategy flow | universe → signals → selector/strategy → risk → execution | QuantConnect LEAN algorithm framework | ✅ (risk engine owns sizing, by design) |
| Broker/data adapters | Broker protocol; Kite/FYERS modules | NautilusTrader ports & adapters | ✅; formalise MarketDataProvider |
| Backtest = live code | planned | NautilusTrader shared kernel for backtest/sandbox/live | ⚠️ enforce from M2 |
| Event bus | scheduled jobs + streams | NautilusTrader event-driven message bus | ✅ not needed for daily horizon |
| Live state store | Parquet + SQLite manifest | central cache/DB | ⏳ Postgres in M5 |
| Orchestration | cron + Typer + APScheduler | make / Prefect / Dagster | ✅ revisit if the job graph grows |

Sources: packaging.python.org/discussions/src-layout-vs-flat-layout ·
nautilustrader.io/docs/latest/concepts/architecture ·
quantconnect.com/docs/v2/writing-algorithms/algorithm-framework/overview ·
docs.databricks.com/aws/en/lakehouse/medallion · cookiecutter-data-science.drivendata.org

## 4. Refactor plan (M1.5) — prompt for Claude Code
> Branch `m1.5-arch`. Read docs/ARCHITECTURE.md and docs/OPERATIONS.md. In separate commits, tests green after each:
> 1. Move the package to src layout (`src/engine`); update pyproject (hatch packages), uv.lock,
>    Dockerfile, CI, pre-commit, CLAUDE.md layout, and any `python -m engine...` docs. No logic changes.
> 2. Add `engine/data/providers.py` with a `MarketDataProvider` protocol (quotes, option_chain,
>    candles, stream) and make the Kite and FYERS code implement it. No behaviour change; reuse tests.
> 3. Add to CLAUDE.md Non-negotiables: "Backtest and live call the same strategies/, risk/ and pricing
>    code; backtest/ must not duplicate strategy or risk logic."
> 4. Reserve `data/parquet/derived/` for gold tables (features, signals) from M4; document it in
>    docs/DATA.md. Do not move existing tables yet.
> 5. Add an "M1.5 · Architecture tidy-up" entry to docs/BUILD_PLAN.md pointing to this section, and
>    put the crontab from docs/OPERATIONS.md into infra/SERVER.md.
> Show the plan first; keep each step a reviewable commit.
