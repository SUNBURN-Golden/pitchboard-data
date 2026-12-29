"""Metadata-only gap planning. Never imports the service DB writer or collector."""
from collections import Counter, defaultdict, deque
import datetime as dt
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from .common import Stop, digest, dumps, loads, no_symlinks, secure_open, sqlite_snapshot, stamp
from .policy import canonical_url

EXPORT_SCHEMA = "pb-shadow-gaps-1"
DB_SNAPSHOT_MAX = 1_073_741_824  # live service DB passed 256 MB on 2026-12-10; read-only snapshot copy
GAP_JSON_MAX = 64_000_000  # metadata-only; live service DBs already exceed the old 8 MiB cap
PRIORITY = {p: i for i, p in enumerate(("fee.submission", "deadline.closes_on", "status.declared",
            "compensation.rate", "eligibility.region", "eligibility.statement", "rights.simultaneous"))}
STATIC = {"fee.submission", "compensation.rate", "eligibility.region", "eligibility.statement", "rights.simultaneous"}
# Page types that are never a writing call: admissions/academic calendars, FAQs, news/blog/event
# posts, shop/product/book pages, open days. Shadow history through 2026-12-05: 0 of 45 successful
# attempts on such URLs yielded any field (vs 29/189 elsewhere), and they drew 20 of 62 access
# walls. Matched per path token/segment (or an admissions host); a strong call cue anywhere in the
# path keeps the page in the normal tier. Demotion only reorders: such pages still run once
# better candidates are exhausted.
_NON_CALL_TOKENS = frozenset({
    "admission", "admissions", "admissionandfees", "undergraduate", "faq", "faqs", "news", "newsroom", "blog", "blogs",
    "article", "articles", "event", "events", "calendar", "calendars", "whats_on", "exhibit", "exhibits", "product",
    "products", "shop", "store", "cart", "checkout", "stories", "alumni", "giving", "donate", "bursar", "president",
    "academics"})
# Whole path segments only (tokens like "book" or "open" are common in real call slugs).
_NON_CALL_SEGMENTS = frozenset({"book", "books", "open-day", "open-days", "ways-to-pay", "payment-options",
                                "new-students", "career-education"})
_NON_CALL_HOST = re.compile(r"^(?:admissions?|admit|alumni|news|events|shop|store)\.", re.I)
_STRONG_CALL_CUE = re.compile(r"submi|call-for|calls-for|open-call|writers?-guideline|contributors?-guideline|contest|"
                              r"competition|reading-period|applications?-open|공모|모집|응모", re.I)


def non_call_page(url):
    """True when the URL path names a page type that is never a writing call."""
    from urllib.parse import unquote, urlsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    path = unquote(parts.path)
    if _STRONG_CALL_CUE.search(path):
        return False
    if _NON_CALL_HOST.match(parts.hostname or ""):
        return True
    for seg in path.casefold().split("/"):
        if seg in _NON_CALL_SEGMENTS or seg.startswith("room-booking") or _NON_CALL_TOKENS.intersection(re.split(r"[-._]", seg)):
            return True
        if seg in _NON_CALL_TOKENS:  # e.g. "whats_on" keeps its underscore
            return True
    return False


