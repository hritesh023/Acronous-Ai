"""Vector store: local SQLite + NumPy (or pure stdlib) with optional self-hosted adapters.

Backend selected by ACRONOUS_VECTOR_BACKEND (local | qdrant | pgvector |
milvus | weaviate | chroma). The local deterministic hashing embedding needs
no model download, no GPU, and no optional packages; remote adapters are
best-effort mirrors and fall back to local on any error.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.utils import agentic_dir, is_self_hosted_url, safe_text

logger = logging.getLogger(__name__)

DIM = 128
MAX_LOCAL_DOCS = 6000
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
try:
    import numpy as _np
except Exception:
    _np = None


def hash_embed(text: str, dim: int = DIM) -> List[float]:
    """Deterministic, CPU-friendly hashed bag-of-tokens + trigrams embedding."""
    vec = [0.0] * dim
    words = _TOKEN_RE.findall(str(text or "").lower())
    features = list(words)
    for w in words[:200]:
        if len(w) > 3:
            features.extend(w[i:i + 3] for i in range(len(w) - 2))
    for feat in features[:1200]:
        h = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if (h[4] & 1) else -1.0
        vec[idx] += sign
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


class VectorBackend:
    def __init__(self, config=None, backend: Optional[str] = None, embed_fn=None):
        self.config = config
        self.backend = str(backend or os.getenv("ACRONOUS_VECTOR_BACKEND", "local") or "local").strip().lower()
        if self.backend not in ("local", "qdrant", "pgvector", "milvus", "weaviate", "chroma"):
            logger.warning("unknown vector backend '%s', using local", self.backend)
            self.backend = "local"
        self.embed_fn = embed_fn
        self._lock = threading.RLock()
        self._path = agentic_dir() / "vectors.db"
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
                CREATE TABLE IF NOT EXISTS agentic_vectors (
                    id TEXT PRIMARY KEY,
                    text TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    vector BLOB NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_av_created ON agentic_vectors(created_at)")
            self._conn.commit()
        except Exception as exc:
            logger.warning("agentic vector db init failed: %s", exc)
            self._conn = None

    def _embed(self, text: str) -> List[float]:
        if self.embed_fn is not None:
            try:
                vec = self.embed_fn(text)
                if vec is not None:
                    vals = [float(x) for x in list(vec)[:DIM]]
                    if vals:
                        vals += [0.0] * (DIM - len(vals))
                        norm = sum(v * v for v in vals) ** 0.5
                        return [v / norm for v in vals] if norm > 0 else vals
            except Exception:
                pass
        return hash_embed(text, DIM)

    @staticmethod
    def _pack(vec: List[float]) -> bytes:
        if _np is not None:
            return _np.asarray(vec, dtype="float32").tobytes()
        import array
        return array.array("f", vec).tobytes()

    @staticmethod
    def _unpack(blob: bytes) -> List[float]:
        if _np is not None:
            return _np.frombuffer(blob, dtype="float32").tolist()
        import array
        arr = array.array("f")
        arr.frombytes(blob[:len(blob) - (len(blob) % 4)])
        return arr.tolist()

    # ── remote configuration ──────────────────────────────────────────
    def _remote_base(self) -> str:
        b = self.backend
        if b == "qdrant":
            return os.getenv("QDRANT_URL", "").rstrip("/")
        if b == "pgvector":
            return os.getenv("PGVECTOR_DSN", "")
        if b == "milvus":
            return os.getenv("MILVUS_HOST", "").rstrip("/")
        if b == "weaviate":
            return os.getenv("WEAVIATE_URL", "").rstrip("/")
        if b == "chroma":
            return os.getenv("CHROMA_HOST", "").strip()
        return ""

    def _remote_ready(self) -> bool:
        base = self._remote_base()
        if not base:
            return False
        if self.backend == "pgvector":
            return base.startswith("postgresql://") or base.startswith("postgres://")
        if self.backend == "chroma" and not base.startswith("http"):
            return True  # local persistent path
        return is_self_hosted_url(base)

    def _remote_upsert(self, rows: List[Dict[str, Any]]) -> bool:
        if not self._remote_ready() or not rows:
            return False
        try:
            import httpx
            timeout = 1.5
            b = self.backend
            if b == "qdrant":
                col = os.getenv("ACRONOUS_QDRANT_COLLECTION", "acronous_agentic")
                base = self._remote_base()
                with httpx.Client(timeout=timeout) as c:
                    try:
                        c.put(f"{base}/collections/{col}", json={
                            "vectors": {"size": DIM, "distance": "Cosine"}}, timeout=timeout)
                    except Exception:
                        pass
                    points = []
                    for r in rows:
                        numeric = hashlib.md5(r["id"].encode()).hexdigest()[:8]
                        points.append({
                            "id": int(numeric, 16), "vector": r["vector"],
                            "payload": {"text": r["text"], "metadata": r["metadata"]},
                        })
                    c.put(f"{base}/collections/{col}/points?wait=false", json={"points": points})
                return True
            if b == "milvus":
                col = os.getenv("ACRONOUS_MILVUS_COLLECTION", "acronous_agentic")
                base = self._remote_base()
                data = [{"id": r["id"], "vector": r["vector"], "text": r["text"]} for r in rows]
                with httpx.Client(timeout=timeout) as c:
                    c.post(base + "/v2/vectordb/entities/insert",
                           json={"collectionName": col, "data": data})
                return True
            if b == "weaviate":
                base = self._remote_base()
                with httpx.Client(timeout=timeout) as c:
                    for r in rows:
                        c.post(base + "/v1/objects", json={
                            "class": "AcronousAgentic", "id": str(uuid.uuid5(uuid.NAMESPACE_URL, r["id"])),
                            "properties": {"text": r["text"], "metadata": json.dumps(r["metadata"])},
                            "vector": r["vector"],
                        })
                return True
            if b == "chroma" and self._remote_base().startswith("http"):
                base = self._remote_base().rstrip("/")
                with httpx.Client(timeout=timeout) as c:
                    col_resp = c.post(base + "/api/v1/collections", json={"name": "acronous_agentic"})
                    col_id = col_resp.json().get("id") if col_resp.status_code < 400 else None
                    if col_id:
                        c.post(f"{base}/api/v1/collections/{col_id}/upsert", json={
                            "ids": [r["id"] for r in rows],
                            "embeddings": [r["vector"] for r in rows],
                            "documents": [r["text"] for r in rows],
                            "metadatas": [r["metadata"] for r in rows],
                        })
                return True
            if b == "pgvector":
                return self._pg_upsert(rows)
        except Exception as exc:
            logger.debug("vector remote upsert (%s) failed: %s", self.backend, exc)
            return False
        return False

    def _pg_upsert(self, rows: List[Dict[str, Any]]) -> bool:
        try:
            import psycopg2  # optional
        except Exception:
            return False
        try:
            conn = psycopg2.connect(self._remote_base(), connect_timeout=2)
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE IF NOT EXISTS agentic_vectors "
                            "(id text PRIMARY KEY, text text, metadata jsonb, embedding vector(128))")
                for r in rows:
                    cur.execute(
                        "INSERT INTO agentic_vectors (id, text, metadata, embedding) VALUES (%s,%s,%s,%s::vector) "
                        "ON CONFLICT (id) DO UPDATE SET text=EXCLUDED.text, metadata=EXCLUDED.metadata, "
                        "embedding=EXCLUDED.embedding",
                        (r["id"], r["text"], json.dumps(r["metadata"]), "[" + ",".join(map(str, r["vector"])) + "]"),
                    )
            conn.commit()
            conn.close()
            return True
        except Exception as exc:
            logger.debug("pgvector upsert failed: %s", exc)
            return False

    def _remote_query(self, text: str, k: int, vector: List[float]) -> List[Dict[str, Any]]:
        if not self._remote_ready():
            return []
        try:
            import httpx
            timeout = 1.2
            b = self.backend
            if b == "qdrant":
                col = os.getenv("ACRONOUS_QDRANT_COLLECTION", "acronous_agentic")
                resp = httpx.post(self._remote_base() + f"/collections/{col}/points/search",
                                  json={"vector": vector, "limit": k, "with_payload": True}, timeout=timeout)
                if resp.status_code >= 400:
                    return []
                return [{"id": str(p.get("id")), "text": (p.get("payload") or {}).get("text", ""),
                         "score": float(p.get("score") or 0),
                         "metadata": (p.get("payload") or {}).get("metadata") or {},
                         "source": b} for p in (resp.json().get("result") or [])]
            if b == "milvus":
                col = os.getenv("ACRONOUS_MILVUS_COLLECTION", "acronous_agentic")
                resp = httpx.post(self._remote_base() + "/v2/vectordb/entities/search",
                                  json={"collectionName": col, "data": [vector], "limit": k,
                                        "outputFields": ["id", "text"]}, timeout=timeout)
                if resp.status_code >= 400:
                    return []
                return [{"id": str(p.get("id")), "text": p.get("text", ""),
                         "score": float(p.get("distance") or 0), "metadata": {}, "source": b}
                        for p in (resp.json().get("data") or [])]
            if b == "weaviate":
                q = "{ Get { AcronousAgentic(nearVector: {vector: " + json.dumps(vector) + "}, limit: " + str(k) + ") { text metadata _additional { id distance } } } }"
                resp = httpx.post(self._remote_base() + "/v1/graphql", json={"query": q}, timeout=timeout)
                if resp.status_code >= 400:
                    return []
                items = ((resp.json().get("data") or {}).get("Get") or {}).get("AcronousAgentic") or []
                return [{"id": str((it.get("_additional") or {}).get("id") or ""),
                         "text": it.get("text", ""),
                         "score": float(1.0 - float((it.get("_additional") or {}).get("distance") or 1.0)),
                         "metadata": {}, "source": b} for it in items]
            if b == "pgvector":
                return self._pg_query(text, k, vector)
        except Exception as exc:
            logger.debug("vector remote query (%s) failed: %s", self.backend, exc)
        return []

    def _pg_query(self, text: str, k: int, vector: List[float]) -> List[Dict[str, Any]]:
        try:
            import psycopg2
        except Exception:
            return []
        try:
            conn = psycopg2.connect(self._remote_base(), connect_timeout=2)
            with conn.cursor() as cur:
                cur.execute("SELECT id, text, metadata, 1 - (embedding <=> %s::vector) "
                            "FROM agentic_vectors ORDER BY embedding <=> %s::vector LIMIT %s",
                            ("[" + ",".join(map(str, vector)) + "]",
                             "[" + ",".join(map(str, vector)) + "]", k))
                rows = cur.fetchall()
            conn.close()
            return [{"id": r[0], "text": r[1], "score": float(r[3] or 0),
                     "metadata": r[2] if isinstance(r[2], dict) else {}, "source": "pgvector"}
                    for r in rows]
        except Exception as exc:
            logger.debug("pgvector query failed: %s", exc)
            return []

    # ── public API ─────────────────────────────────────────────────────
    def upsert(self, items: Any) -> Dict[str, Any]:
        """Insert/replace documents. Accepts list of dicts or {id: text}."""
        normalized: List[Dict[str, Any]] = []
        if isinstance(items, dict) and "text" not in items:
            items = [{"id": k, "text": v} for k, v in items.items()]
        elif isinstance(items, dict):
            items = [items]
        for item in items or []:
            if isinstance(item, dict):
                rid = safe_text(item.get("id") or uuid.uuid4().hex[:16], 120)
                text = safe_text(item.get("text") or item.get("content") or "", 4000)
                meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                rid, text = safe_text(item[0], 120), safe_text(item[1], 4000)
                meta = {}
            else:
                continue
            if not text:
                continue
            normalized.append({"id": rid, "text": text, "metadata": meta,
                               "vector": self._embed(text)})
        if not normalized:
            return {"ok": True, "count": 0, "backend": self.backend}
        with self._lock:
            try:
                if self._conn is not None:
                    for r in normalized:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO agentic_vectors (id, text, metadata, vector, created_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (r["id"], r["text"], json.dumps(r["metadata"], ensure_ascii=False, default=str),
                             self._pack(r["vector"]), time.time()),
                        )
                    self._conn.commit()
                    # Bounded local store (matches RAG_MAX_DOCS ceiling).
                    cur = self._conn.execute("SELECT COUNT(*) FROM agentic_vectors")
                    if cur.fetchone()[0] > MAX_LOCAL_DOCS:
                        self._conn.execute(
                            "DELETE FROM agentic_vectors WHERE id IN "
                            "(SELECT id FROM agentic_vectors ORDER BY created_at ASC LIMIT ?)",
                            (MAX_LOCAL_DOCS // 10,),
                        )
                        self._conn.commit()
            except Exception as exc:
                logger.debug("vector local upsert failed: %s", exc)
        mirrored = self._remote_upsert(normalized) if self.backend != "local" else False
        return {"ok": True, "count": len(normalized), "backend": self.backend,
                "mirrored": mirrored, "dim": DIM}

    def query(self, text: str, k: int = 5, min_score: float = 0.0) -> List[Dict[str, Any]]:
        k = max(1, min(int(k or 5), 30))
        qvec = self._embed(text)
        rows = []
        with self._lock:
            try:
                if self._conn is not None:
                    rows = self._conn.execute(
                        "SELECT id, text, metadata, vector FROM agentic_vectors LIMIT ?",
                        (MAX_LOCAL_DOCS,),
                    ).fetchall()
            except Exception as exc:
                logger.debug("vector local query failed: %s", exc)
        out = []
        if rows:
            ids = [r[0] for r in rows]
            texts = [r[1] for r in rows]
            metas = []
            for r in rows:
                try:
                    metas.append(json.loads(r[2] or "{}"))
                except Exception:
                    metas.append({})
            if _np is not None:
                mat = _np.asarray([self._unpack(r[3]) for r in rows], dtype="float32")
                scores = (mat @ _np.asarray(qvec, dtype="float32")).tolist()
            else:
                scores = [sum(a * b for a, b in zip(self._unpack(r[3]), qvec)) for r in rows]
            ranked = sorted(range(len(scores)), key=lambda i: -scores[i])[:k]
            for i in ranked:
                if float(scores[i]) < min_score:
                    continue
                out.append({"id": ids[i], "text": texts[i], "score": round(float(scores[i]), 4),
                            "metadata": metas[i] if isinstance(metas[i], dict) else {}, "source": "local"})
        if self.backend != "local":
            for item in self._remote_query(text, k, qvec):
                if item.get("text") and float(item.get("score") or 0) >= min_score:
                    out.append(item)
        out.sort(key=lambda x: -float(x.get("score") or 0))
        return out[:k]

    def stats(self) -> Dict[str, Any]:
        docs = 0
        with self._lock:
            try:
                if self._conn is not None:
                    docs = int(self._conn.execute("SELECT COUNT(*) FROM agentic_vectors").fetchone()[0])
            except Exception:
                pass
        return {"backend": self.backend, "docs": docs, "dim": DIM,
                "numpy": _np is not None, "remote_configured": self._remote_ready(),
                "path": "DATA_DIR/agentic/vectors.db"}

    def close(self):
        with self._lock:
            try:
                if self._conn is not None:
                    self._conn.close()
            except Exception:
                pass
            self._conn = None


__all__ = ["VectorBackend", "hash_embed"]
