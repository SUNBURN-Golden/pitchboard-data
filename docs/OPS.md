# Operations

## Layout (data never lives in this repo)
```
$PB_DATA_ROOT/            (outside the repo, chmod 700; e.g. /workspace/pitchboard/data-root)
  service_db/pitchboard_kg.sqlite3   service DB  (pb_*: facts, evidence, calls, raw refs, extractions, labels, gaps, candidates)
  infra_db/infra.sqlite3             infra DB    (job, budget_ledger, host_state, checkpoint, alert, runs, failure_queue, metric_snapshot)
  locks/  exports/  backups/  snapshots/  rawstore/
```
Raw page bodies are NOT stored: L1 keeps url + hash + fetched_at + extractor version, L2 keeps a <=280-char excerpt + locator (retention decision #2).
Migrations are additive and checksummed (`pbdata.db.migrate(conn, "service"|"infra")`; the CLI applies them on start).

## Coexistence with the live crawler
The collector runs independently of the crawler daemon. The renewal script accesses its approval database. `config/seed_hosts.txt`
is a static copy of its seed domains, used only to decide "novel vs already known". The scheduled ontology daemon wrapper runs renewal before the ontology stages.

## Daily operation
1. `run` drains discovery, backfill, and freshness work with unlimited requests by default. Optional per-lane request limits use `--caps`.
2. `refresh` re-fetches the oldest / most urgent pages; unchanged pages only log `unchanged`.
3. `metrics` -> JSON. Watch `alerts` (extraction_breakage, field_lost, segments_collapsed, page_gone, login_wall, challenge, denied_*) and `failure_queue`.
4. A crashed run: start the same command again (same `--run-tag`, `--run-id`, `--no-seed`). Leased jobs expire after 300 s and are re-queued; jobs that fail 3 times are dead-lettered.

## Gap handling
`not_extracted` (page had no parseable value; gap_fill tries same-site reverse search) -> `filled` (fact with evidence) or stays `open`;
`absent_in_source` (inspected pages state nothing; recorded as `not_stated_in_inspected_scope`, never as "no restriction"; stays open until reviewed);
`inaccessible` (login wall / robots / HTTP denial; `blocked`); `conflict` (sources disagree; both kept in a conflict group).

## Rules-only / cost
Promotion uses rules only and OCR uses local Tesseract. The collector records HTTP and Wikimedia API requests. See the [2026-11-20 cap changes](../README.md#caps-removed-2026-11-20) for CLI overrides and the daily timeouts.

## Edition semantics
`edition_key` is the first-seen close date (or year) of a call. A later date on the same single-deadline page while the call is still live is the *same* call:
the old value is superseded (history kept) and the status becomes `extended`. A different page/year creates a new call edition. Clock closure waits for the latest possible UTC instant across the remaining stated deadlines. A withdrawal removes that source's date. Only legacy editions without deadline evidence use the edition key as a fallback. Disputed deadlines stay flagged for review.

## Social media
Instagram/Facebook/X/Threads/TikTok: no official-API access, never fetched. Links found on official pages are stored as `manual_lead` candidates; a human clips
the notice, and that clip enters as `source_claim`/`unverified` with its own source record.

## Manual clips (Instagram and other social)
No automatic fetching of social sites. A human drops `$ROOT/inbox/manual_clips/*.json` with `url, clipped_by ("human:<name>"), text, outlet_id|outlet_name, clipped_at, posted_at`. The daemon stores them as `source_claim` only; clips that do not name a known outlet go to `unresolved/`.

## public_document renewal
`scripts/renew_public_document.py [--dry-run] [--horizon 48]` renews 7-day public approvals only if robots allows our UA and an anonymous GET returns 200 without a login wall; it backs up the crawler DB first and never touches blocked hosts. Every redirect must pass destination policy checks. Real runs publish `exports/renewal_YYYYMMDD.json` even when nothing is due. Simulations use `exports/dry-run/`.

## SOCKS5 egress (zecbot)

Daily collector jobs (`scripts/daily.sh`, `scripts/daemon_daily.sh`, and `scripts/llm_extract_shadow_daily.sh`) set
`PITCHBOARD_SOCKS5_PROXY=socks5h://127.0.0.1:1080` and fail closed if that loopback proxy is down: the run is skipped
and no fetch falls back to the box IP. DNS for those fetches is resolved by the proxy. LLM API calls
(`api.deepseek.com` and, on DeepSeek failure only, `token-plan.maas.qwencloudapi.com` via
`shadow.runner.provider`) stay direct and still ignore `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`.
The shadow ledger records DeepSeek and Qwen fallback calls, including failed calls. If both providers fail, the batch moves to the next target.
Headless Chromium uses `--proxy-server=socks5://127.0.0.1:1080` with remote DNS and blocks images, fonts, and media.
Bytes fetched through the proxy are appended to `$PB_DATA_ROOT/logs/proxy_traffic.log`.

## Daily monitoring

Run `python3 -m pbdata.collect.cli monitor --root "$ROOT" [--today YYYY-MM-DD]` with `PYTHONPATH=src`.
The report uses the current UTC time or midnight UTC on the supplied date. It skips migrations and collector
locks. When a database has an active WAL, allow temporary disk space for a private copy of that database and WAL.
Daily runs save the report in `exports/monitor_YYYYMMDD.json` after metrics. Warnings leave the exit code at zero.

Check `warnings` for pending work over 14 days old (including retry waits), dead jobs, live calls past their
deadline date, stale facts without a current confirmation, unresolved conflicts, zero successful renewals
when approvals were due, and yesterday's missing metrics. The report includes up to 20 examples per quality
issue. Review `renewal.http_404` before retiring any URLs. A null run or refresh means no completed summary
was found in the latest daily log.

The collector defers host waits longer than `PB_MAX_HOST_WAIT_S` (default 30 seconds). Check
`stats.host_wait_deferred` for how often jobs were rescheduled without spending a retry attempt.


### Queue outcomes

Every fifth ordinary lease in each eligible lane set gives priority to its oldest due job
over 14 days old. Live-call refreshes keep priority. Host delays, lane budgets and
the existing freshness preference still apply. The position persists across short runs.
`--max-jobs` limits leases. Each lease contributes to one of `jobs_done` (success),
`jobs_skipped`, `jobs_failed` (terminal handler failure), `jobs_deferred`,
`jobs_retried` or `jobs_dead`. Compare their sum with `jobs_leased` in the run report.

### Reset recovery

Run `python3 scripts/ops_bootstrap.py` for the default read-only check. It compares
the crontab to manifest v1, checks the private shadow wrapper and directories,
validates the latest installed backup against the current crontab and a seven-day
freshness limit, and probes only the SOCKS handshake at `127.0.0.1:1080`.
Exit codes are 0 for healthy, 1 for checks needing attention and 2 for apply errors.

Only explicit `--apply` repairs state and installs the five managed jobs. The host
uses KST and the versioned wrappers under `/workspace/pitchboard-data-main/scripts`.

| KST | Managed job |
| --- | --- |
| 04:20 | Collector |
| 05:30 | Renewal and ontology daemon |
| 06:15 | Isolated shadow using its existing activation window |
| 11:00 and 18:00 | DeepSeek handoff bot |
| 13:00 | Handoff replay and local build with publication and alert delivery disabled |

The installer leaves unrelated entries in place. It saves private before/after
crontabs and SHA-256 checksums under `/workspace/pitchboard/backup`, verifies the
installation, and restores the original on post-install failure if the installed
contents are still unchanged. Review an unexpected wrapper or concurrent edit
before retrying. Recovery never restores credentials or changes the shadow ledger.
A wiped crontab requires a separate startup trigger or a manual bootstrap.

For a local rehearsal, direct all state to a temporary directory.

```sh
work=$(mktemp -d)
python3 scripts/ops_bootstrap.py --apply --no-proxy-check \
  --crontab-file "$work/cron" --state-dir "$work/state" --backup-dir "$work/backup"
```

### Offline shadow evaluation and independent digest

Run the reports separately from the collector so that a proxy outage cannot suppress
them. The bootstrap manifest adds no reporting schedules. Both commands publish
private, atomic JSON and Markdown files. Run each independently so the digest can
report missing shadow output.

```sh
python3 scripts/shadow_summary.py --shadow-root /absolute/frozen-shadow \
  --output-dir "$ROOT/exports"
python3 scripts/ops_digest.py --root "$ROOT"
```

`shadow_summary_YYYYMMDD` covers seven UTC reservation days ending on today or
`--as-of YYYY-MM-DD`. Supply a consistent ledger without active SQLite sidecars
via `--ledger` or use the snapshot's `budget.sqlite3`. Optional `--predictions`
files restrict reconciliation to their UTC days. Days outside that scope are
unknown. The scorer verifies cached evidence and makes no provider calls.
`--gold-json` supplies human labels and `--cron-log` supplies a frozen shadow
wrapper log for proxy skip counts.

`ops_digest_YYYYMMDD` uses the KST operational date and includes a UTC generation
time. It reads the latest canonical metrics, monitor, renewal and shadow exports.
The renewal export takes precedence over any older report embedded in the monitor.
Input ages use filename dates. Null values indicate unavailable measurements.
`--snapshot-root DIR` optionally refreshes queue and quality counts from read-only
SQLite snapshots in `DIR/infra_db` and `DIR/service_db`. No collector CLI, locks
or migrations are needed. Use `--exports-dir` or `--output-dir` to override paths.
The digest accepts the same isolated host check options shown above.
