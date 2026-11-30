# Pitchboard handoff bot (Codex) and daemon

> Provider change 2026-11-28: the bot no longer calls Qwen. Extraction runs on
> Codex `gpt-6.2-sol` at reasoning effort `high`, through the same tool-less
> `codex exec` call the DeepSeek shadow uses as its fallback
> (`src/pbdata/collect/shadow/codex.py`, PR #62). Prompt, request messages,
> grounding checks and the batch/item format are unchanged. Every item records
> `provider`, `model`, `reasoning_effort` and `returned_model`, every call
> records `provider`, token usage and `seconds`, and each run record in
> `usage.jsonl` carries `provider`, `model`, `reasoning_effort`,
> `targets_total` and `stopped`. File and folder names (`handoff/qwen`,
> `config/qwen_bot.json`, `scripts/qwen_bot.sh`, the item key `qwen`) are kept
> for compatibility with the daemon, replay and existing batches. Qwen remains
> only as an explicit `--provider qwen` option; it is never used as a fallback.

The collection bot reads a temporary SQLite backup of the service DB. It
selects active official sources and sources with live call deadlines, then
fetches through Pitchboard's SOCKS5 egress and robots policy. It runs the
deterministic rules and sends sanitized page text to Codex for a second
opinion. A published batch contains the page records and a checksummed
manifest. The daemon re-runs the rules on the stored text, applies the verified
results to the service DB, updates its projection, and rebuilds the site from a
committed Git tree with the evidence-backed overlay.

Codex runs with the box's Codex CLI login (`/home/box/.local/bin/codex`); no
API key is read. Pages are fetched in priority order on one thread and
extracted on `--workers` (default 2 in Codex budget mode, normally 4) parallel Codex turns. Because the bot
holds the daily and collector locks while it runs, a run stops dispatching new
pages after `--time-budget` seconds (default 1 h in Codex budget mode, normally 3 h; in-flight extractions
finish, up to the 300 s Codex timeout). Unvisited targets are taken first in
the next run. `--max-pages` and `--lock-wait` are available for test runs.
The Cloudflare Pages API and alerts dispatch use direct egress. Page fetches
require the SOCKS5 proxy.

## Schedule

The box runs in Asia/Seoul. The bot normally runs at 11:00 and 18:00 KST; in
Codex budget mode (below) it runs at 18:00 KST only. The handoff daemon runs at
13:00 KST.

These are the proposed cron entries for the box operator.

```cron
# Pitchboard handoff bot (Codex gpt-6.2-sol high) / handoff daemon
0 18 * * * PATH=/usr/local/bin:/usr/bin:/bin /workspace/pitchboard-data-main/scripts/qwen_bot.sh # pb-qwen-bot (budget mode; normally 0 11,18)
0 13 * * * PATH=/usr/local/bin:/usr/bin:/bin /workspace/pitchboard-data-main/scripts/handoff_daemon.sh # pb-handoff-daemon
```

## Codex budget mode (2026-11-30 until the 2026-12-06 09:27 KST quota reset)

The Codex plan quota is weekly and shared by every bot on the box, and DeepSeek
has no balance. Until the reset the bot:

- runs once a day at 18:00 KST (cron `0 18`), 1 h time budget, 2 workers;
- has a daily cap of 60 LLM calls per KST day across runs
  (`--daily-llm-calls`, counted from `handoff/qwen/usage.jsonl`); when the
  day's calls are spent a run records outcome `daily_cap` and fetches nothing;
- stops the batch on the first `provider_quota` (Codex usage limit), like the
  shadow job (PR #73). This guard stays after the reset.

Reasoning effort stays high: a bot call is ~13.7k input and ~140 output tokens,
so lower effort would save almost nothing.

Restore after the reset: in `src/pbdata/handoff/bot.py` set
`DEFAULT_TIME_BUDGET_SECONDS = 3 * 60 * 60`, `DEFAULT_WORKERS = 4`,
`DEFAULT_DAILY_LLM_CALLS = None` (or pass `--daily-llm-calls 0`), and put the
cron line back to `0 11,18 * * *`.

## Paths and controls

The wrappers default to `PB_REPO=/workspace/pitchboard-data-main` and
`PB_DATA_ROOT=/workspace/pitchboard/data-root`. Paths below are relative to
the data root unless specified.

| Path | Contents |
| --- | --- |
| `service_db/pitchboard_kg.sqlite3` | Service DB |
| `logs/qwen_bot.log`, `logs/handoff_daemon.log` | Run logs |
| `handoff/status.json` | Latest bot and daemon outcomes and cumulative batch counts |
| `handoff/qwen/usage.jsonl` | Bot usage per run, including skipped runs |
| `handoff/qwen/state/success.json` | Bot's recent successful fetches for the 20-hour cutoff |
| `handoff/qwen/inbox/` | Batches awaiting processing |
| `handoff/qwen/processed/`, `handoff/qwen/failed/` | Batches with a terminal ledger entry |
| `handoff/qwen/ledger.sqlite3` | One terminal state and outcome detail per batch |
| `handoff/qwen/review/<batch_id>.json` | Rules agreement by field and advisory LLM (Codex) values and evidence |
| `handoff/site_overlay.json` | Accepted source checks and verified call deadlines with evidence IDs |
| `exports/projection_latest.json` | Refreshed service search projection |
| `backups/pitchboard_kg.pre-qwen-handoff-*.sqlite3` | Up to 14 pre-write service backups |

The bot retries a schema-class LLM failure once with the rejected output
and validation error. Both passes treat omitted fields as null and check
every retained field against the page text. Both requests count toward
`max_llm_calls_per_run` in `config/qwen_bot.json`. If the first request uses
the last slot, the item records `llm_error` with `repair_skipped_cap`. Items
record `repair_attempted` and `repair_ok` and the manifest totals both.
The bot gives first priority to live deadlines within 21 days. A
failed SOCKS5 probe skips publication after five attempts. Fetch failures that
occur after a successful probe are included in the batch.

The handoff consumes pending batches oldest first. Replay rechecks the
source registry and declines a stale observation if a newer successful raw
already exists. A page with truncated text cannot withdraw deadlines based on unseen text.
The site publishes verified deadlines and only advances outlet check dates
when the outlet can be mapped by its official URLs. The build runs in a
temporary directory using `git archive` from `/workspace/pitchboard-site`.
Deployment requires the box's Python `blake3` module and runtime token at
`/home/box/.secrets/pitchboard_cf_pages_token.txt`. Alerts dispatch uses
`/home/box/.secrets/pitchboard_alerts_cron_secret` when present.

The daemon accepts `--root`, `--site-repo`, `--max-batches`,
`--dry-run`, `--no-deploy`, and `--alerts-dry-run`. Dry-run prints the
pending batch IDs and committed site revision using local state. With `--no-deploy`, the daemon
still runs the DB phase, builds and verifies the site, and dispatches alerts
when configured. `--alerts-dry-run` sends the dispatch request with
`dry_run=1` to suppress alert delivery. Dispatch logs the HTTP status and any
short error code returned by the service.

## Caps removed 2026-11-20

- `config/qwen_bot.json`, `src/pbdata/handoff/bot.py`, and
  `src/pbdata/handoff/batch.py` dropped the defaults
  of 30 pages and 40 Qwen calls per run. An absent or JSON `null`
  `max_pages_per_run` or `max_llm_calls_per_run` allows all eligible work.
  A nonnegative integer sets an explicit limit. The byte, timeout, and output
  token limits apply, and schema repair still gets one retry per item.
- `src/pbdata/handoff/daemon.py` and `src/pbdata/handoff/replay.py` dropped the 10-batch default.
  Omit `--max-batches` for all pending batches or pass a nonnegative integer.
- `handoff/qwen/usage.jsonl` and each manifest record total calls, tokens, and
  `estimated_cost_usd`. Each item records usage per call, including repair.
  Estimates use optional Qwen `pricing` in `config/qwen_bot.json`, with the
  same rate fields as the shadow config. Missing or expired rates or missing
  token counts produce JSON `null` for the estimate. [Pricing fields](LLM_EXTRACT_ACTIVATE.md#caps-removed-2026-11-20)

## Weekly share cards

The 13:00 KST handoff generates a Top 10 rates card on Tuesdays and a
deadlines card on Thursdays. It uses the same overlaid site data as the
verified build, including when deploy fails or `--no-deploy` is set. Use
`--cards auto|top10|deadlines|both|none` to control generation. Dry-runs
skip card generation. Each attempted card has a `kind`, `ok`, `out_dir`,
and `error` in the `last_daemon_run.cards` list in `handoff/status.json`.
Card errors leave the site and alerts phases independent.

Top 10 uses the directory’s `pay_usd_max` ordering. Open and pitch-first
outlets qualify, along with periodic-call outlets with a live call that
closes on or after the card date. Closed, no-public-guidelines, sponsored,
and featured listings are excluded. The cards and Reddit list show the same
amounts and units from the outlet’s pay text, in the source currency. The
deadline window includes the current US Eastern date through seven days
later. Calls that have yet to open are skipped. The footer and output
folder use the KST date. A deadlines card requires at least one eligible call.

Each draft goes to
`/workspace/pitchboard/social/weekly-cards/YYYY-MM-DD/` with landscape and
portrait SVGs and PNGs, separate X, Threads, and Reddit copy, and a metadata
file with the site commit, data source, source date, rows, and pre-posting
checks. Top 10 metadata records the eligibility rule and excluded outlets.
The Reddit draft includes the full portrait list. Generation is local.

The standalone CLI archives `data/` from committed site main, preferring
`origin/main` when it descends from local main, and applies
`$PB_DATA_ROOT/handoff/site_overlay.json`. Use `--site-repo` to choose the
checkout and `--root` to choose the data root. `--site-data` explicitly
selects a directory of JSON files. The supplied date sets the output date
and the calendar date at the start of the Eastern deadline window.

```bash
PYTHONPATH=src python3 -m pbdata.handoff.cards --card top10 --date 2026-11-17 \
  --out-root /path/to/weekly-cards
```

The standalone command also accepts `deadlines` and `auto`. It reuses
complete drafts for a date, kind, and matching archived inputs unless
`--force` is supplied. The renderer uses CairoSVG via
`/workspace/pitchboard/venvs/cards/bin/python`
or the interpreter set by `PB_CARDS_PYTHON`. Inter and Source Serif Pro
must be available through fontconfig.

## Locks and recovery

The wrappers use nonblocking exclusive locks on `locks/qwen_bot.lock` and
`locks/handoff_daemon.lock`. The bot waits up to 30 minutes for the daily and
collector locks and holds them through collection to reserve proxy access.
For its DB phase, the daemon waits up to 30 minutes for the bot lock, then up
to two hours for the daily, collector, and ontology daemon locks. The site
phase still runs when the DB phase is skipped, using the last saved overlay.
Updates to status are serialized by `handoff/status.lock`.

A batch directory is published by renaming it after its manifest and items
are synced. Staging directories and batches with a missing or mismatched
checksum are ignored. A service-side receipt is committed with the batch
transaction. If a run stops between that commit and the ledger update, the
next run recovers the receipt. A terminal ledger entry also prevents replay
if moving a directory fails.

To retry a failed batch, first diagnose the error in its review file and
ensure there is no running bot or daemon. Move the batch directory from
`handoff/qwen/failed/` back to `handoff/qwen/inbox/` and delete that batch's
failed row from `handoff/qwen/ledger.sqlite3`. A failed batch's service
transaction was rolled back. The next daemon run or dry-run will see the
batch again. For corrupt batches, restore the original items and manifest
before retrying.
