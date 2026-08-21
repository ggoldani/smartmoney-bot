# AGENTS.md — SmartMoney Bot

Bot Telegram de alertas crypto (multi-symbol: BTCUSDT, PAXGUSDT, etc).
Alertas: RSI | Breakouts | Divergência RSI | Resumo Diário (Fear & Greed) | BB Trend.

**Stack:** Python 3.13+ (async) | SQLite + SQLAlchemy | Binance WS | python-telegram-bot 21.x | APScheduler | loguru | pytest (372 tests, 95%+ coverage)

---

## Skill System (carregar contexto sob demanda)

Este repo usa um sistema de **skills/workflows** para carregar apenas o contexto relevante por tarefa.

**Entry point:** `skills/smartmoney-bot/SKILL.md`

### Routing rápido

| Se a tarefa envolve... | Workflow |
|------------------------|----------|
| Indicadores (RSI, Breakout, Divergence) | `skills/smartmoney-bot/workflows/indicators/SKILL.md` |
| Alert engine, regras, daily summary | `skills/smartmoney-bot/workflows/engine/SKILL.md` |
| Binance WS/REST, Fear & Greed, Telegram API | `skills/smartmoney-bot/workflows/datafeeds/SKILL.md` |
| Templates PT-BR, formatter, throttle | `skills/smartmoney-bot/workflows/notif/SKILL.md` |
| SQLAlchemy, models, queries, cleanup | `skills/smartmoney-bot/workflows/storage/SKILL.md` |
| Config YAML, env vars, thresholds, symbols | `skills/smartmoney-bot/workflows/config/SKILL.md` |
| Testes pytest, coverage | `skills/smartmoney-bot/workflows/tests/SKILL.md` |
| Build Docker, deploy VPS, release | `skills/smartmoney-bot/workflows/deploy/SKILL.md` |

**Cross-cutting (2+ módulos):** carregar todos os workflows relevantes + review final unificado.

### Reference docs
- `skills/smartmoney-bot/reference/routing-matrix.md` — matriz task → workflow
- `skills/smartmoney-bot/reference/role-contracts.md` — contratos de role e boundaries

---

## Constraints hard (sempre aplicar)

- **async/await** em todo I/O (nunca síncrono em funções async)
- **loguru** para logging (nunca `print`)
- **SQLAlchemy ORM** (nunca raw SQL)
- **Type hints** em todas funções
- **90%+ coverage** nos testes (manter ou aumentar)
- **PT-BR** em alertas/templates; **EN** em código/comments/docstrings
- **`get_*_config()`** sempre — nunca hardcodear valores de config
- **Queries indexed** (symbol, interval, open_time) + LIMIT
- **APIs externas** com exp backoff e error handling
- **Sem `eval`/`exec`**

---

## Architecture

`main.py` (startup/shutdown) | `config.py` (YAML loader) | `telegram_bot.py` (API wrapper)

**datafeeds/:** `binance_ws.py` (multi-symbol streams, auto-reconnect) | `binance_rest.py` (200 candles/TF backfill) | `fear_greed.py` (CoinMarketCap API v3)

