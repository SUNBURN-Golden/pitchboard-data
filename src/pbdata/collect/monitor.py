"""Read-only daily operations report."""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from .. import timeutil


@contextmanager
def _reader(path):
    # immutable avoids SQLite locks and sidecar creation, but ignores WAL. If
    # commits are still in WAL, let SQLite replay them on a private copy only.
    wal = path.with_name(path.name + "-wal")
    with tempfile.TemporaryDirectory() as tmp:
        uri = path.as_uri() + "?mode=ro&immutable=1"
        if wal.exists():
            copy = Path(tmp) / path.name
            for _ in range(3):
                if not wal.exists():
                    break
                before = path.stat().st_mtime_ns
                shutil.copyfile(path, copy)
                try:
                    shutil.copyfile(wal, str(copy) + "-wal")
                except FileNotFoundError:
                    continue
                if before == path.stat().st_mtime_ns:
                    uri = copy.as_uri() + "?mode=ro"
                    break
            else:
                raise RuntimeError("Database changed during monitor snapshot")
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn


def _jobs(conn, now):
    kinds, budgets, oldest = Counter(), Counter(), {}
    old = 0
    cutoff = timeutil.iso(now - dt.timedelta(days=14))
    for kind, budget, count, first, overdue in conn.execute(
            "SELECT kind,budget_class,count(*),min(created_at),sum(created_at < ?) FROM job "
            "WHERE state IN ('pending','retry_wait') GROUP BY kind,budget_class", (cutoff,)):
        kinds[kind] += count
        budgets[budget] += count
        oldest[kind] = max(oldest.get(kind, 0), (now - timeutil.parse_iso(first)).days)
        old += overdue
    return dict(pending=sum(kinds.values()), by_kind=dict(kinds), by_budget_class=dict(budgets),
                oldest_days_by_kind=oldest, older_than_14_days=old,
                dead=conn.execute("SELECT count(*) FROM job WHERE state='dead'").fetchone()[0],
                failure_queue_open=conn.execute("SELECT count(*) FROM failure_queue WHERE state='open'").fetchone()[0])


def _examples(conn, query, params=()):
    rows = conn.execute("SELECT *,count(*) OVER () AS total FROM (" + query + ") LIMIT 20", params).fetchall()
    examples = [dict(row) for row in rows]
    for item in examples:
        del item["total"]
    return {"count": rows[0]["total"] if rows else 0, "examples": examples}


def _quality(conn, now):
    stamp = timeutil.iso(now)
    expired = _examples(conn, """
        WITH deadlines AS (
          SELECT c.call_id, c.status, s.canonical_url AS url,
                 coalesce(json_extract(f.value_json,'$.date'), CASE WHEN c.edition_key GLOB '????-??-??' THEN date(c.edition_key) END) AS deadline,
                 row_number() OVER (PARTITION BY c.call_id ORDER BY f.recorded_at DESC,f.rowid DESC) AS rn
          FROM pb_call_edition c
          LEFT JOIN pb_fact f ON f.subject_id=c.call_id AND f.predicate='deadline.closes_on'
             AND f.superseded_at IS NULL AND f.value_state='stated'
          LEFT JOIN pb_source s ON s.source_id=f.source_id
          WHERE c.status IN ('announced','open','extended','standing')
        )
        SELECT call_id,status,url,deadline FROM deadlines WHERE rn=1 AND deadline < ?
        ORDER BY deadline,call_id""", (now.date().isoformat(),))
    stale = _examples(conn, """
        SELECT f.fact_id,f.subject_id,f.predicate,f.fresh_until FROM pb_fact f
        WHERE f.superseded_at IS NULL AND f.fresh_until < ?
          AND NOT EXISTS (SELECT 1 FROM pb_fact_confirmation c WHERE c.fact_id=f.fact_id AND c.fresh_until>=?)
        ORDER BY f.fresh_until,f.fact_id""", (stamp, stamp))
    conflicts = _examples(conn, """
        SELECT group_id,subject_id,predicate,kind FROM pb_conflict_group
        WHERE resolved_at IS NULL ORDER BY opened_at,group_id""")
    return expired, stale, conflicts


def _latest(exports, pattern):
    return max(exports.glob(pattern), key=lambda p: (p.stat().st_mtime_ns, p.name), default=None)


def _renewal(path):
    if not path:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"file": path.name, "error": "invalid JSON"}
    failed = data.get("not_renewed", [])
    return dict(file=path.name, due=data["due"], renewed=len(data["renewed"]),
                skipped_blocked=len(data["skipped_blocked"]), not_renewed=len(failed),
                reasons=dict(Counter(r["reason"] for r in failed)),
                http_404=[r["url"] for r in failed if r["reason"] == "http_404"])


def _daily(path):
    if not path:
        return None
    result = dict(file=path.name, run=None, refresh=None)
    log = path.read_text(encoding="utf-8", errors="replace")
    decoder = json.JSONDecoder()
    for match in re.finditer(r'(?m)^[ \t]*(\{)\s*"run_id"\s*:', log):
        try:
            summary, _ = decoder.raw_decode(log, match.start(1))
        except json.JSONDecodeError:
            continue
        stage = "refresh" if summary["run_id"].startswith("run_f") else "run"
        stats = summary["stats"]
        result[stage] = dict(stopped_time_budget=bool(stats.get("stopped_time_budget")),
                             jobs_done=stats.get("jobs_done"), requests=summary.get("requests"))
    return result


def report(root, today=None):
    root = Path(root).resolve()
    now = (dt.datetime.combine(timeutil.parse_date(today), dt.time(), timeutil.UTC)
           if today else timeutil.utcnow())
    with _reader(root / "infra_db/infra.sqlite3") as infra:
        jobs = _jobs(infra, now)
    with _reader(root / "service_db/pitchboard_kg.sqlite3") as svc:
        expired, stale, conflicts = _quality(svc, now)
    exports = root / "exports"
    renewal = _renewal(_latest(exports, "renewal_*.json"))
    metrics = (now.date() - dt.timedelta(days=1)).strftime("metrics_%Y%m%d.json")
    missing = [] if (exports / metrics).is_file() else [metrics]
    checks = [
        (jobs["older_than_14_days"], "Pending jobs are older than 14 days."),
        (expired["count"], "Expired calls are still shown."),
        (stale["count"], "Live facts need a freshness check."),
        (conflicts["count"], "Unresolved conflicts need review."),
        (renewal and renewal.get("due", 0) > 0 and not renewal["renewed"], "No due approvals were renewed."),
        (missing, "Yesterday's metrics export is missing."),
        (jobs["dead"], "Dead jobs need review."),
    ]
    return dict(today=now.date().isoformat(), jobs=jobs, expired_calls=expired, stale_live_facts=stale,
                unresolved_conflicts=conflicts, renewal=renewal, latest_run=_daily(_latest(exports, "daily_*.log")),
                missing_exports=missing, warnings=[message for breach, message in checks if breach])
