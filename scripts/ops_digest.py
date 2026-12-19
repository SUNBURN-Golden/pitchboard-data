#!/usr/bin/env python3
"""Publish a local daily operations digest, independent of collection and proxy availability."""
import argparse
import datetime as dt
import json
import math
from pathlib import Path
import sqlite3
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src"), str(REPO)]
from pbdata import timeutil
from pbdata.collect import monitor
from pbdata.handoff.status import atomic_json, atomic_write
from scripts import ops_bootstrap

DEFAULT_ROOT = Path("/workspace/pitchboard/data-root")
DAY = dt.timedelta(days=1)


def mapping(value):
    return value if isinstance(value, dict) else {}


def count(value):
    return value if type(value) is int and value >= 0 else None


def renewal_count(value):
    return len(value) if isinstance(value, list) else count(value)


def read_object(path):
    try:
        if path.is_symlink():
            return None
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def latest(exports, name, today):
    """Use the export filename's calendar, not mtime or the monitor's embedded UTC day."""
    for path in sorted(exports.glob(name + "_" + "[0-9]" * 8 + ".json"), reverse=True):
        try:
            day = dt.datetime.strptime(path.stem[-8:], "%Y%m%d").date()
        except ValueError:
            continue
        if day > today:
            continue
        data = read_object(path)
        state = "current" if day == today else "stale"
        if data is None:
            state = "invalid"
        elif name == "renewal":
            renewed = data.get("renewed")
            if data.get("dry_run") or (isinstance(renewed, list) and
                                       any(mapping(item).get("dry_run") for item in renewed)):
                state, data = "dry_run", None
        return data or {}, dict(file=path.name, age_days=(today - day).days, status=state)
    return {}, dict(file=None, age_days=None, status="missing")


def snapshot_counts(root, now, inputs):
    """Query only immutable databases or the monitor's private WAL copies. No migrations."""
    result = {}
    for name, filename in (("infra", "infra_db/infra.sqlite3"), ("service", "service_db/pitchboard_kg.sqlite3")):
        path = root.resolve() / filename
        if not path.is_file():
            inputs[name] = {"status": "missing"}
            continue
        try:
            with monitor._reader(path) as conn:
                if name == "infra":
                    result["jobs"] = monitor._jobs(conn, now)
                else:
                    expired, stale, conflicts = monitor._quality(conn, now)
                    result.update(expired_calls=expired, stale_live_facts=stale, unresolved_conflicts=conflicts)
            inputs[name] = {"status": "current"}
        except (OSError, RuntimeError, sqlite3.Error, ValueError, TypeError, KeyError):
            inputs[name] = {"status": "invalid"}
    return result


def measurements(metrics, report, renewal):
    jobs = mapping(report.get("jobs"))
    states = mapping(metrics.get("jobs"))
    ages = mapping(jobs.get("oldest_days_by_kind"))
    coverage = metrics.get("required_field_coverage_known")
    last = mapping(report.get("latest_run"))
    values = {
        "pending_jobs": count(jobs.get("pending")),
        "older_than_14_days": count(jobs.get("older_than_14_days")),
        "oldest_days": max((n for n in ages.values() if type(n) is int and n >= 0), default=None),
        "dead_jobs": count(jobs.get("dead", states.get("dead"))),
        "open_failures": count(jobs.get("failure_queue_open")),
        "expired_active_calls": count(mapping(report.get("expired_calls")).get("count")),
        "stale_facts": count(mapping(report.get("stale_live_facts")).get("count")),
        "unresolved_conflicts": count(mapping(report.get("unresolved_conflicts")).get("count")),
        "known_field_coverage": coverage if type(coverage) in (float, int) and 0 <= coverage <= 1 else None,
        "open_calls_current": count(metrics.get("open_calls_current")),
        "renewal_due": count(renewal.get("due")),
        "renewed": renewal_count(renewal.get("renewed")),
        "renewal_blocked": renewal_count(renewal.get("skipped_blocked")),
        "renewal_failures": renewal_count(renewal.get("not_renewed")),
    }
    for phase in ("run", "refresh"):
        values[phase + "_jobs_done"] = count(mapping(last.get(phase)).get("jobs_done"))
    return values


def shadow_checks(summary, day, alerts):
    # The 06:15 KST job belongs to the previous UTC reservation day.
    key = day.isoformat()
    stats = mapping(mapping(summary.get("days")).get(key))
    ledger = mapping(summary.get("ledger"))
    if count(stats.get("attempted")) is None:
        alerts.append("shadow_run_missing")
    if stats.get("zero_attempts") is True:
        alerts.append("shadow_zero_attempts")
    if ledger.get("complete") is not True:
        alerts.append("shadow_ledger_incomplete")
    if ledger.get("halt_reason"):
        alerts.append("shadow_ledger_halted")
    fields = ("attempted", "successful_attempts", "verified_unique_pages", "unfinished",
              "provider_failures", "schema_failures", "proxy_skips")
    values = {k: count(stats.get(k)) for k in fields}
    for name in ("unfinished", "provider_failures", "schema_failures", "proxy_skips"):
        if values[name]:
            alerts.append("shadow_" + name)
    return dict(date_utc=key, **values)


