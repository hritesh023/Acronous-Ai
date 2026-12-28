"""Self-hosted workflow connectors (n8n, Dify, Flowise, Langflow).

All endpoints come from env vars and must resolve to local/self-hosted hosts
unless explicitly allowlisted. Every trigger is span-traced and never raises.
"""
import logging
import os
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.context import estimate_tokens
from acronous_llm.agentic.observability import current_collector
from acronous_llm.agentic.utils import is_self_hosted_url, safe_text, truncate

logger = logging.getLogger(__name__)

PLATFORM_ENV = {
    "n8n": ("N8N_HOST", "N8N_API_KEY"),
    "dify": ("DIFY_HOST", "DIFY_API_KEY"),
    "flowise": ("FLOWISE_HOST", "FLOWISE_API_KEY"),
    "langflow": ("LANGFLOW_HOST", "LANGFLOW_API_KEY"),
}


class WorkflowConnector:
    def __init__(self, config=None):
        self.config = config

    def _env(self, name: str) -> str:
        cfg = getattr(self.config, name, None) if self.config is not None else None
        return str(cfg or os.getenv(name, "") or "").strip()

    def _endpoint(self, platform: str, workflow_id: str = "", webhook_path: str = "") -> tuple:
        """Return (url, headers, body) for a self-hosted workflow platform."""
        p = platform.lower().strip()
        wf = safe_text(workflow_id, 120)
        payload_safe = webhook_path.strip()
        if p == "n8n":
            host = self._env("N8N_HOST").rstrip("/")
            path = payload_safe or self._env("N8N_WEBHOOK_PATH") or f"/webhook/{wf or 'acronous'}"
            if not path.startswith("/"):
                path = "/" + path
            headers = {}
            key = self._env("N8N_API_KEY")
            if key:
                headers["X-N8N-API-KEY"] = key
            return host + path, headers, "raw"
        if p == "dify":
            host = self._env("DIFY_HOST").rstrip("/")
            headers = {}
            key = self._env("DIFY_API_KEY")
            if key:
                headers["Authorization"] = "Bearer " + key
            return host + "/v1/workflows/run", headers, "dify"
        if p == "flowise":
            host = self._env("FLOWISE_HOST").rstrip("/")
            headers = {}
            key = self._env("FLOWISE_API_KEY")
            if key:
                headers["Authorization"] = "Bearer " + key
            return host + f"/api/v1/prediction/{wf}", headers, "flowise"
        if p == "langflow":
            host = self._env("LANGFLOW_HOST").rstrip("/")
            headers = {}
            key = self._env("LANGFLOW_API_KEY")
            if key:
                headers["Authorization"] = "Bearer " + key
            return host + f"/api/v1/run/{wf}", headers, "langflow"
        return "", {}, ""

    def list_configured(self) -> List[Dict[str, Any]]:
        out = []
        for platform, (host_var, _key_var) in PLATFORM_ENV.items():
            host = self._env(host_var)
            out.append({
                "platform": platform,
                "configured": bool(host),
                "host": host or None,
                "self_hosted": is_self_hosted_url(host) if host else False,
            })
        return out

    def trigger(self, platform: str, workflow_id: str = "", payload: Optional[Dict[str, Any]] = None,
                webhook_path: str = "", timeout_s: float = 5.0) -> Dict[str, Any]:
        p = safe_text(platform, 40).lower().strip()
        body = payload if isinstance(payload, dict) else {}
        collector = current_collector()
        with collector.span(f"workflow:{p or 'unknown'}", kind="workflow",
                            input_summary=truncate(str(body), 200),
                            tokens_in=estimate_tokens(str(body))) as sp:
            out: Dict[str, Any] = {"ok": False, "platform": p, "workflow_id": safe_text(workflow_id, 120)}
            try:
                if p not in PLATFORM_ENV:
                    out["error"] = f"unsupported platform: {p}"
                    return out
                host_var, _ = PLATFORM_ENV[p]
                if not self._env(host_var):
                    out["error"] = f"platform not configured: {p}"
                    return out
                url, headers, shape = self._endpoint(p, workflow_id, webhook_path)
                if not is_self_hosted_url(url):
                    out["error"] = "only self-hosted workflow endpoints are allowed"
                    return out
                import httpx
                if shape == "dify":
                    post_body = {"inputs": body, "response_mode": "blocking", "user": "acronous-agentic"}
                elif shape == "flowise":
                    post_body = {"question": safe_text(body.get("question") or body.get("message") or "", 2000),
                                 "overrideConfig": body}
                elif shape == "langflow":
                    post_body = {"input_value": safe_text(body.get("question") or body.get("message") or "", 2000),
                                 "output_type": "chat", "input_type": "chat", "tweaks": body}
                else:
                    post_body = body
                timeout = max(0.5, min(float(timeout_s or 5.0), 10.0))
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(url, json=post_body, headers=headers)
                out["status"] = resp.status_code
                out["ok"] = resp.status_code < 400
                try:
                    out["result"] = resp.json()
                except Exception:
                    out["result"] = safe_text(resp.text, 1200)
                if not out["ok"]:
                    out["error"] = f"workflow returned HTTP {resp.status_code}"
            except Exception as exc:
                out["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            brief = truncate(str(out.get("result") or out.get("error") or ""), 220)
            sp.output_summary = brief
            sp.tokens_out = estimate_tokens(brief)
            sp.status = "ok" if out.get("ok") else "error"
            if not out.get("ok"):
                sp.error = out.get("error", "")
            return out


__all__ = ["WorkflowConnector", "PLATFORM_ENV"]
