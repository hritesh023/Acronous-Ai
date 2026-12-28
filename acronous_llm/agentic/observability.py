"""Tracing / observability for the self-hosted agentic stack.

Contextvars-based nested span stack → nested span tree → local JSONL under
DATA_DIR/agentic/traces.jsonl (last 500 traces) plus optional best-effort,
fire-and-forget self-hosted exporters (Langfuse, Phoenix, Logfire, Weave,
LangSmith). Exporters never add meaningful latency to a response.
"""
import contextvars
import hashlib
import json
import logging
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.schemas import Span, Trace
from acronous_llm.agentic.utils import agentic_dir, dump_model, now_ms, truncate

logger = logging.getLogger(__name__)

TRACE_LIMIT = int(os.getenv("AGENTIC_TRACE_MAX", "500") or 500)
EXPORT_TIMEOUT = float(os.getenv("AGENTIC_EXPORTER_TIMEOUT_S", "1.0") or 1.0)


class _Context:
    def __init__(self, collector, trace: Trace, auto: bool = False):
        self.collector = collector
        self.trace = trace
        self.stack: List[Span] = []
        self.auto = auto


_CTX: contextvars.ContextVar[Optional[_Context]] = contextvars.ContextVar(
    "acronous_agentic_ctx", default=None
)
_DEFAULT_COLLECTOR = None


def current_collector():
    """Return the active TraceCollector (or the process singleton)."""
    global _DEFAULT_COLLECTOR
    ctx = _CTX.get()
    if ctx is not None:
        return ctx.collector
    if _DEFAULT_COLLECTOR is None:
        _DEFAULT_COLLECTOR = TraceCollector()
    return _DEFAULT_COLLECTOR


def current_span() -> Optional[Span]:
    ctx = _CTX.get()
    return ctx.stack[-1] if ctx and ctx.stack else None


def _iter_spans(spans: List[Span]):
    for s in spans:
        yield s
        yield from _iter_spans(s.children or [])


def _aggregate_tokens(spans: List[Span]) -> tuple:
    """Sum token usage of leaf spans so parent/child nesting never double-counts."""
    tin = tout = 0
    for s in spans:
        if s.children:
            c_in, c_out = _aggregate_tokens(s.children)
            tin += c_in
            tout += c_out
        else:
            tin += int(s.tokens_in or 0)
            tout += int(s.tokens_out or 0)
    return tin, tout


def _hex_id(value: str, length: int) -> str:
    return hashlib.md5(str(value or uuid.uuid4().hex).encode("utf-8")).hexdigest()[:length]


