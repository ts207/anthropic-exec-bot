# Quickstart

Everything runs through `make` (which wraps `bin/geo`, which wraps the
Python CLI). `make help` lists every target.

## 1. One-time setup

```bash
make setup          # venv + deps + creates .env from the template
$EDITOR .env        # fill in TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
make test           # 400+ tests should pass
```

**Classification runs on your Claude subscription by default** (provider
`claude_cli` in the config): install the Claude CLI and log in once —

```bash
npm install -g @anthropic-ai/claude-code
claude login
```

No `ANTHROPIC_API_KEY` needed. If you set one in `.env` anyway, it becomes
an automatic fallback when the CLI fails; set `classifier.provider:
anthropic` to use the metered API exclusively.

## 2. Paper mode (the default posture — cannot trade)

```bash
make paper          # the whole-universe autopilot, simulated execution only
```

This discovers every geopolitical market on Polymarket, reads and grades
each market's resolution rules, builds news-source plans, scans both sides
of every outcome for edge, spawns one watcher bot per eligible market, and
sends you Telegram alerts for qualifying news, new eligible markets, new
executable edges, and group arbitrages. No exchange order can leave: every bot
uses the stateful paper broker and is armed `dry_run`. Use `make watch-only`
when alerts without simulated entries or exits are desired.

Paper FAK orders walk the public CLOB depth available inside their limit
price; thin books produce partial fills rather than unlimited top-quote fills.
Displayed liquidity cannot be reused until a new book revision arrives, and
books older than `execution.paper_max_book_age_seconds` fail closed. Cash,
fees, token balances, partial exposure, and actual filled cost basis persist
in the paper state.

The fleet also starts one central RSS/Atom fetcher. Generated bots consume
their subscribed rows from `data/discovery/central_feed.sqlite3` instead of
polling the same common publishers independently. This path is fail-closed:
if the producer heartbeat becomes stale, bots keep direct poll-URL monitoring
but do not fall back to per-bot RSS requests. `make status` reports the central
heartbeat, feed-error count, and stored-row count.

Classifier calls are fleet-global too. Generated bots atomically reserve each
screen call and the entire confirm-pass group in
`data/discovery/classifier_budget.sqlite3`; `make status` reports current
hour/day usage and remaining capacity. Hand-written standalone bot configs
without `classifier.budget_db_path` retain their local JSON budget. Publisher
page promotion is single-flight cached in the central-feed database, so
related markets reuse one normalized full-text fetch.

While it runs (from another terminal):

```bash
make status         # positions, heartbeats, ledger, drawdown headroom, top edges
make funnel         # where edge died across the universe
make calibration    # are the probability estimates beating the market?
```

Let this soak for at least 1–2 weeks. The funnel and calibration reports —
not a good day — are what justify going live.

The model-priced opportunity scanner also ships in
`opportunity.model_pricing_mode: calibration_only`. It still records every
estimate, market midpoint, computed edge, and resolution, but cannot allocate
model-priced exposure. `make status` and `make funnel` report the pricing
equation's maximum theoretical edge and required model weight.

After calibration proves the estimator adds value, model-priced ranking and
allocation can be promoted independently:

```yaml
opportunity:
  model_pricing_mode: "allocatable"
  # Set model_weight from calibration evidence. Config loading fails if
  # the resulting equation cannot clear min_edge even theoretically.
```

Confirmation-bot live execution does not require this promotion.

## 3. Going live (deliberate, two changes + a flag)

1. In `configs/geopolitics/discovery.yaml` set:
   ```yaml
   fleet:
     position_mode: "live"
     auto_ack: true
   ```
2. Add the Polymarket wallet credentials to `.env`.
3. Run:
   ```bash
   make live I_UNDERSTAND_LIVE_TRADING=yes
   ```

Money is still bounded by the ledger caps in the config ($50/order,
$100/market, $300/region, $1000 total, 5 open positions) and the whole
fleet halts itself at $150 realized drawdown.

## 4. Kill switches

```bash
make halt           # MASTER KILL: all execution stops mid-cycle, everywhere
make watch-only     # keep watching + alerting, never trade
make arm            # back to live (per-market gates still apply)
```

## 5. Before changing anything (prompts, models, thresholds)

```bash
make eval BOT=configs/geopolitics/generated/<market>.yaml
    # adversarial regression cases; nonzero exit = the change regressed

make replay BOT=configs/geopolitics/generated/<market>.yaml ARTICLES=logs/binary_articles.jsonl
    # rerun the real article archive through the changed pipeline, isolated
```

## 6. Running it unattended

`make paper`/`make live` run in the foreground. For a real deployment
(survives reboots, hourly state backups), see
`docs/geopolitics/deployment.md` — units are in `deploy/`.

## Where things live

| What | Where |
|---|---|
| The one config | `configs/geopolitics/discovery.yaml` |
| Secrets | `.env` (never committed) |
| All state (ledger, holdings, journals) | `data/` — back it up (`make backup`) |
| Generated per-market bot configs | `configs/geopolitics/generated/` |
| Logs + article archive | `logs/` |
| Full risk analysis | `docs/geopolitics/risk-register.md` |
