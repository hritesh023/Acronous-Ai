"""Acronous MCP client + server (JSON-RPC 2.0, VPS-local by default).

Default ACRONOUS_MCP_URL is http://brain:8000/v1/mcp — no Cloudflare KV or
Workers involved. Keys are verified against ACRONOUS_MCP_API_KEY or the local
SQLite mcp_api_keys table via FolderEntitlements; secrets are never logged.
"""
import json
import logging
import os
import uuid
from typing import Any, Dict, Optional

from acronous_llm.agentic.context import estimate_tokens
from acronous_llm.agentic.observability import current_collector
from acronous_llm.agentic.schemas import ToolCall
from acronous_llm.agentic.utils import is_self_hosted_url, safe_text, truncate

logger = logging.getLogger(__name__)

DEFAULT_MCP_URL = "http://brain:8000/v1/mcp"
PROTOCOL_VERSION = "2024-11-05"


class AcronousMcpClient:
    """Speaks MCP JSON-RPC 2.0 to a configured (self-hosted) MCP endpoint."""

    def __init__(self, url: Optional[str] = None, api_key: Optional[str] = None,
                 config=None, timeout_s: float = 4.0):
        self.config = config
        raw = url or (getattr(config, "MCP_URL", "") if config is not None else "") or os.getenv("ACRONOUS_MCP_URL", "")
        self.url = str(raw or DEFAULT_MCP_URL).strip()
        self.api_key = str(api_key or (getattr(config, "MCP_API_KEY", "") if config is not None else "")
                           or os.getenv("ACRONOUS_MCP_API_KEY", "") or "").strip()
        self.timeout_s = max(0.5, min(float(timeout_s or 4.0), 10.0))
        self._req_id = 0

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._req_id += 1
        payload = {"jsonrpc": "2.0", "id": self._req_id, "method": method,
                   "params": params or {}}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
            headers["X-Api-Key"] = self.api_key
        if not is_self_hosted_url(self.url):
            return {"ok": False, "error": "only self-hosted MCP endpoints are allowed"}
        try:
            import httpx
            with httpx.Client(timeout=self.timeout_s) as client:
                resp = client.post(self.url, json=payload, headers=headers)
            body = resp.text.strip()
            data = None
            if body.startswith("{"):
                data = json.loads(body)
            else:
                for line in body.splitlines():
                    if line.startswith("data:"):
                        piece = line[5:].strip()
                        if piece and piece != "[DONE]":
                            try:
                                data = json.loads(piece)
                                if "result" in data or "error" in data:
                                    break
                            except Exception:
                                continue
            if data is None:
                return {"ok": False, "error": f"invalid MCP response (HTTP {resp.status_code})"}
            if "error" in data:
                err = data.get("error") or {}
                return {"ok": False, "error": safe_text(err.get("message") or err, 300),
                        "code": err.get("code")}
            return {"ok": True, "result": data.get("result") or {}, "raw": data}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

    def initialize(self) -> Dict[str, Any]:
        return self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "acronous-agentic", "version": "1.0.0"},
        })

    def list_tools(self) -> Dict[str, Any]:
        return self._rpc("tools/list", {})

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._rpc("tools/call", {"name": safe_text(name, 120),
                                        "arguments": arguments if isinstance(arguments, dict) else {}})


class AcronousMcpServer:
    """Exposes the local ToolRegistry via MCP JSON-RPC 2.0 on the VPS."""

    def __init__(self, registry=None, entitlements=None, config=None,
                 api_key: Optional[str] = None, required: Optional[bool] = None):
        self.config = config
        self.registry = registry
        self.entitlements = entitlements
        self.api_key = str(api_key or (getattr(config, "MCP_API_KEY", "") if config is not None else "")
                           or os.getenv("ACRONOUS_MCP_API_KEY", "") or "")
        raw = required
        if raw is None:
            raw = getattr(config, "MCP_REQUIRED", None) if config is not None else None
        if raw is None:
            raw = os.getenv("ACRONOUS_MCP_REQUIRED", "false")
        if isinstance(raw, bool):
            self.required = raw
        else:
            self.required = str(raw).strip().lower() in ("1", "true", "yes", "on")

    def _error(self, req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": code, "message": safe_text(message, 240)}}

    def _result(self, req_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def handle_jsonrpc(self, request: Any, api_key: str = "") -> Dict[str, Any]:
        """Handle one MCP JSON-RPC request object; never raises."""
        if not isinstance(request, dict):
            return self._error(None, -32600, "invalid request")
        req_id = request.get("id")
        method = str(request.get("method") or "").strip()
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        collector = current_collector()
        with collector.span(f"mcp:{method or 'unknown'}", kind="mcp",
                            input_summary=truncate(method, 120),
                            tokens_in=estimate_tokens(method)) as sp:
            out: Dict[str, Any]
            try:
                if method == "initialize":
                    out = self._result(req_id, {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "acronous-agentic", "version": "1.0.0"},
                    })
                elif method in ("ping",):
                    out = self._result(req_id, {})
                elif method in ("tools/list", "list_tools"):
                    tools = self.registry.mcp_tools() if self.registry is not None else []
                    out = self._result(req_id, {"tools": tools})
                elif method in ("tools/call", "call_tool"):
                    if self.required:
                        verified = None
                        if self.entitlements is not None:
                            verified = self.entitlements.verify_api_key(api_key)
                        if verified is None:
                            out = self._error(req_id, -32001, "valid MCP API key required")
                        else:
                            out = self._call(req_id, params, verified.get("user_key", "shared"))
                    else:
                        out = self._call(req_id, params, "shared")
                else:
                    out = self._error(req_id, -32601, f"method not found: {method[:80]}")
            except Exception as exc:
                logger.debug("mcp handle failed: %s", exc)
                out = self._error(req_id, -32603, "internal error")
            sp.output_summary = truncate(str(out.get("error") or out.get("result") or ""), 200)
            sp.status = "ok" if "error" not in out else "error"
            if "error" in out:
                sp.error = str(out["error"].get("message", ""))[:200]
            return out

    def _call(self, req_id: Any, params: Dict[str, Any], user_key: str) -> Dict[str, Any]:
        name = safe_text(params.get("name") or params.get("tool"), 120)
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not name:
            return self._error(req_id, -32602, "missing tool name")
        if self.registry is None or name not in self.registry.tools:
            return self._error(req_id, -32602, f"unknown tool: {name}")
        result = self.registry.execute(ToolCall(name=name, arguments=args), user_key=user_key)
        text = json.dumps(result.payload(), ensure_ascii=False, default=str)
        return self._result(req_id, {
            "content": [{"type": "text", "text": text[:8000]}],
            "isError": not result.ok,
        })


__all__ = ["AcronousMcpClient", "AcronousMcpServer", "DEFAULT_MCP_URL"]
