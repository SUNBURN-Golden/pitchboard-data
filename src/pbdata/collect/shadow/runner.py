"""Standalone optional extraction; no live collector or DB handles accepted."""
from __future__ import annotations

import dataclasses
import datetime as dt
import time
import subprocess
from pathlib import Path
import urllib.error
import urllib.request

from urllib.parse import urlsplit

from .common import (CONFIG, DEFAULT_CODEX_DAILY_CALL_LIMIT, Stop, call_usage, digest, dumps, load_config, load_key,
                     load_qwen_key, loads, pricing_at, total_cost, utcnow)
from .policy import PolicyFetcher, canonical_url
from .schema import VERSION, PROMPT_HASH, SCHEMA_HASH, SchemaRepairCandidate, repair_body, request_body, response
from .state import State
from .balance import BalanceGate
from .codex import CODEX_EFFORT, CODEX_MODEL, codex_provider
from . import source_cache
from ..net import NoRedirect
from ..parse import PARSER_VERSION
from ...profiles import pitchboard as prof
from ...model import EMAIL_RE, PHONE_RE

ENDPOINT = "https://api.deepseek.com/chat/completions"
QWEN_ENDPOINT = "https://token-plan.maas.qwencloudapi.com/compatible-mode/v1/chat/completions"
ALLOWED_PROVIDER_HOSTS = frozenset({"api.deepseek.com", "token-plan.maas.qwencloudapi.com"})
FALLBACK_CODES = frozenset({"provider_error", "provider_http_error"})
# DeepSeek is blocked (no balance): run the same request through Qwen (owner order 2026-12-14: no Codex).
UNAVAILABLE_CODES = frozenset({"provider_insufficient_balance"})
REPAIR_SCHEMA_CODES = frozenset({"invalid_schema", "invalid_model_json", "duplicate_json_key", "invalid_json_number"})
RECORD_STOPS = frozenset({
    "provider_http_error", "provider_too_large", "provider_error", "provider_quota", "duplicate_json_key",
    "invalid_json_number", "provider_insufficient_balance", "model_mismatch", "invalid_usage", "usage_invariant",
    "invalid_completion", "invalid_model_json", "invalid_schema", "credential_in_response",
    "dispatch_clock_changed", "inactive_window", "disabled", "invalid_config", "config_changed"})


def baseline(doc, as_of):
    """Pure rules plus the existing replay's promote_calls projection."""
    exts = prof.extract(doc)
    labs = prof.label_doc(doc, exts, dt.date.fromisoformat(as_of), source_official=True)
    skip = {"stale_prior_year", "results_not_call", "past_deadline", "not_writing_call"}
    rec = next((l for l in labs if l.label == "recruitment"), None)
    rules = any(l.label == "rules" for l in labs)
    allowed = (rec is not None or rules) and not (rec and rec.status in skip)
    closes = sorted({e.value["date"] for e in exts if e.field == "deadline.closes_on"})
    keys = [date for date in closes if date >= as_of] if allowed else []
    if allowed and not keys and any(e.field == "status.declared" and e.value.get("declared") == "standing" for e in exts):
        keys = ["standing"]
    raw_exts = [dataclasses.asdict(e) for e in exts]
    # Rules values can contain source text/contact data: retain only sanitized JSON.
    raw_exts = loads(PHONE_RE.sub("[phone]", EMAIL_RE.sub("[email]", dumps(raw_exts))))
    return {"extractor_version": prof.EXTRACTOR_VERSION, "labeler_version": prof.LABELER_VERSION,
            "source_official": True, "extensions": raw_exts,
            "labels": [dataclasses.asdict(l) for l in labs], "promote_calls": keys,
            "real_call": any(l.label in ("recruitment", "rules") and l.status != "not_writing_call" for l in labs),
            "current_open": bool(keys), "deadline": closes}


def runtime_commit():
    try:
        value = subprocess.check_output(["git", "-C", str(Path(__file__).resolve().parents[4]), "rev-parse", "HEAD"],
                                        text=True, stderr=subprocess.DEVNULL).strip()
        return value if len(value) == 40 and all(c in "0123456789abcdef" for c in value) else "unknown"
    except Exception:
        return "unknown"


