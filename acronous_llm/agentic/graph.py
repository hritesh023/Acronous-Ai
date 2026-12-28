"""Stateful agentic workflow graph: plan → assemble_context → delegate → tool_loop → reflect → respond.

Uses langgraph.graph.StateGraph when installed, otherwise an equivalent
deterministic Python state machine. Both paths share node handlers, conditional
routing, step/deadline budgets, VPS checkpoints, and per-node spans.
"""
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Dict, Optional

from acronous_llm.agentic.context import estimate_tokens
from acronous_llm.agentic.observability import current_collector
from acronous_llm.agentic.utils import agentic_dir, dump_model, safe_text, truncate

logger = logging.getLogger(__name__)

NODES = ("plan", "assemble_context", "delegate", "tool_loop", "reflect", "respond")


class AgenticGraph:
    def __init__(self, config=None, handlers: Optional[Dict[str, Any]] = None):
        self.config = config
        self.handlers: Dict[str, Any] = dict(handlers or {})
        self._checkpoint_dir = agentic_dir() / "checkpoints"
        try:
            self._checkpoint_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        self._compiled = None
        self._langgraph_checked = False

    def _int(self, attr: str, env: str, default: int) -> int:
        val = getattr(self.config, attr, None) if self.config is not None else None
        if val is None or not str(val).strip():
            val = os.getenv(env, "")
        try:
            return max(1, int(val or default))
        except Exception:
            return default

    def _float(self, attr: str, env: str, default: float) -> float:
        val = getattr(self.config, attr, None) if self.config is not None else None
        if val is None or not str(val).strip():
            val = os.getenv(env, "")
        try:
            return max(1.0, float(val or default))
        except Exception:
            return default

    # ── checkpoints (VPS-local, bounded) ──────────────────────────────
    @staticmethod
    def _safe_session(session_id: str) -> str:
        return re.sub(r"[^A-Za-z0-9_-]+", "-", safe_text(session_id or "default", 80)).strip("-") or "default"

    def checkpoint(self, state: Dict[str, Any]) -> bool:
        try:
            sid = self._safe_session(str(state.get("session_id") or "default"))
            path = self._checkpoint_dir / f"{sid}.json"
            tmp = path.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dump_model(state), f, ensure_ascii=False, default=str)
            os.replace(tmp, path)
            files = sorted(self._checkpoint_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for stale in files[30:]:
                try:
                    stale.unlink()
                except Exception:
                    pass
            return True
        except Exception as exc:
            logger.debug("checkpoint failed: %s", exc)
            return False

    def restore(self, session_id: str) -> Optional[Dict[str, Any]]:
        try:
            path = self._checkpoint_dir / f"{self._safe_session(session_id)}.json"
            if not path.is_file():
                return None
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    # ── node execution + conditional routing ──────────────────────────
    def _run_node(self, name: str, state: Dict[str, Any]) -> Dict[str, Any]:
        budget = int(state.get("budget") or self._int("AGENTIC_MAX_STEPS", "AGENTIC_MAX_STEPS", 6))
        deadline = float(state.get("deadline") or (time.time() + self._float("AGENTIC_DEADLINE_S", "AGENTIC_DEADLINE_S", 60)))
        if state.get("step", 0) >= budget or time.time() > deadline:
            state["needs_tools"] = False
            state["needs_delegate"] = False
            state["retry"] = False
            state["_next"] = "respond"
            return state
        handler = self.handlers.get(name)
        collector = current_collector()
        t0 = time.time()
        input_brief = truncate(str(state.get("query") or ""), 200)
        with collector.span(f"graph:{name}", kind="graph_node",
                            input_summary=input_brief,
                            tokens_in=estimate_tokens(input_brief)) as sp:
            try:
                if handler is not None:
                    patch = handler(state)
                    if isinstance(patch, dict):
                        state.update(patch)
            except Exception as exc:
                logger.debug("graph node %s failed: %s", name, exc)
                state.setdefault("errors", []).append(f"{name}: {str(exc)[:160]}")
                if name != "respond" and not state.get("response"):
                    state["response"] = ""
            state["step"] = int(state.get("step", 0)) + 1
            state["node"] = name
            state["steps"].append({
                "node": name,
                "duration_ms": round((time.time() - t0) * 1000.0, 2),
                "status": "error" if (state.get("errors") and state["errors"][-1].startswith(name + ":")) else "ok",
            })
            sp.output_summary = truncate(str(state.get("response") or state.get("status") or "ok"), 220)
            sp.tokens_out = estimate_tokens(str(state.get("response") or ""))
        state["_next"] = self._route(name, state)
        self.checkpoint(state)
        return state

    def _route(self, name: str, state: Dict[str, Any]) -> str:
        budget = int(state.get("budget") or 6)
        deadline = float(state.get("deadline") or (time.time() + 60))
        if time.time() > deadline or state.get("step", 0) >= budget:
            return "respond" if name != "respond" else "__end__"
        if name == "plan":
            return "assemble_context"
        if name == "assemble_context":
            if state.get("needs_tools"):
                return "tool_loop"
            if state.get("needs_delegate"):
                return "delegate"
            return "reflect"
        if name == "delegate":
            return "tool_loop" if state.get("needs_tools") else "reflect"
        if name == "tool_loop":
            if state.get("more_tools") and state.get("tool_loops", 0) < 2:
                return "tool_loop"
            return "reflect"
        if name == "reflect":
            if state.get("retry") and state.get("reflections", 0) < 1:
                return "assemble_context"
            return "respond"
        return "__end__"

    # ── LangGraph path (optional) ─────────────────────────────────────
    def _try_langgraph(self, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self._langgraph_checked:
            self._langgraph_checked = True
            try:
                from typing import Any as _Any, Dict as _Dict
                from langgraph.graph import StateGraph, END

                class _AgentState(_Dict[str, _Any], total=False):
                    pass

                builder = StateGraph(_AgentState)
                for name in NODES:
                    def _make(n):
                        return lambda s: self._run_node(n, s)
                    builder.add_node(name, _make(name))
                builder.set_entry_point("plan")
                for name in NODES:
                    builder.add_conditional_edges(
                        name, lambda s, n=name: s.get("_next") or self._route(n, s)
                    )
                self._compiled = builder.compile()
                logger.info("agentic graph: using langgraph StateGraph")
            except Exception as exc:
                logger.debug("langgraph unavailable (%s), using native state machine", exc)
                self._compiled = None
        if self._compiled is None:
            return None
        try:
            out = self._compiled.invoke(state)
            return out if isinstance(out, dict) else state
        except Exception as exc:
            logger.debug("langgraph run failed, falling back to native: %s", exc)
            return None

    def _native_run(self, state: Dict[str, Any]) -> Dict[str, Any]:
        node = "plan"
        visited = 0
        while node in NODES and visited < 24:
            self._run_node(node, state)
            visited += 1
            nxt = state.get("_next") or "__end__"
            if nxt not in NODES:
                break
            if nxt == "respond":
                self._run_node("respond", state)
                break
            node = nxt
        return state

    def run(self, state: Dict[str, Any], resume: bool = False) -> Dict[str, Any]:
        max_steps = self._int("AGENTIC_MAX_STEPS", "AGENTIC_MAX_STEPS", 6)
        deadline_s = self._float("AGENTIC_DEADLINE_S", "AGENTIC_DEADLINE_S", 60)
        sid = str(state.get("session_id") or "default")
        if resume:
            saved = self.restore(sid)
            if saved:
                state = {**saved, **{k: v for k, v in state.items() if v not in (None, "")}}
        state.setdefault("query", "")
        state.setdefault("session_id", "default")
        state.setdefault("messages", [])
        state.setdefault("steps", [])
        state.setdefault("errors", [])
        state.setdefault("response", "")
        state.setdefault("tools_used", [])
        state.setdefault("tool_results", [])
        state.setdefault("delegates", [])
        state.setdefault("step", 0)
        state.setdefault("budget", max_steps)
        state.setdefault("deadline", time.time() + deadline_s)
        state["status"] = "running"
        result = self._try_langgraph(state)
        if result is None:
            result = self._native_run(state)
        result["status"] = "done" if result.get("response") else "empty"
        return result


__all__ = ["AgenticGraph", "NODES"]