class TraceCollector:
    """Collects nested spans, persists bounded JSONL, and exports optionally."""

    def __init__(self, trace_limit: int = TRACE_LIMIT, export_timeout: float = EXPORT_TIMEOUT):
        self.trace_limit = max(20, int(trace_limit or 500))
        self.export_timeout = max(0.1, float(export_timeout or 1.0))
        self._memory: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._path = agentic_dir() / "traces.jsonl"

    @property
    def path(self):
        return self._path

    # ── trace / span context managers ──────────────────────────────────
    @contextmanager
    def start_trace(self, name: str = "agentic.run", session_id: str = "default",
                    query: str = "", meta: Optional[Dict[str, Any]] = None):
        trace = Trace(
            trace_id="tr-" + uuid.uuid4().hex[:16],
            session_id=str(session_id or "default")[:120],
            name=name or "agentic.run",
            query=truncate(query, 400),
            start_ms=now_ms(),
            meta=dict(meta or {}),
        )
        token = _CTX.set(_Context(self, trace))
        try:
            yield trace
        except Exception as exc:
            trace.status = "error"
            trace.error = f"{type(exc).__name__}: {exc}"[:400]
            raise
        finally:
            trace.latency_ms = round(max(0.0, now_ms() - trace.start_ms), 2)
            tin, tout = _aggregate_tokens(trace.spans)
            trace.tokens_in = trace.tokens_in or tin
            trace.tokens_out = trace.tokens_out or tout
            _CTX.reset(token)
            try:
                self.finish_trace(trace)
            except Exception as exc:
                logger.debug("trace persistence failed: %s", exc)

    @contextmanager
    def span(self, name: str, kind: str = "span",
             input_summary: str = "", tokens_in: int = 0):
        ctx = _CTX.get()
        auto_token = None
        if ctx is None:
            # Standalone callers (e.g. a workflow trigger) still get a trace.
            auto_trace = Trace(
                trace_id="tr-" + uuid.uuid4().hex[:16],
                name=name, start_ms=now_ms(),
            )
            auto_token = _CTX.set(_Context(self, auto_trace, auto=True))
            ctx = _CTX.get()
        span = Span(
            span_id="sp-" + uuid.uuid4().hex[:12],
            parent_id=ctx.stack[-1].span_id if ctx.stack else None,
            name=name or "span",
            kind=kind or "span",
            start_ms=now_ms(),
            input_summary=truncate(input_summary, 280),
            tokens_in=max(0, int(tokens_in or 0)),
        )
        if ctx.stack:
            ctx.stack[-1].children.append(span)
        else:
            ctx.trace.spans.append(span)
        ctx.stack.append(span)
        try:
            yield span
        except Exception as exc:
            span.status = "error"
            span.error = f"{type(exc).__name__}: {exc}"[:400]
            ctx.trace.status = "error"
            raise
        finally:
            span.duration_ms = round(max(0.0, now_ms() - span.start_ms), 2)
            ctx.stack.pop()
            if auto_token is not None and not ctx.stack:
                ctx.trace.latency_ms = span.duration_ms
                ctx.trace.tokens_in, ctx.trace.tokens_out = _aggregate_tokens(ctx.trace.spans)
                _CTX.reset(auto_token)
                try:
                    self.finish_trace(ctx.trace)
                except Exception as exc:
                    logger.debug("auto trace persistence failed: %s", exc)

    # ── persistence ────────────────────────────────────────────────────
    def finish_trace(self, trace: Trace):
        record = dump_model(trace)
        with self._lock:
            self._memory.append(record)
            if len(self._memory) > 100:
                self._memory = self._memory[-100:]
            try:
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                self._prune()
            except Exception as exc:
                logger.debug("trace jsonl write failed: %s", exc)
        self._export_best_effort(record)

    def _prune(self):
        """Bound the JSONL file to the newest `trace_limit` traces."""
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) <= self.trace_limit + 25:
                return
            keep = lines[-self.trace_limit:]
            tmp = self._path.with_suffix(".jsonl.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(keep)
            os.replace(tmp, self._path)
        except Exception as exc:
            logger.debug("trace prune failed: %s", exc)

    def list_traces(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Return newest traces with nested spans, latency and token spend."""
        limit = max(1, min(int(limit or 50), 500))
        records: Dict[str, Dict[str, Any]] = {}
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if isinstance(rec, dict) and rec.get("trace_id"):
                            records[rec["trace_id"]] = rec
                    except Exception:
                        continue
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.debug("trace read failed: %s", exc)
        with self._lock:
            for rec in self._memory:
                if rec.get("trace_id"):
                    records[rec["trace_id"]] = rec
        ordered = sorted(records.values(), key=lambda r: float(r.get("start_ms") or 0), reverse=True)
        return ordered[:limit]

    # ── optional self-hosted exporters (fire-and-forget) ───────────────
    def _export_best_effort(self, record: Dict[str, Any]):
        if not any([
            os.getenv("LANGFUSE_HOST"),
            os.getenv("PHOENIX_ENDPOINT"),
            os.getenv("LOGFIRE_TOKEN"),
            os.getenv("LOGFIRE_URL"),
            os.getenv("WANDB_BASE_URL"),
            os.getenv("WEAVE_ENDPOINT"),
            os.getenv("LANGSMITH_ENDPOINT"),
        ]):
            return
        try:
            th = threading.Thread(
                target=self._export_all, args=(record,),
                daemon=True, name="acronous-trace-export",
            )
            th.start()
        except Exception:
            pass

    def _post(self, url: str, payload: Any, headers: Optional[Dict[str, str]] = None,
              auth: Optional[tuple] = None):
        try:
            import httpx
            with httpx.Client(timeout=self.export_timeout) as client:
                client.post(url, json=payload, headers=headers or {}, auth=auth)
        except Exception:
            try:
                import urllib.request
                data = json.dumps(payload, default=str).encode("utf-8")
                req = urllib.request.Request(url, data=data, method="POST")
                req.add_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    req.add_header(k, v)
                if auth:
                    import base64
                    token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
                    req.add_header("Authorization", "Basic " + token)
                with urllib.request.urlopen(req, timeout=self.export_timeout):
                    pass
            except Exception:
                pass

    def _export_all(self, record: Dict[str, Any]):
        try:
            self._export_langfuse(record)
        except Exception:
            pass
        try:
            self._export_phoenix(record)
        except Exception:
            pass
        try:
            self._export_logfire(record)
        except Exception:
            pass
        try:
            self._export_weave(record)
        except Exception:
            pass
        try:
            self._export_langsmith(record)
        except Exception:
            pass

    def _export_langfuse(self, rec: Dict[str, Any]):
        host = os.getenv("LANGFUSE_HOST", "").rstrip("/")
        pub, sec = os.getenv("LANGFUSE_PUBLIC_KEY", ""), os.getenv("LANGFUSE_SECRET_KEY", "")
        if not host or not (pub and sec):
            return
        ts = datetime.fromtimestamp(float(rec.get("start_ms") or now_ms()) / 1000.0,
                                    tz=timezone.utc).isoformat()
        batch = [{
            "id": str(uuid.uuid4()),
            "type": "trace-create",
            "timestamp": ts,
            "body": {
                "id": rec.get("trace_id"),
                "name": rec.get("name") or "agentic.run",
                "userId": rec.get("session_id") or "default",
                "input": rec.get("query", ""),
                "metadata": rec.get("meta") or {},
            },
        }]
        for s in _iter_spans(rec.get("spans") or []):
            s_ts = datetime.fromtimestamp(float(s.get("start_ms") or now_ms()) / 1000.0,
                                          tz=timezone.utc).isoformat()
            batch.append({
                "id": str(uuid.uuid4()),
                "type": "span-create",
                "timestamp": s_ts,
                "body": {
                    "id": s.get("span_id"),
                    "traceId": rec.get("trace_id"),
                    "parentObservationId": s.get("parent_id"),
                    "name": s.get("name"),
                    "startTime": s_ts,
                    "endTime": datetime.fromtimestamp(
                        (float(s.get("start_ms") or 0) + float(s.get("duration_ms") or 0)) / 1000.0,
                        tz=timezone.utc).isoformat(),
                    "input": s.get("input_summary", ""),
                    "output": s.get("output_summary", ""),
                    "level": "ERROR" if s.get("status") == "error" else "DEFAULT",
                    "statusMessage": s.get("error", ""),
                    "metadata": {"kind": s.get("kind", "span")},
                },
            })
        self._post(host + "/api/public/ingestion", {"batch": batch}, auth=(pub, sec))

    def _export_phoenix(self, rec: Dict[str, Any]):
        endpoint = os.getenv("PHOENIX_ENDPOINT", "").rstrip("/")
        if not endpoint:
            return
        url = endpoint if endpoint.endswith("/v1/traces") else endpoint + "/v1/traces"
        tid = _hex_id(rec.get("trace_id"), 32)
        base_ns = int(float(rec.get("start_ms") or now_ms()) * 1_000_000)
        otel_spans = []
        for s in _iter_spans(rec.get("spans") or []):
            start_ns = base_ns + max(0, int((float(s.get("start_ms") or 0) - float(rec.get("start_ms") or 0)) * 1_000_000))
            end_ns = start_ns + max(1, int(float(s.get("duration_ms") or 1) * 1_000_000))
            attrs = [
                {"key": "acronous.kind", "value": {"stringValue": str(s.get("kind") or "span")}},
                {"key": "acronous.session", "value": {"stringValue": str(rec.get("session_id") or "default")}},
                {"key": "acronous.tokens_in", "value": {"intValue": int(s.get("tokens_in") or 0)}},
                {"key": "acronous.tokens_out", "value": {"intValue": int(s.get("tokens_out") or 0)}},
            ]
            temp = (s.get("meta") or {}).get("temperature")
            if temp is not None:
                attrs.append({"key": "acronous.temperature", "value": {"doubleValue": float(temp)}})
            if s.get("error"):
                attrs.append({"key": "error.message", "value": {"stringValue": str(s["error"])}})
            item = {
                "traceId": tid,
                "spanId": _hex_id(s.get("span_id"), 16),
                "name": s.get("name") or "span",
                "kind": 1,
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(end_ns),
                "attributes": attrs,
                "status": {"code": 2 if s.get("status") == "error" else 1},
            }
            if s.get("parent_id"):
                item["parentSpanId"] = _hex_id(s["parent_id"], 16)
            otel_spans.append(item)
        if not otel_spans:
            return
        self._post(url, {"resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "acronous-agentic"}}]},
            "scopeSpans": [{"scope": {"name": "acronous-agentic"}, "spans": otel_spans}],
        }]}, {"Content-Type": "application/json"})

    def _export_logfire(self, rec: Dict[str, Any]):
        token = os.getenv("LOGFIRE_TOKEN", "")
        url = os.getenv("LOGFIRE_URL", "").rstrip("/")
        if not token and not url:
            return
        # Token-only defaults to a self-hosted local OTLP collector, never a
        # cloud telemetry endpoint.
        target = url or "http://localhost:4318/v1/traces"
        self._post(target, {"trace": rec},
                   {"Authorization": "Bearer " + token} if token else {})

    def _export_weave(self, rec: Dict[str, Any]):
        endpoint = os.getenv("WEAVE_ENDPOINT", "").rstrip("/")
        base = os.getenv("WANDB_BASE_URL", "").rstrip("/")
        if not endpoint and not base:
            return
        target = endpoint or (base + "/weave/call")
        headers = {}
        key = os.getenv("WANDB_API_KEY", "")
        if key:
            headers["Authorization"] = "Bearer " + key
        self._post(target, {"trace": rec}, headers)

    def _export_langsmith(self, rec: Dict[str, Any]):
        endpoint = os.getenv("LANGSMITH_ENDPOINT", "").rstrip("/")
        if not endpoint:
            return
        headers = {}
        key = os.getenv("LANGSMITH_API_KEY", "")
        if key:
            headers["x-api-key"] = key
        run = {
            "id": rec.get("trace_id"),
            "name": rec.get("name") or "agentic.run",
            "run_type": "chain",
            "start_time": datetime.fromtimestamp(float(rec.get("start_ms") or now_ms()) / 1000.0,
                                                 tz=timezone.utc).isoformat(),
            "end_time": datetime.fromtimestamp(
                (float(rec.get("start_ms") or now_ms()) + float(rec.get("latency_ms") or 0)) / 1000.0,
                tz=timezone.utc).isoformat(),
            "inputs": {"query": rec.get("query", "")},
            "outputs": {"latency_ms": rec.get("latency_ms", 0),
                        "tokens_in": rec.get("tokens_in", 0),
                        "tokens_out": rec.get("tokens_out", 0)},
            "session_name": rec.get("session_id") or "default",
            "extra": {"spans": rec.get("spans") or [], "metadata": rec.get("meta") or {}},
        }
        self._post(endpoint.rstrip("/") + "/runs", {"runs": [run]}, headers)


__all__ = ["TraceCollector", "current_collector", "current_span"]