**indicators/:** `rsi.py` (Wilder's p14) | `breakouts.py` (±0.15%) | `divergence.py` (3-pivot, RSI thresholds 40/60) | `bollinger.py` (BB 14/2σ trend-follow 12h; série: fechados + preço ATUAL como último ponto; buffer 0 — self-inflation)

**rules/:** `engine.py` (5s loop, init/process divergence, daily summary task, BB trend-follow, symbol routing) | `rule_defs.py` (recovery zones 40-60) | `daily_summary.py` (Fear&Greed + RSI multi-symbol) | `divergence_processor.py` (3-pivot divergence)

**notif/:** `formatter.py` (BRT, PT-BR, adaptive decimals) | `templates.py` (PT-BR) | `throttle.py` (20/hr, 5/min, per-condition cooldown)

**storage/:** `db.py` (SQLAlchemy) | `models.py` (ORM) | `repo.py` (indexed queries) | `cleanup.py` (90d retention)

**utils/:** `logging.py` (loguru async) | `healthcheck.py` (HTTP) | `timeframes.py` (utilities)

### Key Components (Compact)

`main.py` startup/shutdown | `config.py` (YAML, `get_symbols/rsi/daily_summary/divergence/bollinger_config/symbol_alerts()`) | `binance_ws.py` multi-symbol auto-reconnect | `binance_rest.py` 200/TF | `fear_greed.py` CoinMarketCap API v3, exp backoff 2-4-8s | `rsi.py` Wilder's | `breakouts.py` ±0.15% | `divergence.py` 3-pivot + RSI thresholds 40/60 | `bollinger.py` BB 14/2σ trend-follow breach | `engine.py` 5s loop, divergence init/process, daily-summary multi-symbol, BB trend-follow, symbol routing | `divergence_processor.py` 3-pivot divergence processor | `daily_summary.py` Fear&Greed + RSI | `rule_defs.py` recovery zones 40-60 | `throttle.py` 20/hr, 5/min, per-condition cooldown 45min | `formatter.py` BRT, PT-BR, adaptive decimals | `templates.py` PT-BR multi-symbol | `repo.py` indexed ORM | `cleanup.py` 90d retention | `logging.py` loguru async | `healthcheck.py` HTTP | `timeframes.py` TF display+interval ms

**Alert Key:** `"{symbol}_{interval}_{open_time}_{condition}"` (breakout: "BULL"/"BEAR", not "BREAKOUT_*")
**Condition Key:** `"{TYPE}_{CONDITION}_{SYMBOL}_{INTERVAL}"` (e.g. `BB_SHORT_ADAUSDT_12h`) — used for throttle cooldown

---

## Data Flow

**Startup:** YAML → DB init → backfill (200/TF × N symbols) → startup msg → divergence init (scan 40 candles) → tasks (WS, alerts, daily-summary, cleanup, health)

**Real-time:** WS multi-symbol → candle → DB → 5s loop: RSI/breakout/divergence/BB trend-follow → rules → throttle → Telegram (5 retries)

**Divergence:** 3-pivot detect → compare prior → RSI confirm (bullish <40, bearish >60) → 2-pivot alert → state persists

**Daily Summary:** 21:05 BRT ±1min → Fear & Greed API v3 (exp backoff 2-4-8s) → RSI 1D/1W/1M (ALTA/BAIXA ≥50/<50) → multi-symbol consolidado (full-alert symbols only) → Telegram

**BB Trend-Follow (strategy v4):** Dow structure 2-of-3 (1d/1w/1M) determines trend — `src/indicators/structure.py` (strict swing pivots 3-3, stale-pivot filter, Dow invalidation — **também em estrutura mista**: rompimento de consolidação é evento direcional, codes `RANGE_BREAK_*`; ported from crypto-bot trendlib e55dd46+1f48f7b) → 2×UP=BULL (LOWER breach→LONG), 2×DOWN=BEAR (UPPER breach→SHORT), sem maioria=nada. RSI(1M) = linha informativa no alerta. Anti-spam: state resets when price returns inside raw bands + per-condition cooldown (720min).

**Cleanup:** Daily 3AM UTC, >90d candles deleted (min 200/TF)

---

## Quick Reference

### Comandos
```bash
# Setup
python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

# Testes
PYTHONPATH=. pytest tests/ -v                    # Todos
PYTHONPATH=. pytest --cov=src tests/             # Coverage
PYTHONPATH=. pytest tests/test_indicators.py -v  # Módulo específico

# Run
PYTHONPATH=. python src/main.py --dry-run        # Test mode (sem Telegram)
PYTHONPATH=. python src/main.py                  # Produção
PYTHONPATH=. python src/main.py --ws-multi        # Test WS multi-TF
PYTHONPATH=. python src/main.py --backfill        # Backfill only

# Deploy
DOCKER_BUILDKIT=1 COMPOSE_DOCKER_CLI_BUILD=1 docker compose up -d --build
docker compose logs -f smartmoney-free
docker compose restart smartmoney-free
```

### Estrutura
```
src/
├── main.py              # Startup → backfill → WS → alerts → shutdown
├── config.py            # YAML loader + validation + get_*_config() helpers
├── telegram_bot.py      # Telegram API wrapper
├── datafeeds/           # Binance WS/REST, Fear & Greed, Market Caps
├── indicators/          # RSI, Breakouts, Divergence, Bollinger (BB Trend)
├── rules/               # Alert engine (5s loop) + daily summary + divergence processor
├── notif/               # Templates PT-BR, throttling, formatting
├── storage/             # SQLAlchemy models, indexed queries, cleanup
└── utils/               # Logging, healthcheck, timeframes

configs/free.yaml        # Config principal
tests/                   # pytest (372 tests)
docker/                  # Dockerfile
scripts/                 # deploy.sh, bootstrap.sh, benchmark_io.py
```

---

## Development Patterns

**New symbol:** `configs/free.yaml` → `symbols:` → restart (backfill automatic)

**New indicator:** `src/indicators/new.py` → `rule_defs.py` → `engine.py` → template → test

**New scheduled task:** async method in `engine.py` → YAML config → `config.py` helper → `main.py` init (conditional)

**Config:** Always use `get_*_config()` (validates, defaults). Never hardcode.

**Queries:** Indexed (symbol, interval, open_time) + LIMIT. Never load entire table.

**APIs:** Exp backoff (2s-4s-8s), error handling, logging, fallback. See `fear_greed.py`.

**Divergence:** `divergence.py` core logic → `engine.__init__()` state → `_initialize/process/send_divergence()` → YAML config (`bullish_rsi_max: 40`, `bearish_rsi_min: 60`) → `get_divergence_config()`

**Daily Summary:** async method + YAML + config helper + init (conditional) + template (multi-symbol consolidado)

**Env vars:** `.env.example` → load → validate early → document

**Debug:** `LOG_LEVEL=DEBUG` + `grep "RSI\|Breakout\|Daily summary\|Fear & Greed\|DIVERGENCE\|divergence_state"`

## Pre-Commit

`PYTHONPATH=. python src/main.py --dry-run` (no errors, WS multi-symbol connected, divergence_state init) | `PYTHONPATH=. pytest tests/ -v` (372 tests) | `docker stats <200MB` | `PRAGMA integrity_check` OK | No `eval/exec` | No raw SQL

## Performance & Code Style

**Targets:** Startup <60s | Memory <200MB | CPU idle <5% | Alert latency <5s | DB queries <10ms

**Style:** Python 3.13 | Async I/O only | SQLAlchemy ORM | loguru JSON | Comments explain "why" | Catch specific exceptions

---

## Documentação
- **`README.md`** — Setup completo, troubleshooting, deploy, regras de negócio
- **`docs/OPERATIONS.md`** — Runbook de operação
- **`configs/free.yaml`** — Todas configurações
