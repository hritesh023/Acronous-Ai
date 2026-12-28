"""Episodic / semantic / procedural memory with local SQLite + optional self-hosted adapters.

Backend chosen by ACRONOUS_MEMORY_BACKEND (local | mem0 | letta | zep).
Local SQLite is always the source of truth; optional remote adapters are
mirrored best-effort and any remote error silently falls back to local.
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.utils import agentic_dir, is_self_hosted_url, safe_text

logger = logging.getLogger(__name__)

VALID_KINDS = ("episodic", "semantic", "procedural")
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")


class MemoryAdapter:
    def __init__(self, config=None, backend: Optional[str] = None, core_engine=None):
        self.config = config
        self.core = core_engine
        self.backend = str(backend or os.getenv("ACRONOUS_MEMORY_BACKEND", "local") or "local").strip().lower()
        if self.backend not in ("local", "mem0", "letta", "zep"):
            logger.warning("unknown memory backend '%s', using local", self.backend)
            self.backend = "local"
        self._lock = threading.RLock()
        self._path = agentic_dir() / "memory.db"
        self._conn = None
        self._init_db()

    @property
    def path(self):
        return self._path

    def _init_db(self):
        try:
            self._conn = sqlite3.connect(str(self._path), check_same_thread=False, timeout=5.0)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS agentic_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL DEFAULT 'default',
                    kind TEXT NOT NULL DEFAULT 'episodic',
                    content TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    score REAL NOT NULL DEFAULT 1.0,
                    created_at REAL NOT NULL
                )
            """)
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_am_session ON agentic_memory(session_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_am_kind ON agentic_memory(kind)")
            self._conn.commit()
        except Exception as exc:
            logger.warning("agentic memory db init failed: %s", exc)
            self._conn = None

    def _remote_url(self) -> str:
        if self.backend == "mem0":
            return os.getenv("MEM0_HOST", "").rstrip("/")
        if self.backend == "letta":
            return os.getenv("LETTA_HOST", "").rstrip("/") + "/v1/memory"
        if self.backend == "zep":
            return os.getenv("ZEP_HOST", "").rstrip("/") + "/v2/facts"
        return ""

    def _remote_ready(self) -> bool:
        base = self._remote_url()
        return bool(base and is_self_hosted_url(base))

    def _remote_post(self, url: str, payload: Dict[str, Any], timeout: float = 1.5):
        try:
            import httpx
            headers = {}
            key = os.getenv(f"ACRONOUS_{self.backend.upper()}_API_KEY", "")
            if key:
                headers["Authorization"] = "Bearer " + key
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(url, json=payload, headers=headers)
                return resp.status_code < 400
        except Exception as exc:
            logger.debug("memory remote %s failed: %s", self.backend, exc)
            return False

    def _remote_remember(self, content: str, session_id: str, kind: str, metadata: Dict[str, Any]) -> bool:
        if not self._remote_ready():
            return False
        url = self._remote_url()
        if self.backend == "mem0":
            payload = {"messages": [{"role": "user", "content": content}],
                       "user_id": session_id, "metadata": {"kind": kind, **metadata}}
        elif self.backend == "letta":
            payload = {"text": content, "metadata": {"kind": kind, "session": session_id, **metadata}}
        else:
            payload = {"text": content, "group_id": session_id,
                       "metadata": {"kind": kind, **metadata}}
        return self._remote_post(url, payload)

    def _remote_recall(self, query: str, session_id: str, limit: int) -> List[Dict[str, Any]]:
        if not self._remote_ready():
            return []
        try:
            import httpx
            url = self._remote_url()
            headers = {}
            key = os.getenv(f"ACRONOUS_{self.backend.upper()}_API_KEY", "")
            if key:
                headers["Authorization"] = "Bearer " + key
            params = {"query": query, "user_id": session_id, "limit": limit}
            with httpx.Client(timeout=1.2) as client:
                resp = client.get(url, params=params, headers=headers)
                if resp.status_code >= 400:
                    return []
                data = resp.json()
            rows = data.get("results") or data.get("memories") or data.get("facts") or []
            if isinstance(rows, dict):
                rows = list(rows.values())
            return [{"content": safe_text((r.get("memory") or r.get("text") or r.get("content")), 600),
                     "kind": "semantic", "score": float(r.get("score") or 0.5),
                     "metadata": {}, "source": self.backend} for r in rows[:limit] if isinstance(r, dict)]
        except Exception as exc:
            logger.debug("memory remote recall failed: %s", exc)
            return []

    def remember(self, content: str, session_id: str = "default", kind: str = "episodic",
                 metadata: Optional[Dict[str, Any]] = None, score: float = 1.0) -> Dict[str, Any]:
        text = safe_text(content, 2000)
        if not text:
            return {"ok": False, "error": "empty content"}
        sid = safe_text(session_id or "default", 120)
        k = str(kind or "episodic").lower()
        if k not in VALID_KINDS:
            k = "episodic"
        meta = metadata if isinstance(metadata, dict) else {}
        row_id = None
        with self._lock:
            try:
                if self._conn is not None:
                    cur = self._conn.execute(
                        "INSERT INTO agentic_memory (session_id, kind, content, metadata, score, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (sid, k, text, json.dumps(meta, ensure_ascii=False, default=str),
                         float(score or 1.0), time.time()),
                    )
                    self._conn.commit()
                    row_id = int(cur.lastrowid)
            except Exception as exc:
                logger.debug("agentic memory insert failed: %s", exc)
        mirrored = False
        if self.backend != "local":
            mirrored = self._remote_remember(text, sid, k, meta)
        return {"ok": row_id is not None or mirrored, "id": row_id, "session_id": sid,
                "kind": k, "content": text, "backend": self.backend, "mirrored": mirrored}

    def recall(self, query: str, session_id: str = "default", kind: Optional[str] = None,
               limit: int = 8) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 8), 30))
        sid = safe_text(session_id or "default", 120)
        terms = set(_TOKEN_RE.findall(str(query or "").lower()))
        rows = []
        with self._lock:
            try:
                if self._conn is not None:
                    if kind and str(kind).lower() in VALID_KINDS:
                        cur = self._conn.execute(
                            "SELECT id, session_id, kind, content, metadata, score, created_at "
                            "FROM agentic_memory WHERE session_id=? AND kind=? ORDER BY created_at DESC LIMIT 200",
                            (sid, str(kind).lower()),
                        )
                    else:
                        cur = self._conn.execute(
                            "SELECT id, session_id, kind, content, metadata, score, created_at "
                            "FROM agentic_memory WHERE session_id=? ORDER BY created_at DESC LIMIT 200",
                            (sid,),
                        )
                    rows = cur.fetchall()
            except Exception as exc:
                logger.debug("agentic memory recall failed: %s", exc)
        now = time.time()
        scored = []
        for r in rows:
            content = r[3] or ""
            toks = set(_TOKEN_RE.findall(content.lower()))
            overlap = len(toks & terms) / max(1, len(terms))
            recency = 1.0 / (1.0 + max(0.0, now - float(r[6] or now)) / 86400.0)
            try:
                meta = json.loads(r[4] or "{}")
            except Exception:
                meta = {}
            scored.append({
                "id": r[0], "session_id": r[1], "kind": r[2], "content": content,
                "score": round(overlap * 0.75 + recency * 0.25 + float(r[5] or 0) * 0.05, 4),
                "metadata": meta if isinstance(meta, dict) else {},
                "created_at": r[6], "source": "local",
            })
        scored.sort(key=lambda x: (-x["score"], -(x["created_at"] or 0)))
        out = scored[:limit]
        if self.backend != "local" and terms:
            remote = self._remote_recall(query, sid, limit)
            seen = {x["content"][:80] for x in out}
            for item in remote:
                if item["content"] and item["content"][:80] not in seen:
                    out.append(item)
        return out[:limit]

    def forget(self, memory_id: Optional[int] = None, session_id: Optional[str] = None,
               kind: Optional[str] = None) -> Dict[str, Any]:
        deleted = 0
        with self._lock:
            try:
                if self._conn is not None:
                    clauses, params = [], []
                    if memory_id is not None:
                        clauses.append("id=?")
                        params.append(int(memory_id))
                    if session_id:
                        clauses.append("session_id=?")
                        params.append(safe_text(session_id, 120))
                    if kind:
                        clauses.append("kind=?")
                        params.append(str(kind))
                    if clauses:
                        cur = self._conn.execute("DELETE FROM agentic_memory WHERE " + " AND ".join(clauses), params)
                        deleted = cur.rowcount
                        self._conn.commit()
            except Exception as exc:
                logger.debug("agentic memory forget failed: %s", exc)
        return {"ok": True, "deleted": int(deleted), "backend": self.backend}

    def stats(self) -> Dict[str, Any]:
        total, by_kind, sessions = 0, {}, 0
        with self._lock:
            try:
                if self._conn is not None:
                    total = int(self._conn.execute("SELECT COUNT(*) FROM agentic_memory").fetchone()[0])
                    for k, n in self._conn.execute("SELECT kind, COUNT(*) FROM agentic_memory GROUP BY kind"):
                        by_kind[str(k)] = int(n)
                    sessions = int(self._conn.execute("SELECT COUNT(DISTINCT session_id) FROM agentic_memory").fetchone()[0])
            except Exception:
                pass
        return {"backend": self.backend, "total": total, "by_kind": by_kind,
                "sessions": sessions, "remote_configured": self._remote_ready(),
                "path": "DATA_DIR/agentic/memory.db"}

    def close(self):
        with self._lock:
            try:
                if self._conn is not None:
                    self._conn.close()
            except Exception:
                pass
            self._conn = None


__all__ = ["MemoryAdapter"]
