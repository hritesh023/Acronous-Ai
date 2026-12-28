"""VPS-local folder intelligence entitlements (no Cloudflare dependency).

Plan state lives in DATA_DIR/agentic/entitlements.db and is written only by
trusted billing sync (`X-Acronous-Sync-Secret`). Navigwiz is exempted via the
trusted internal header pair. Optional ACRONOUS_BILLING_STATUS_URL is consulted
only when explicitly configured.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.utils import agentic_dir, env_flag, is_self_hosted_url, safe_text

logger = logging.getLogger(__name__)

UPGRADE_URL = "https://acronous.com/pricing.html#ai"
PAYWALL_RESPONSE = (
    "AI folder creation and analysis is included with Acronous AI Pro and Ultra."
)
DEFAULT_PRO_PLANS = ("ai_pro_monthly", "ai_ultra_monthly")


class FolderPaywall(Exception):
    """Raised when folder intelligence is gated for a non-Pro/Ultra user."""
    code = "paywall"
    status_code = 402

    def __init__(self, user_key: str = "shared"):
        self.payload = {
            "type": "paywall",
            "error": "quota_exceeded",
            "feature": "folder_intelligence",
            "product": "acronous_ai",
            "plan_required": "ai_pro_monthly",
            "upgrade_url": UPGRADE_URL,
            "response": PAYWALL_RESPONSE,
            "user_key": safe_text(user_key, 80),
        }
        super().__init__(PAYWALL_RESPONSE)


class FolderEntitlements:
    def __init__(self, config=None):
        self.config = config
        self._lock = threading.RLock()
        self._path = agentic_dir() / "entitlements.db"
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
                CREATE TABLE IF NOT EXISTS folder_entitlements (
                    user_key TEXT PRIMARY KEY,
                    plan TEXT,
                    until_ms INTEGER,
                    updated_ms INTEGER
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS mcp_api_keys (
                    key_hash TEXT PRIMARY KEY,
                    user_key TEXT,
                    credits INTEGER,
                    created_ms INTEGER
                )
            """)
            self._conn.commit()
        except Exception as exc:
            logger.warning("entitlements db init failed: %s", exc)
            self._conn = None

    @staticmethod
    def safe_user_key(user_key: Any) -> str:
        s = re.sub(r"[^A-Za-z0-9_-]+", "-", safe_text(user_key, 160)).strip("-").lower()
        return (s or "shared")[:48]

    @property
    def pro_plans(self) -> set:
        raw = ""
        if self.config is not None:
            raw = str(getattr(self.config, "FOLDER_PLANS", "") or "")
        if not raw:
            raw = os.getenv("ACRONOUS_FOLDER_PLANS", "")
        plans = [p.strip().lower() for p in raw.split(",") if p.strip()]
        return set(plans or DEFAULT_PRO_PLANS)

    def is_pro(self, plan: Any) -> bool:
        return str(plan or "").strip().lower() in self.pro_plans

    def sync(self, user_key: str, plan: str, until_ms: Any) -> Dict[str, Any]:
        u = self.safe_user_key(user_key)
        p = safe_text(plan, 80).strip().lower()
        try:
            until = int(float(until_ms or 0))
        except Exception:
            until = 0
        with self._lock:
            try:
                if self._conn is not None:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO folder_entitlements (user_key, plan, until_ms, updated_ms) "
                        "VALUES (?, ?, ?, ?)",
                        (u, p, until, int(time.time() * 1000)),
                    )
                    self._conn.commit()
            except Exception as exc:
                logger.debug("entitlements sync failed: %s", exc)
                return {"ok": False, "user_key": u}
        return {"ok": True, "user_key": u, "plan": p, "until_ms": until}

    def sync_many(self, items: Any) -> int:
        count = 0
        for item in items or []:
            if not isinstance(item, dict):
                continue
            if self.sync(item.get("user_key"), item.get("plan"), item.get("until_ms")).get("ok"):
                count += 1
        return count

    def plan_for(self, user_key: str) -> Optional[str]:
        u = self.safe_user_key(user_key)
        now_ms = int(time.time() * 1000)
        with self._lock:
            try:
                if self._conn is None:
                    return None
                row = self._conn.execute(
                    "SELECT plan, until_ms FROM folder_entitlements WHERE user_key=?", (u,)
                ).fetchone()
            except Exception as exc:
                logger.debug("entitlements read failed: %s", exc)
                return None
        if not row:
            return None
        plan = row[0] or None
        until = int(row[1] or 0)
        if until > 0 and until < now_ms:
            return None
        return plan

    def _remote_plan(self, user_key: str) -> Optional[str]:
        """Optional VPS-configured billing status URL; never called by default."""
        url = str(getattr(self.config, "BILLING_STATUS_URL", "")
                  if self.config is not None else "") or os.getenv("ACRONOUS_BILLING_STATUS_URL", "")
        url = url.strip().rstrip("/")
        if not url or not is_self_hosted_url(url):
            return None
        try:
            import httpx
            headers = {}
            secret = os.getenv("ACRONOUS_INTERNAL_SECRET", "")
            if secret:
                headers["X-Acronous-Internal-Key"] = secret
            with httpx.Client(timeout=1.0) as client:
                resp = client.get(url, params={"user_key": self.safe_user_key(user_key)}, headers=headers)
                if resp.status_code >= 400:
                    return None
                data = resp.json()
                return data.get("ai_plan") or data.get("plan")
        except Exception as exc:
            logger.debug("billing status lookup unavailable: %s", exc)
            return None

    def status(self, user_key: str, plan_header: str = "") -> Dict[str, Any]:
        u = self.safe_user_key(user_key)
        plan = safe_text(plan_header, 80).strip().lower() or self.plan_for(u)
        if not plan:
            plan = self._remote_plan(u)
        return {"user_key": u, "plan": plan, "folder_intelligence": self.is_pro(plan)}

    def require_folder_intelligence(self, user_key: str, plan_header: str = "",
                                    internal_key: str = "", source: str = "") -> Dict[str, Any]:
        """Enforce Pro/Ultra gate for AI folder intelligence on the VPS."""
        u = self.safe_user_key(user_key)
        gate_raw = os.getenv("ACRONOUS_FOLDER_GATE", "")
        if self.config is not None and getattr(self.config, "FOLDER_GATE", None) is not None:
            gate_raw = str(self.config.FOLDER_GATE)
        gate = env_flag_from(gate_raw, True)
        if not gate:
            return {"allowed": True, "user_key": u, "reason": "gate_disabled"}

        secret = os.getenv("ACRONOUS_INTERNAL_SECRET", "")
        if self.config is not None and getattr(self.config, "INTERNAL_SECRET", None):
            secret = str(self.config.INTERNAL_SECRET)
        # Trusted internal callers have already enforced their own billing
        # (Navigwiz free folder tier / Acronous API-key credits / Pro plan).
        if (secret and internal_key and source in ("navigwiz", "acronous_mcp", "acronous_ai")
                and hmac.compare_digest(str(internal_key).encode("utf-8", "replace"),
                                        str(secret).encode("utf-8", "replace"))):
            return {"allowed": True, "user_key": u, "reason": "internal_" + source}

        plan = safe_text(plan_header, 80).strip().lower() or self.plan_for(u)
        if not plan or not self.is_pro(plan):
            plan = self._remote_plan(u)
        if self.is_pro(plan):
            return {"allowed": True, "user_key": u, "plan": plan, "reason": "entitled"}
        raise FolderPaywall(u)

    # ── VPS-local MCP API keys (no Cloudflare KV) ─────────────────────
    @staticmethod
    def _key_hash(api_key: str) -> str:
        return hashlib.sha256(str(api_key or "").encode("utf-8")).hexdigest()

    def create_api_key(self, user_key: str = "shared", credits: int = 25) -> Dict[str, Any]:
        raw = "ak_" + hashlib.sha256(os.urandom(24)).hexdigest()[:32]
        digest = self._key_hash(raw)
        u = self.safe_user_key(user_key)
        try:
            c = max(0, int(credits or 0))
        except Exception:
            c = 25
        with self._lock:
            try:
                if self._conn is not None:
                    self._conn.execute(
                        "INSERT INTO mcp_api_keys (key_hash, user_key, credits, created_ms) VALUES (?, ?, ?, ?)",
                        (digest, u, c, int(time.time() * 1000)),
                    )
                    self._conn.commit()
            except Exception as exc:
                logger.debug("api key create failed: %s", exc)
                return {"ok": False}
        return {"ok": True, "api_key": raw, "user_key": u, "credits": c}

    def revoke_api_key(self, api_key_or_hash: str) -> Dict[str, Any]:
        val = safe_text(api_key_or_hash, 200).strip()
        if not val:
            return {"ok": False, "deleted": 0}
        digest = val if len(val) == 64 and all(ch in "0123456789abcdef" for ch in val.lower()) else self._key_hash(val)
        deleted = 0
        with self._lock:
            try:
                if self._conn is not None:
                    cur = self._conn.execute("DELETE FROM mcp_api_keys WHERE key_hash=?", (digest.lower(),))
                    deleted = cur.rowcount
                    self._conn.commit()
            except Exception as exc:
                logger.debug("api key revoke failed: %s", exc)
        return {"ok": True, "deleted": int(deleted)}

    def verify_api_key(self, api_key: str) -> Optional[Dict[str, Any]]:
        """Exact secret match or SHA-256 hash match against VPS-local key store."""
        val = safe_text(api_key, 300).strip()
        if not val:
            return None
        env_key = os.getenv("ACRONOUS_MCP_API_KEY", "")
        if self.config is not None and getattr(self.config, "MCP_API_KEY", None):
            env_key = str(self.config.MCP_API_KEY)
        if env_key:
            env_b = env_key.encode("utf-8", "replace")
            val_b = val.encode("utf-8", "replace")
            env_hash = hashlib.sha256(env_b).hexdigest().encode("ascii")
            if hmac.compare_digest(val_b, env_b) or hmac.compare_digest(val_b, env_hash):
                return {"user_key": "env", "source": "env", "credits": -1}
        digest = self._key_hash(val)
        with self._lock:
            try:
                if self._conn is None:
                    return None
                row = self._conn.execute(
                    "SELECT key_hash, user_key, credits FROM mcp_api_keys WHERE key_hash=?", (digest,)
                ).fetchone()
            except Exception as exc:
                logger.debug("api key lookup failed: %s", exc)
                return None
        if not row:
            return None
        if not hmac.compare_digest(str(row[0] or "").encode("ascii", "replace"), digest.encode("ascii", "replace")):
            return None
        if int(row[2] or 0) <= 0:
            return None
        return {"user_key": row[1] or "shared", "credits": int(row[2]), "source": "local"}

    def api_key_stats(self) -> Dict[str, Any]:
        count = 0
        with self._lock:
            try:
                if self._conn is not None:
                    count = int(self._conn.execute("SELECT COUNT(*) FROM mcp_api_keys").fetchone()[0])
            except Exception:
                pass
        return {"local_keys": count, "env_key_configured": bool(
            (self.config.MCP_API_KEY if self.config is not None else "") or os.getenv("ACRONOUS_MCP_API_KEY", "")
        )}


def env_flag_from(raw: Any, default: bool = False) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


__all__ = ["FolderEntitlements", "FolderPaywall", "PAYWALL_RESPONSE", "UPGRADE_URL"]
