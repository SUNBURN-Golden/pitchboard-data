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
The running crawler daemon (`/workspace/pitchboard/crawler`, `inbox.sqlite3`) is not read, written or restarted by this code. `config/seed_hosts.txt`
is a static copy of its seed domains, used only to decide "novel vs already known". Renewing the crawler's `public_document` fetch approvals
(approved default #3) mutates its DB and has **not** been executed; do it deliberately and never for the 7 blocked domains.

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
the old value is superseded (history kept) and the status becomes `extended`. A different page/year creates a new call edition. Calls are never closed by the clock alone.

## Social media
Instagram/Facebook/X/Threads/TikTok: no official-API access, never fetched. Links found on official pages are stored as `manual_lead` candidates; a human clips
the notice, and that clip enters as `source_claim`/`unverified` with its own source record.

## Manual clips (Instagram and other social)
No automatic fetching of social sites. A human drops `$ROOT/inbox/manual_clips/*.json` with `url, clipped_by ("human:<name>"), text, outlet_id|outlet_name, clipped_at, posted_at`. The daemon stores them as `source_claim` only; clips that do not name a known outlet go to `unresolved/`.

## public_document renewal
`scripts/renew_public_document.py [--dry-run] [--horizon 48]` renews 7-day public approvals only if robots allows our UA and an anonymous GET returns 200 without a login wall; it backs up the crawler DB first and never touches blocked hosts. Report: `exports/renewal_YYYYMMDD.json`.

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