def digest(exports, now, *, crontab_file=None, state_dir=ops_bootstrap.DEFAULT_STATE,
           backup_dir=ops_bootstrap.DEFAULT_BACKUP, proxy=True, snapshot_root=None, output_dir=None):
    now = now.astimezone(timeutil.UTC)
    local = now.astimezone(timeutil.KST)
    today = local.date()
    inputs, alerts = {}, []

    def load(name, calendar=today):
        data, info = latest(exports, name, calendar)
        inputs[name] = info
        return data

    metrics = load("metrics")
    report = load("monitor")
    renewal = load("renewal")
    shadow = load("shadow_summary", now.date())
    shadow_day = today - DAY if local.time() >= dt.time(6, 15) else today - 2 * DAY
    if inputs["shadow_summary"]["status"] == "stale" and shadow_day.isoformat() in mapping(shadow.get("days")):
        inputs["shadow_summary"]["status"] = "current"
    if snapshot_root is not None:
        report.update(snapshot_counts(snapshot_root, now, inputs))
    for name, info in inputs.items():
        if info["status"] != "current":
            alerts.append(name + "_" + info["status"])

    values = measurements(metrics, report, renewal)
    for key in ("older_than_14_days", "dead_jobs", "open_failures", "expired_active_calls",
                "stale_facts", "unresolved_conflicts", "renewal_failures"):
        if values[key] is None:
            alerts.append(key + "_unknown")
        if values[key] or (key == "older_than_14_days" and (values["oldest_days"] or 0) > 14):
            alerts.append(key)
    outcomes = [values[k] for k in ("renewed", "renewal_blocked", "renewal_failures")]
    if None in outcomes or values["renewal_due"] != sum(outcomes):
        alerts.append("renewal_incomplete")
    if values["renewal_due"] and values["renewed"] == 0:
        alerts.append("renewal_zero_success")
    if values["renewal_blocked"]:
        alerts.append("renewal_blocked")
    for phase in ("run", "refresh"):
        if values[phase + "_jobs_done"] is None:
            alerts.append(phase + "_summary_missing")
        elif mapping(mapping(report.get("latest_run")).get(phase)).get("stopped_time_budget"):
            alerts.append(phase + "_time_budget")
    shadow_status = shadow_checks(shadow, shadow_day, alerts)
    health = ops_bootstrap.check(crontab_file, state_dir, backup_dir, proxy=proxy, now=now)
    for name in ("cron", "backup", "state", "proxy"):
        if health[name]["ok"] is False:
            alerts.append("proxy_unavailable" if name == "proxy" else name + "_unhealthy")

    previous = read_object((output_dir or exports) / (today - DAY).strftime("ops_digest_%Y%m%d.json"))
    prior = mapping(mapping(previous).get("measurements"))
    changes = {k: round(v - prior[k], 6) for k, v in values.items()
               if v is not None and type(prior.get(k)) in (float, int) and math.isfinite(prior[k])}
    if changes.get("pending_jobs", 0) > 0:
        alerts.append("queue_growing")
    if changes.get("known_field_coverage", 0) < 0:
        alerts.append("coverage_declining")
    return dict(generated_at_utc=timeutil.iso(now), operational_date_kst=today.isoformat(),
                inputs=inputs, measurements=values, change_since_yesterday=changes,
                shadow=shadow_status, health=health, alerts=alerts)


def markdown(result):
    lines = ["# Pitchboard operations · " + result["operational_date_kst"] + " KST", "",
             "Generated " + result["generated_at_utc"], "", "## Alerts", ""]
    lines.extend("- " + code.replace("_", " ") for code in result["alerts"] or ["None"])
    lines.extend(["", "| Input | Status | Age in days |", "| --- | --- | ---: |"])
    for name, info in result["inputs"].items():
        age = info.get("age_days")
        lines.append(f"| {name} | {info['status']} | {age if age is not None else '—'} |")
    lines.extend(["", "| Measure | Value | Daily change |", "| --- | ---: | ---: |"])
    for k, v in result["measurements"].items():
        delta = result["change_since_yesterday"].get(k)
        change = "—" if delta is None else f"{delta:+}"
        lines.append(f"| {k.replace('_', ' ')} | {v if v is not None else 'unknown'} | {change} |")
    lines.extend(["", "## Shadow · " + result["shadow"]["date_utc"] + " UTC", ""])
    for k, v in result["shadow"].items():
        if k != "date_utc":
            lines.append(f"- {k.replace('_', ' ')} — {v if v is not None else 'unknown'}")
    lines.extend(["", "## Host checks", ""])
    for key in ("proxy", "cron", "state", "backup"):
        ok = result["health"][key]["ok"]
        lines.append(f"- {key} — " + ("skipped" if ok is None else "ok" if ok else "failed"))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="parent of exports/")
    parser.add_argument("--exports-dir", type=Path)
    parser.add_argument("--output-dir", type=Path, help="default to the exports directory")
    parser.add_argument("--snapshot-root", type=Path, help="optionally refresh counts from read-only infra_db/ and service_db/")
    ops_bootstrap.add_check_args(parser)
    args = parser.parse_args(argv)
    exports = args.exports_dir or args.root / "exports"
    output = args.output_dir or exports
    result = digest(exports, timeutil.utcnow(), crontab_file=args.crontab_file, state_dir=args.state_dir,
                    backup_dir=args.backup_dir, proxy=not args.no_proxy_check,
                    snapshot_root=args.snapshot_root, output_dir=output)
    path = output / ("ops_digest_" + result["operational_date_kst"].replace("-", "") + ".json")
    atomic_write(path.with_suffix(".md"), markdown(result).encode("utf-8"))
    atomic_json(path, result)
    print(json.dumps({"report": str(path), "alerts": result["alerts"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