def _read_regular(path, maximum, too_large):
    """Read a regular file only; FIFOs/devices never block an operator run."""
    path = no_symlinks(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Stop("unsafe_path") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Stop("unsafe_file")
        if info.st_size > maximum:
            raise Stop(too_large)
        f = os.fdopen(fd, "rb")
        fd = -1
        with f:
            raw = f.read(maximum + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > maximum:
        raise Stop(too_large)
    return raw


def read_json(path, now, *, allow_stale=False):
    raw = _read_regular(path, GAP_JSON_MAX, "gap_input_too_large")
    try:
        data = loads(raw)
        if not isinstance(data, dict) or set(data) != {"schema", "exported_at_utc", "rows"} or data["schema"] != EXPORT_SCHEMA:
            raise Stop("invalid_gap_export")
        age = now - stamp(data["exported_at_utc"])
        if age < dt.timedelta(0) or (age > dt.timedelta(hours=24) and not allow_stale):
            raise Stop("stale_gap_export")
        if not isinstance(data["rows"], list):
            raise Stop("invalid_gap_export")
        return data
    except (ValueError, TypeError, KeyError):
        raise Stop("invalid_gap_export") from None


def read_db(path, now):
    """Read a stable rollback-journal database snapshot with O_RDONLY only.

    SQLite never opens the input file: it cannot create sidecars. Active journals
    and WAL format require a consistent operator export. No immutable live reads.
    """
    path = no_symlinks(path)
    def snapshot():
        try:
            s = path.stat()
        except OSError:
            raise Stop("unsafe_path") from None
        if not stat.S_ISREG(s.st_mode):
            raise Stop("unsafe_file")
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise Stop("db_requires_export")
        return s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns
    before = snapshot()
    if before[1] > DB_SNAPSHOT_MAX:
        raise Stop("gap_input_too_large")
    raw = _read_regular(path, DB_SNAPSHOT_MAX, "gap_input_too_large")
    if snapshot() != before or raw[:16] != b"SQLite format 3\x00" or raw[18:20] != b"\x01\x01":
        raise Stop("db_requires_export")
    try:
        with sqlite_snapshot(raw) as conn:
            rows = conn.execute('''
        SELECT g.gap_id,g.subject_type,g.subject_id,g.predicate,g.scope_ref,g.state,g.gap_class,g.importance,
          s.owner_outlet_id,s.source_id,s.owner_name,o.canonical_name AS outlet_name,s.permission,
          r.raw_id,r.url,r.final_url,r.kind,r.outcome,r.http_status,r.content_hash,r.text_hash,r.fetched_at,
          CASE WHEN EXISTS(SELECT 1 FROM pb_extraction e WHERE e.raw_id=r.raw_id AND e.field='signal.cue'
            AND json_extract(e.value_json,'$.for')=g.predicate) THEN 0
            WHEN EXISTS(SELECT 1 FROM pb_label l WHERE l.raw_id=r.raw_id AND l.label IN ('rules','recruitment')
              AND l.status NOT IN ('stale_prior_year','results_not_call','past_deadline','not_writing_call')) THEN 1 ELSE 2 END AS relevance,
          'outlet_source' AS relationship_basis
        FROM pb_gap g LEFT JOIN pb_call_edition c ON g.subject_type='call' AND c.call_id=g.subject_id
        LEFT JOIN pb_source s ON s.owner_outlet_id=CASE WHEN g.subject_type='outlet' THEN g.subject_id ELSE c.outlet_id END
        LEFT JOIN pb_outlet o ON o.outlet_id=s.owner_outlet_id
        LEFT JOIN pb_raw_ref r ON r.source_id=s.source_id
        WHERE g.state='open' AND g.gap_class='not_extracted'
        ''').fetchall()
            # Include denied observations of the same URL so an older success cannot win the join.
            latest = {r["url"]: r["raw_id"] for r in conn.execute(
                "SELECT url,raw_id FROM pb_raw_ref ORDER BY fetched_at,raw_id")}
            result = [dict(r) for r in rows if r["url"] is None or latest[r["url"]] == r["raw_id"]]
            return {"schema": EXPORT_SCHEMA, "exported_at_utc": now.isoformat(), "rows": result}
    except (sqlite3.Error, ValueError):
        raise Stop("invalid_gap_database") from None


def recent_fetch_blocks(fetch_skips, day):
    """URLs still cooling down on ``day``.

    Keyed on URL only: the service crawler re-hashes dynamic pages daily, so a
    changed content hash does not mean a walled or denied page became readable.
    """
    from .batch import FETCH_BLOCK_COOLDOWN_DAYS
    blocked = set()
    for s in fetch_skips or ():
        try:
            days = FETCH_BLOCK_COOLDOWN_DAYS[s["reason"]]
            age = (day - dt.date.fromisoformat(s["day"])).days
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= age < days and isinstance(s.get("url"), str):
            blocked.add(s["url"])
    return blocked


# Operational config keys: changing them (window, pricing, caps, timeout) does not
# change what the model is asked or how answers are validated, so a prior
# successful extraction stays "done" across e.g. a window extension.
OPERATIONAL_CONFIG_KEYS = frozenset({
    "enabled", "window_start_utc", "window_end_utc", "pricing", "qwen_pricing",
    "daily_call_cap", "daily_cost_cap_usd", "monetary_cap", "timeout_seconds",
    "extract_provider", "codex_daily_call_limit"})


def extraction_fingerprint(config):
    """Digest of the extraction-relevant config; unknown keys count as relevant."""
    from .common import digest, dumps
    return digest(dumps({k: v for k, v in config.items() if k not in OPERATIONAL_CONFIG_KEYS}))


def plan(data, *, limit=None, history=(), config_hash=None, fetch_skips=(), config=None):
    if limit is not None and (type(limit) is not int or limit < 0):
        raise Stop("invalid_limit")
    from .schema import PROMPT_HASH, SCHEMA_HASH
    reasons, candidates = Counter(), []
    fingerprint = extraction_fingerprint(config) if isinstance(config, dict) else None

    def config_match(h):
        # Plan-only inspection may not load a private config (credentials stay
        # untouched), so it matches any recorded config.
        if config_hash is None and fingerprint is None:
            return True
        snapshot = h.get("config_snapshot")
        if fingerprint is not None and isinstance(snapshot, dict):
            return extraction_fingerprint(snapshot) == fingerprint
        return config_hash is not None and h.get("config_sha256") == config_hash
    rows = data["rows"]
    blocked = recent_fetch_blocks(fetch_skips, stamp(data["exported_at_utc"]).date())
    latest = {}
    for row in rows:
        if not isinstance(row, dict):
            raise Stop("invalid_gap_export")
        if row.get("url"):
            try:
                rank = (stamp(row["fetched_at"]), row["raw_id"])
                if not isinstance(rank[1], str):
                    raise ValueError()
                latest[row["url"]] = max(latest.get(row["url"], rank), rank)
            except (KeyError, TypeError, ValueError):
                raise Stop("invalid_gap_export") from None
    for original in rows:
        r = dict(original)
        try:
            allowed = {"gap_id", "subject_type", "subject_id", "target_id", "predicate", "scope_ref", "state", "gap_class", "importance",
                       "owner_outlet_id", "source_id", "owner_name", "outlet_name", "permission", "raw_id", "url", "final_url", "kind", "outcome",
                       "http_status", "content_hash", "text_hash", "fetched_at", "relevance", "relationship_basis"}
            if set(r) - allowed or type(r.get("relevance", 2)) is not int or not 0 <= r.get("relevance", 2) <= 2:
                raise Stop("invalid_gap_export")
            if any(isinstance(v, str) and len(v) > (4096 if k in ("url", "final_url") else 280) for k, v in r.items()):
                raise Stop("invalid_gap_export")
            for key in ("gap_id", "subject_type", "subject_id", "predicate", "state", "gap_class", "scope_ref"):
                if not isinstance(r.get(key), str) or not 0 < len(r[key]) <= 280:
                    raise Stop("invalid_gap_export")
            if r["state"] != "open" or r["gap_class"] != "not_extracted":
                raise Stop("not_open_target")
            r["predicate"] = {"submission_fee": "fee.submission"}.get(r["predicate"], r["predicate"])
            if r["predicate"] not in PRIORITY:
                raise Stop("unsupported_predicate")
            if r["subject_type"] not in ("call", "outlet"):
                raise Stop("unsupported_subject")
            if not r.get("owner_outlet_id"):
                raise Stop("no_outlet_relation")
            if any(any(name in str(r.get(k, "")).casefold() for name in ("soulbound", "소울바운드")) for k in
                   ("owner_outlet_id", "owner_name", "outlet_name", "source_id", "url", "final_url")):
                raise Stop("excluded_owner")
            if not isinstance(r.get("outlet_name"), str) or not r["outlet_name"].strip():
                raise Stop("missing_owner_metadata")
            if not r.get("url"):
                raise Stop("no_related_url")
            if (stamp(r["fetched_at"]), r["raw_id"]) != latest[r["url"]]:
                raise Stop("superseded_observation")
            if r.get("kind") != "html" or r.get("outcome") != "ok" or r.get("permission") not in ("allowed_public", "allowed_conditional"):
                raise Stop("ineligible_source")
            status = r.get("http_status")
            if status is not None and (type(status) is not int or not 200 <= status < 300):
                raise Stop("ineligible_source")
            r["url"] = canonical_url(r["url"])
            r["final_url"] = canonical_url(r.get("final_url") or r["url"])
            for key in ("content_hash", "text_hash"):
                if r.get(key) is not None and (not isinstance(r[key], str) or not re.fullmatch(r"[a-f0-9]{64}", r[key])):
                    raise Stop("invalid_gap_export")
            if not isinstance(r.get("source_id"), str) or r.get("relationship_basis") != "outlet_source":
                raise Stop("invalid_gap_export")
            importance = r.get("importance", .5)
            if type(importance) not in (int, float) or not 0 <= importance <= 1:
                raise Stop("invalid_gap_export")
            # The export carries the service ``content_hash``. Attempt rows record
            # that same contract as ``source_content_hash``; ``body_sha256`` is the
            # raw-byte fallback for legacy rows and held-out fixtures.
            # Live refetches often carry a different byte hash (timestamps, nonces) while the
            # extracted text is identical; the service ``text_hash`` equals the attempt's
            # ``text_sha256`` (same normalized document text the model saw), so match either.
            def same_source(h):
                if r.get("content_hash") and (h.get("source_content_hash") or h.get("body_sha256")) == r["content_hash"]:
                    return True
                return bool(r.get("text_hash")) and h.get("text_sha256") == r["text_hash"]
            attempts = [h for h in history if h.get("final_url") == r["final_url"] and same_source(h)]
            r["shadow_attempted"] = bool(attempts)
            r["shadow_last_attempt"] = max((h.get("timestamp_utc", "") for h in attempts), default="")
            done = any(h.get("outcome") == "ok" and h.get("final_url") == r["final_url"]
                       and same_source(h) and h.get("prompt_sha256") == PROMPT_HASH
                       and h.get("schema_sha256") == SCHEMA_HASH and config_match(h) for h in history)
            if r["url"] in blocked:
                raise Stop("skip_recent_fetch_block")
            if done and r["predicate"] in STATIC:
                raise Stop("skip_static_already_done")
            if done:
                day = stamp(data["exported_at_utc"]).date()
                boundaries = [dt.date.fromisoformat(date) for h in attempts
                              for date in h.get("baseline", {}).get("deadline", [])]
                if not any(abs((boundary - day).days) <= 3 for boundary in boundaries):
                    raise Stop("skip_time_sensitive_no_boundary")
                reasons["retry_time_sensitive"] += 1
            candidates.append(r)
        except Stop as exc:
            if str(exc) == "invalid_gap_export":
                raise
            reasons[str(exc)] += 1
    # Pick one best related source per gap before URL deduplication. A successful
    # static page is already removed, so subsequent plans can inspect alternatives.
    # Non-call page types (see ``non_call_page``) rank below every other page, both when
    # picking a gap's source page and when ordering the batch.
    demoted = {id(r) for r in candidates if non_call_page(r["url"]) or non_call_page(r["final_url"])}
    candidates.sort(key=lambda r: (r["shadow_attempted"], id(r) in demoted, r.get("relevance", 2),
                                  r["shadow_last_attempt"], r["url"], r["raw_id"]))
    best = {}
    for r in candidates:
        best.setdefault(r["gap_id"], r)
    candidates = list(best.values())
    # Page relevance outranks predicate priority. Shadow history through 2026-12-03:
    # fee gaps on pages with a same-raw fee cue yielded a fee 4/47 times, but 0/96
    # on rules/recruitment or outlet-fallback pages, which had filled whole batches
    # ahead of 3k+ deadline gaps whose page carries a deadline cue (~19% yield).
    if any(id(r) in demoted for r in candidates):
        reasons["demoted_non_call_page"] = sum(id(r) in demoted for r in candidates)

    def tier(r):
        return (id(r) in demoted, r.get("relevance", 2), PRIORITY[r["predicate"]], r["shadow_attempted"],
                -r.get("importance", .5))
    ordered = []
    for priority in sorted({tier(r) for r in candidates}):
        outlets = defaultdict(deque)
        for r in sorted(candidates, key=lambda r: (r["shadow_last_attempt"], r["gap_id"], r["url"])):
            if tier(r) == priority:
                outlets[r["owner_outlet_id"]].append(r)
        while any(outlets.values()):
            for outlet in sorted(outlets):
                if outlets[outlet]:
                    ordered.append(outlets[outlet].popleft())
    targets = {}
    for r in ordered:
        if r["url"] not in targets:
            targets[r["url"]] = {"url": r["url"], "content_hash": r.get("content_hash"), "targets": []}
        targets[r["url"]]["targets"].append(r)
    return {"schema": "pb-shadow-plan-1", "exported_at_utc": data["exported_at_utc"],
            "input_sha256": digest(dumps(data)), "targets": list(targets.values())[:limit], "reasons": dict(reasons)}


def write_gap_export(service_db, output, now, *, tmp_dir=None, attempts=5):
    """Write a metadata-only gap export without writing the service database.

    The source is never opened by SQLite. If WAL or journal sidecars exist, the
    whole file set is byte-copied into tmp_dir, then the copy is converted to a
    rollback-journal snapshot and read with read_db. A changed fingerprint
    during the copy is retried; persistent races stop with db_requires_export.
    """
    service_db = no_symlinks(service_db)
    output = Path(os.path.abspath(output))
    if any(part.is_symlink() for part in (output, *output.parents)):
        raise Stop("unsafe_path")
    folder = no_symlinks(tmp_dir) if tmp_dir is not None else no_symlinks(output.parent)
    folder.mkdir(parents=True, exist_ok=True)
    suffixes = ("", "-wal", "-shm", "-journal")
    sources = [Path(str(service_db) + suffix) for suffix in suffixes]

    def fingerprint():
        rows = []
        for path in sources:
            if path.exists():
                if path.is_symlink() or not path.is_file():
                    raise Stop("unsafe_path")
                info = path.stat()
                rows.append((path.name, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
            else:
                rows.append((path.name, None))
        return tuple(rows)

    snapshot = None
    last_error = "db_requires_export"
    for _ in range(attempts):
        fd, snapshot_name = tempfile.mkstemp(prefix="pb-shadow-gaps-", suffix=".sqlite3", dir=folder)
        os.close(fd)
        snapshot = Path(snapshot_name)
        copied = [snapshot]
        try:
            os.chmod(snapshot, 0o600)
            before = fingerprint()
            if before[0][1] is None:
                raise Stop("unsafe_path")
            for source, suffix in zip(sources, suffixes):
                if not source.exists():
                    continue
                target = Path(str(snapshot) + suffix) if suffix else snapshot
                raw = _read_regular(source, DB_SNAPSHOT_MAX, "gap_input_too_large")
                if suffix:
                    handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(handle, "wb") as fh:
                        fh.write(raw)
                    copied.append(target)
                else:
                    snapshot.write_bytes(raw)
                    os.chmod(snapshot, 0o600)
            if fingerprint() != before:
                raise Stop("db_requires_export")
            # Convert the private copy only. Sidecars next to the source stay untouched.
            dst = sqlite3.connect(snapshot)
            try:
                dst.execute("PRAGMA journal_mode=DELETE")
                dst.commit()
            finally:
                dst.close()
            data = read_db(snapshot, now)
            with secure_open(output, "w") as fh:
                fh.write(dumps(data) + "\n")
            return data
        except Stop as exc:
            last_error = str(exc)
            if last_error not in {"db_requires_export"}:
                raise
        finally:
            for path in list(copied) + [Path(str(snapshot) + suffix) for suffix in suffixes]:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
    raise Stop(last_error)
