#!/usr/bin/env python3
"""Score frozen shadow evidence for seven UTC budget days. Never run extraction."""
import argparse
from collections import Counter
import datetime as dt
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pbdata.collect.shadow import report
from pbdata.collect.shadow.common import (
    CONFIG, TOKEN_FIELDS, UTC, Stop, dumps, loads, no_symlinks, total_cost, utcnow,
)
from pbdata.handoff.status import atomic_json, atomic_write


def proxy_skips(path, checks):
    """Only the wrapper records proxy skips before a batch starts."""
    counts = {}
    if path is not None:
        data = report.frozen_read(path, checks)
        for line in data.decode("utf-8").splitlines():
            timestamp, _, message = line.partition(" ")
            skipped = message == "socks5 proxy unavailable; skipping shadow run"
            if not skipped and not message.startswith("shadow daily start "):
                continue
            when = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if when.tzinfo is None:
                raise Stop("invalid_log_timestamp")
            day = when.astimezone(UTC).date().isoformat()
            counts[day] = counts.get(day, 0) + int(skipped)
    return counts


def fetch_blocks(directory, day, checks):
    path = directory / ("fetch_skips_" + day.replace("-", "") + ".jsonl")
    reasons = Counter()
    if path.exists() or path.is_symlink():
        data = report.frozen_read(path, checks)
        if data and not data.endswith(b"\n"):
            raise Stop("partial_shadow_output")
        for line in data.splitlines():
            row = loads(line)
            if row.get("day") != day or not isinstance(row.get("reason"), str):
                raise Stop("invalid_fetch_skip")
            reasons[row["reason"]] += 1
    return reasons


def summarize(rows, score, ledger, days, skips, proxy):
    """Keep published predictions distinct from reservations, including interrupted ones."""
    entries = [ledger["days"][day] for day in days if day in ledger.get("days", {})]
    reservations = sum(e["attempts"] for e in entries) if "days" in ledger else None
    unfinished = sum(e["unfinished"] for e in entries) if "days" in ledger else None
    zero = False if rows else (reservations == 0 if reservations is not None else None)
    outcomes = Counter(r["outcome"] for r in rows)
    fallbacks = Counter(r["fallback_from"] for r in rows if r.get("fallback_from"))
    repairs = sum(bool(r.get("repair_attempted")) for r in rows)
    # An attempt may include a primary call, fallback and repair. Legacy outputs
    # recorded only one usage object, so never infer usage for unreported calls.
    calls = [call for r in rows for call in r.get("calls", [r])]
    call_count = (sum(e["provider_calls"] for e in entries)
                  if reservations is not None and all(e["provider_calls"] is not None for e in entries)
                  else None)
    tokens = {}
    for field in TOKEN_FIELDS:
        values = [(c.get("usage") or {}).get(field) for c in calls]
        complete = (call_count == len(calls) and all(type(v) is int and v >= 0 for v in values))
        tokens[field] = sum(values) if complete else None
    denied = {"access_wall", "denied_http", "denied_robots", "invalid_robots", "blocked_host"}
    invalid = {"invalid_schema", "invalid_model_json", "duplicate_json_key", "invalid_json_number"}
    result = {
        **score["counts"], "zero_attempts": zero, "ledger_attempts": reservations, "unfinished": unfinished,
        "outcomes": dict(outcomes), "providers": dict(Counter(r.get("provider", "unknown") for r in rows)),
        "provider_failures": sum(n for k, n in (outcomes + fallbacks).items()
                                 if k.startswith("provider_") or k == "deepseek_unavailable"),
        "fallback_reasons": dict(fallbacks),
        "schema_failures": sum(outcomes[k] for k in invalid), "repairs": repairs,
        "repair_rate": repairs / len(rows) if rows else None,
        "repaired": sum(r.get("repair_outcome") == "ok" for r in rows),
        "reviews": sum(len(r.get("reviews", [])) for r in rows),
        "fetch_skips": dict(skips), "access_denials": sum(skips[k] for k in denied),
        "proxy_skips": sum(proxy.get(d, 0) for d in days) if any(d in proxy for d in days) else None,
        "provider_calls": call_count, "tokens": tokens,
        "estimated_cost_usd": (total_cost(e["estimated_cost_usd"] for e in entries)
                               if reservations is not None else None),
        "planning": score["planning"],
        "exclusions": dict(Counter(e["reason"] for e in score["exclusions"])),
    }
    if rows or len(days) > 1:
        for name in ("field_coverage", "field_accuracy", "accuracy", "agreement", "candidate_fills", "strata"):
            result[name] = score[name]
    return result