def provider(body, key, timeout, endpoint=ENDPOINT):
    """Fixed allowlisted HTTPS endpoint, verified TLS, no proxies, redirects, tools, or retries."""
    parts = urlsplit(endpoint)
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.hostname not in ALLOWED_PROVIDER_HOSTS:
        raise Stop("blocked_network")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    req = urllib.request.Request(endpoint, data=dumps(body).encode("utf-8"), method="POST",
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200 or resp.headers.get_content_type() != "application/json":
                raise Stop("provider_http_error")
            data = resp.read(262145)
            if len(data) > 262144:
                raise Stop("provider_too_large")
        data = loads(data)
        if insufficient_balance(data):
            raise Stop("provider_insufficient_balance")
        return data
    except Stop:
        raise
    except urllib.error.HTTPError as exc:
        # DeepSeek answers an empty account with HTTP 402; nothing else is read.
        if exc.code == 402:
            raise Stop("provider_insufficient_balance") from None
        raise Stop("provider_error") from None
    except Exception:
        # No exception text/headers/body: provider errors can contain credentials.
        raise Stop("provider_error") from None


def insufficient_balance(data):
    """DeepSeek reports an empty account as HTTP 402 or an 'Insufficient Balance' error."""
    err = data.get("error") if isinstance(data, dict) else None
    text = " ".join(str(err.get(k, "")) for k in ("message", "type", "code")) if isinstance(err, dict) else ""
    return "insufficient" in text.lower() and "balance" in text.lower()


def qwen_provider(body, key, timeout):
    return provider(body, key, timeout, endpoint=QWEN_ENDPOINT)


def _stop_code(exc):
    return str(exc) if str(exc) in RECORD_STOPS else "provider_error"



def source_changed(target, content_hash, text_sha256):
    """True only when the page the model saw differs from the service observation.

    Live refetches often differ in raw bytes (nonces, session tokens, timestamps)
    while the extracted document text is identical. The service text_hash is the
    same normalized text digest as the attempt's text_sha256 (the planner already
    treats a match as the same source), so a text match means the rules values
    still describe this page and the comparison stays valid.
    """
    if not target or not target.get("content_hash") or target["content_hash"] == content_hash:
        return False
    text_hashes = {t.get("text_hash") for t in target.get("targets") or () if isinstance(t, dict)}
    return text_sha256 not in text_hashes

class _CodexDone(Exception):
    """Internal marker: the Codex route already produced the record outcome."""


class ShadowRunner:
    def __init__(self, config=CONFIG, clock=utcnow, balance_gate=None):
        self.config_path, self.clock = config, clock
        # One gate per runner, so a batch checks the DeepSeek balance ~every 10 min.
        self.balance_gate = balance_gate or BalanceGate()

    def _dispatch_time(self, config, day, reserved_at):
        dispatch = self.clock()
        if load_config(self.config_path, dispatch) != config:
            raise Stop("config_changed")
        if dispatch.date().isoformat() != day or dispatch < reserved_at:
            raise Stop("dispatch_clock_changed")
        return dispatch

    def run(self, *, shadow_root, url=None, page=None, as_of=None, fetcher=None,
            transport=None, key_loader=None, fallback_transport=None, fallback_key_loader=None,
            codex_transport=None, deepseek_available=None, extra_protected=(), target=None, digest_languages=(), batch_day=None):
        """Disabled path has no side effects. A Page is accepted for cached eval only."""
        try:
            config = load_config(self.config_path, self.clock())
            if not isinstance(digest_languages, (tuple, list)) or set(digest_languages) - {"ko", "en"}:
                raise Stop("invalid_digest_languages")
            if batch_day is not None and self.clock().date().isoformat() != batch_day:
                raise Stop("dispatch_clock_changed")
            requested = canonical_url(url if page is None else page.requested_url)
            if page is not None and page.provenance != "offline_cached":
                raise Stop("invalid_policy_envelope")
            if page is None:
                state = State(shadow_root, extra_protected)
                with state.locked() as conn:
                    load_config(self.config_path, self.clock())
                    state.preflight(conn, self.clock())
                known_hash = target.get("content_hash") if target else None
                if target:
                    # Reapply export eligibility on reuse; a caller cannot turn a
                    # latest denied observation into a cached successful source.
                    from .planner import plan, EXPORT_SCHEMA
                    checked = plan({"schema": EXPORT_SCHEMA, "exported_at_utc": self.clock().isoformat(),
                                    "rows": [{k: v for k, v in t.items() if not k.startswith("shadow_")} for t in target["targets"]]}, limit=1)
                    if (not checked["targets"] or checked["targets"][0]["url"] != requested
                            or checked["targets"][0]["content_hash"] != known_hash):
                        raise Stop("ineligible_source")
                # ``known_hash`` is the service ``pb_raw_ref.content_hash``; the
                # cache keys on that same service contract, never raw bytes.
                page = source_cache.load(state.root, requested, known_hash, self.clock(), config["max_page_utf8_bytes"])
                # Only the policy fetcher may assert live verification.
                if fetcher is not None and not isinstance(fetcher, PolicyFetcher):
                    raise Stop("invalid_fetcher")
                if page is None:
                    page = (fetcher or PolicyFetcher(egress=config["egress"])).fetch(requested)
            doc = page.doc()
            if len(doc.text().encode("utf-8")) > config["max_page_utf8_bytes"]:
                raise Stop("page_too_large")
            as_of = as_of or self.clock().date().isoformat()
            if dt.date.fromisoformat(as_of).isoformat() != as_of:
                raise Stop("invalid_as_of")
            rules = baseline(doc, as_of)
            body = request_body(doc, as_of, config)
            # Validate root before reading credentials; do not inherit PB_DATA_ROOT.
            state = State(shadow_root, extra_protected)
            codex_mode = config.get("extract_provider") == "codex"
            if codex_mode:
                # Codex mode needs no DeepSeek key. If one is present it is still used only to keep
                # credentials out of cached pages and records.
                try:
                    key = (key_loader or load_key)()
                except Stop:
                    key = ""
            else:
                key = (key_loader or load_key)()
            # The key is never sent as model data, nor allowed into persisted values.
            if key and (key in dumps(body) or key in dumps(target) or key in requested):
                raise Stop("credential_in_page")
            config_hash = digest(dumps(config))
            dedup = digest(dumps([page.final_url, page.body_sha256, as_of, PROMPT_HASH, SCHEMA_HASH,
                                  config_hash, "offline_cached" if page.provenance == "offline_cached" else "policy_source"]))
            with state.locked() as conn:
                # Honor disabling/config changes even when waiting for another process.
                current = load_config(self.config_path, self.clock())
                if current != config:
                    raise Stop("config_changed")
                now = self.clock()
                if batch_day is not None and now.date().isoformat() != batch_day:
                    raise Stop("dispatch_clock_changed")
                if codex_mode:
                    limit = config.get("codex_daily_call_limit", DEFAULT_CODEX_DAILY_CALL_LIMIT)
                    if state.provider_calls_on(conn, now.date().isoformat(), "codex") >= limit:
                        # Shared Codex login budget for the UTC day is spent: no reservation, no call.
                        raise Stop("codex_daily_limit")
                cache_id = source_cache.save(state, page, doc, now, key)
                attempt, day = state.reserve(conn, dedup, now)
                experiment_id = conn.execute("SELECT value FROM meta WHERE key='experiment_id'").fetchone()[0]
                record = {"schema": VERSION, "experiment_id": experiment_id, "attempt_id": attempt,
                          "timestamp_utc": now.isoformat(), "budget_day": day,
                          "requested_url": requested, "final_url": page.final_url, "redirect_chain": list(page.hops),
                          "provenance": page.provenance, "body_sha256": page.body_sha256,
                          "source_content_hash": page.source_content_hash,
                          "text_sha256": digest(doc.text()), "parser_version": PARSER_VERSION,
                          "source_cache_key": cache_id,
                          "source_observed_at_utc": getattr(page, "observed_at_utc", "") or now.isoformat(),
                          "source_changed": source_changed(target, page.source_content_hash, digest(doc.text())),
                          "prompt_sha256": PROMPT_HASH, "schema_sha256": SCHEMA_HASH,
                          "config_sha256": config_hash, "config_snapshot": config,
                          "runtime_commit": runtime_commit(), "as_of": as_of,
                          "as_of_source": "frozen cohort KST calendar date" if page.provenance == "offline_cached" else "UTC calendar date",
                          "baseline": rules, "gap_target": target,
                          "requested_model": config["model"], "returned_model": None,
                          "provider": "deepseek", "provider_model": "deepseek-flash", "reasoning_effort": None,
                          "provider_calls": 0, "calls": [], "fallback_from": None,
                          "repair_attempted": False, "repair_outcome": None,
                          "reserved_usd": "0", "charged_ceiling_usd": "0", "usage": None,
                          "fields": None, "validation_reasons": {}, "rejected_candidates": {}, "schema_shape": {}, "outcome": "unknown"}
                start = time.monotonic()
                primary = transport or provider
                # Custom transports stay primary-only unless a fallback is injected.
                fb_transport = fallback_transport or (qwen_provider if transport is None else None)
                if deepseek_available is not None:
                    available = deepseek_available
                elif transport is None:
                    available = self.balance_gate.available
                else:
                    available = None
                secrets = [key] if key else []
                repair = None

                def invoke(send, request, credential, provider_name, dispatch, *, phase):
                    cost = state.record_call(conn, config, dispatch, attempt, provider_name)
                    record.update(reserved_usd=cost, charged_ceiling_usd=cost,
                                  provider_calls=record["provider_calls"] + 1)
                    if phase == "fallback":
                        record.update(provider=provider_name, fallback_from=record["outcome"])
                        if provider_name == "qwen":
                            record.update(provider_model=request_body(doc, as_of, config, provider="qwen")["model"])
                        elif provider_name == "codex":
                            record.update(provider_model=CODEX_MODEL, reasoning_effort=CODEX_EFFORT,
                                          requested_model=CODEX_MODEL)
                    elif phase == "repair":
                        record.update(repair_attempted=True, repair_outcome="provider_error")
                    telemetry = dict(call_usage(provider_name, None, None), phase=phase)
                    if provider_name == "codex":
                        telemetry.update(model=CODEX_MODEL, reasoning_effort=CODEX_EFFORT)
                    record["calls"].append(telemetry)
                    raw = send(request, credential, config["timeout_seconds"])
                    rates = config.get({"qwen": "qwen_pricing", "codex": "codex_pricing"}.get(provider_name, "pricing"))
                    telemetry.update(call_usage(provider_name, raw, pricing_at(rates, dispatch)))
                    if any(secret in dumps(raw) for secret in secrets):
                        raise Stop("credential_in_response")
                    return raw

                if codex_mode:
                    # Direct Codex route (temporary, owner order 2026-12-29): no DeepSeek or Qwen call,
                    # regardless of DeepSeek balance. Same prompt, messages and grounding checks.
                    cx_transport = codex_transport or codex_provider
                    record.update(provider="codex", provider_model=CODEX_MODEL, reasoning_effort=CODEX_EFFORT,
                                  requested_model=CODEX_MODEL)
                    try:
                        dispatch = self._dispatch_time(config, day, now)
                        raw = invoke(cx_transport, body, "", "codex", dispatch, phase="primary")
                        fields, reasons, usage = response(raw, doc, as_of, config, provider="codex",
                                                          schema_shape=record["schema_shape"],
                                                          rejected=record["rejected_candidates"])
                        record.update(fields=fields, validation_reasons=reasons, usage=usage,
                                      returned_model=raw["model"], outcome="ok")
                    except Stop as exc:
                        record["outcome"] = _stop_code(exc)
                        if isinstance(exc, SchemaRepairCandidate):
                            repair = (exc.prior, cx_transport, "", body)
                    except Exception:
                        record["outcome"] = "provider_error"
                try:
                    if codex_mode:
                        raise _CodexDone()
                    if available is not None and fb_transport is not None and not available(key):
                        # Balance check says DeepSeek is blocked: no DeepSeek call is made.
                        raise Stop("deepseek_unavailable")
                    dispatch = self._dispatch_time(config, day, now)
                    raw = invoke(primary, body, key, "deepseek", dispatch, phase="primary")
                    fields, reasons, usage = response(raw, doc, as_of, config,
                                                     schema_shape=record["schema_shape"],
                                                     rejected=record["rejected_candidates"])
                    record.update(fields=fields, validation_reasons=reasons, usage=usage,
                                  returned_model=raw["model"], outcome="ok", provider="deepseek")
                except Stop as exc:
                    # Only local fixed reasons; an injected transport cannot leak text.
                    record["outcome"] = "deepseek_unavailable" if str(exc) == "deepseek_unavailable" else _stop_code(exc)
                    if isinstance(exc, SchemaRepairCandidate):
                        repair = (exc.prior, primary, key, body)
                except _CodexDone:
                    pass
                except Exception:
                    record["outcome"] = "provider_error"
                if record["outcome"] == "provider_insufficient_balance" and available is self.balance_gate.available:
                    self.balance_gate.mark_unavailable()
                if ((record["outcome"] in FALLBACK_CODES or record["outcome"] in UNAVAILABLE_CODES
                     or record["outcome"] == "deepseek_unavailable") and fb_transport is not None
                        and not codex_mode):
                    fb_key = ""
                    try:
                        fb_key = (fallback_key_loader or load_qwen_key)()
                    except Stop:
                        fb_key = ""
                    qwen_body = request_body(doc, as_of, config, provider="qwen")
                    if fb_key and fb_key not in dumps(qwen_body) and fb_key not in dumps(target) and fb_key not in requested:
                        secrets.append(fb_key)
                        try:
                            dispatch = self._dispatch_time(config, day, now)
                            raw = invoke(fb_transport, qwen_body, fb_key, "qwen", dispatch, phase="fallback")
                            fields, reasons, usage = response(raw, doc, as_of, config, provider="qwen",
                                                             schema_shape=record["schema_shape"],
                                                              rejected=record["rejected_candidates"])
                            record.update(fields=fields, validation_reasons=reasons, usage=usage,
                                          returned_model=raw["model"], outcome="ok")
                        except Stop as exc:
                            if record["fallback_from"] is not None:
                                record["outcome"] = _stop_code(exc)
                                if isinstance(exc, SchemaRepairCandidate):
                                    repair = (exc.prior, fb_transport, fb_key, qwen_body)
                        except Exception:
                            record["outcome"] = "provider_error"
                            record["provider"] = "qwen"
                    # A failed fallback after a DeepSeek balance outage must not turn into a
                    # continuable provider_error: every later target would hit the same empty
                    # balance, so keep the terminal balance code and let the batch stop.
                    if (record["outcome"] in ("provider_error", "provider_http_error")
                            and record["fallback_from"] in (UNAVAILABLE_CODES | {"deepseek_unavailable"})):
                        record["outcome"] = "provider_insufficient_balance"
                # Repair runs strictly after the fallback block, so a provider_error
                # outcome here can never re-trigger the fallback.
                if repair is not None:
                    prior, repair_transport, repair_key, original_body = repair
                    try:
                        # The provider envelope may hide credentials behind JSON escapes.
                        prior_json = dumps(prior)
                        if any(s in prior_json for s in secrets):
                            raise Stop("credential_in_response")
                        correction = repair_body(original_body, prior)
                        if any(s in dumps(correction) for s in secrets):
                            raise Stop("credential_in_response")
                        dispatch = self._dispatch_time(config, day, now)
                    except Stop as exc:
                        if str(exc) == "credential_in_response":
                            record["outcome"] = "credential_in_response"
                    except (ValueError, RecursionError):
                        # Fail closed if the parsed JSON cannot be serialized for repair.
                        pass
                    else:
                        try:
                            raw = invoke(repair_transport, correction, repair_key, record["provider"],
                                         dispatch, phase="repair")
                        except Stop as exc:
                            if record["repair_attempted"]:
                                record["outcome"] = _stop_code(exc)
                        except Exception:
                            if record["repair_attempted"]:
                                record["outcome"] = "provider_error"
                        else:
                            try:
                                fields, reasons, usage = response(raw, doc, as_of, config,
                                                                  provider=record["provider"], strict_repair=True,
                                                                  rejected=record["rejected_candidates"])
                                record.update(fields=fields, validation_reasons=reasons, usage=usage,
                                              returned_model=raw["model"], outcome="ok", repair_outcome="ok")
                            except Stop as exc:
                                record["outcome"] = _stop_code(exc)
                                if str(exc) in REPAIR_SCHEMA_CODES:
                                    record["repair_outcome"] = "invalid_schema"
                            except Exception:
                                record["outcome"] = "provider_error"
                record["estimated_cost_usd"] = total_cost(call["estimated_cost_usd"] for call in record["calls"])
                from .review import reviews, unverified_call_reviews
                record["reviews"] = reviews(record) + unverified_call_reviews(record)
                from .digest import drafts
                record["digest_drafts"] = drafts(record, digest_languages)
                record["latency_ms"] = round((time.monotonic() - start) * 1000)
                if any(s and s in dumps(record) for s in secrets):
                    raise Stop("credential_in_record")
                state.finish(conn, record)
                return record
        except Stop as exc:
            return {"outcome": "skipped", "reason": str(exc)}
        except Exception:
            return {"outcome": "skipped", "reason": "shadow_error"}