def build_summary(root, now, *, as_of=None, predictions=None, ledger_path=None,
                  gold_path=None, config_path=CONFIG, cron_log=None):
    root = no_symlinks(root)
    directory = no_symlinks(root / "data/shadow")
    now = now.astimezone(UTC)
    end = as_of or now.date()
    scoring_time = dt.datetime.combine(end, dt.time.max, UTC) if as_of else now
    week = [(end - dt.timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    checks = {}
    config = loads(report.frozen_read(config_path, checks))
    limit = config.get("max_page_utf8_bytes")
    if type(limit) is not int or not 1 <= limit <= 24000:
        raise Stop("invalid_config")
    if predictions is None:
        files = [directory / ("llm_extract_" + day.replace("-", "") + ".jsonl") for day in week]
        predictions = [p for p in files if p.exists() or p.is_symlink()]
        # Auto-discovery must also catch a whole output file lost after dispatch.
        scope = set(week)
    else:
        scope = None
    rows = report.load_rows(predictions, checks)
    observed = report.prediction_days(predictions, rows)
    if any(not row.get("budget_day") for row in rows):
        raise Stop("invalid_budget_day")
    if scope is None:
        # A supplied single-day file is not evidence of missing output on other days.
        scope = observed.intersection(week)
        if not scope:
            raise Stop("no_predictions_in_range")
    rows = [r for r in rows if r["budget_day"] in scope]
    gold = report.load_gold(gold_path, checks)
    ledger = report.ledger_report(ledger_path or root / "budget.sqlite3", rows, checks, budget_days=scope)
    skips = {day: fetch_blocks(directory, day, checks) for day in sorted(scope)}
    proxy = proxy_skips(cron_log, checks)

    def period(selected, days):
        score = report.score_rows(selected, root, scoring_time, gold, checks, days, limit)
        return summarize(selected, score, ledger, days, sum((skips[d] for d in days), Counter()), proxy)

    days = {}
    for day in week:
        days[day] = (period([r for r in rows if r["budget_day"] == day], [day])
                     if day in scope else {"attempted": None, "zero_attempts": None, "reason": "outside_input"})
    # Score the whole cohort again so repeated identities and denominators are correct.
    rolling = period(rows, sorted(scope))
    for path in list(checks):
        report.frozen_read(path, checks)
    alerts = []
    if ledger.get("reason"):
        alerts.append(ledger["reason"])
    if ledger.get("discrepancies"):
        alerts.append("ledger_discrepancies")
    if ledger.get("halt_reason"):
        alerts.append("ledger_halted")
    if days[week[-1]]["zero_attempts"]:
        alerts.append("zero_attempts")
    for key in ("provider_failures", "unfinished", "schema_failures", "proxy_skips"):
        if rolling[key]:
            alerts.append(key)
    return {
        "schema": "pb-shadow-summary-1", "generated_at_utc": now.isoformat(),
        "start_date_utc": week[0], "end_date_utc": week[-1], "included_days": sorted(scope),
        "days": days, "rolling_7d": rolling, "alerts": alerts,
        "zero_attempt_days": [d for d in week if days[d]["zero_attempts"]],
        "ledger": {k: v for k, v in ledger.items() if k != "pricing_config_snapshots"},
        "input_checksums": checks,
    }


def markdown(summary):
    lines = ["# Offline shadow evaluation", "", summary["generated_at_utc"], "",
             f"{len(summary['included_days'])} of 7 UTC days included.", "",
             ", ".join(summary["alerts"]) or "No alerts", "",
             "| UTC | Predictions | Successful | Verified pages | Unfinished | Provider failures | Estimated USD |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for day, stats in [*summary["days"].items(), ("Rolling 7 days", summary["rolling_7d"])]:
        keys = ("attempted", "successful_attempts", "verified_unique_pages", "unfinished",
                "provider_failures", "estimated_cost_usd")
        values = [str(stats[k]) if stats.get(k) is not None else "unknown" for k in keys]
        lines.append("| " + " | ".join([day, *values]) + " |")
    lines += ["", "## Confirmed zero-attempt days (UTC)", "",
              ", ".join(summary["zero_attempt_days"]) or "None confirmed", "",
              "Only included days contribute to the rolling score. Accuracy requires human labels.",
              "See JSON for ledger reconciliation, coverage, reviews, usage and human-label scores."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--as-of", type=dt.date.fromisoformat, help="last UTC date, YYYY-MM-DD (default today)")
    parser.add_argument("--predictions", nargs="+", type=Path, help="restrict comparisons to supplied UTC days")
    parser.add_argument("--gold-json", type=Path)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--cron-log", type=Path, help="optional frozen shadow wrapper log for proxy skips")
    parser.add_argument("--config", type=Path, default=CONFIG, help="offline page size limit only")
    args = parser.parse_args(argv)
    summary = build_summary(args.shadow_root, utcnow(), as_of=args.as_of, predictions=args.predictions,
                            gold_path=args.gold_json, ledger_path=args.ledger, config_path=args.config,
                            cron_log=args.cron_log)
    path = no_symlinks(args.output_dir) / ("shadow_summary_" + summary["end_date_utc"].replace("-", "") + ".json")
    atomic_write(path.with_suffix(".md"), markdown(summary).encode("utf-8"))
    atomic_json(path, summary)
    print(dumps({"report": str(path), "alerts": summary["alerts"]}))


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        print(dumps({"outcome": "stopped", "reason": str(exc)}))
        sys.exit(1)
    except Exception:
        print(dumps({"outcome": "stopped", "reason": "summary_error"}))
        sys.exit(1)
