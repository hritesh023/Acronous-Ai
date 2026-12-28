"""Agent-to-Agent + Crew-style specialist orchestration (CPU-bounded, self-hosted).

Specialists run on the local Ollama via core.llm with short bounded prompts.
Optional remote A2A peers come from ACRONOUS_A2A_AGENTS (self-hosted JSON-RPC
tasks/send). At most 2 sub-agents are ever delegated to in one turn.
"""
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.context import estimate_tokens
from acronous_llm.agentic.observability import current_collector
from acronous_llm.agentic.utils import (guard_agentic_output, is_self_hosted_url,
                                        parse_json_object, safe_text, truncate)

logger = logging.getLogger(__name__)

SPECIALIST_ROLES: Dict[str, Dict[str, str]] = {
    "planner": {
        "description": "Breaks a request into a short, safe execution plan.",
        "prompt": "You are a concise planner. Return 2-4 short numbered steps. No preamble.",
    },
    "researcher": {
        "description": "Gathers and cross-checks facts from provided context.",
        "prompt": "You are a concise researcher. Use only provided facts. Reply in 2-4 sentences.",
    },
    "analyst": {
        "description": "Compares options and extracts key signals.",
        "prompt": "You are a concise analyst. Give key comparisons and trade-offs in 2-4 bullets.",
    },
    "coder": {
        "description": "Reviews or writes compact, production-ready code.",
        "prompt": "You are a concise coder. Provide complete minimal code in a fenced block, no comments by default.",
    },
    "folder_agent": {
        "description": "Structures safe folder trees and file organization.",
        "prompt": "You organize folder trees. Return a short list of relative paths with one-line purposes. No absolute paths or '..'.",
    },
    "critic": {
        "description": "Checks answers for errors, safety and completeness.",
        "prompt": "You are a strict reviewer. List at most 3 concrete issues or confirm 'looks good'.",
    },
}


class A2ACoordinator:
    def __init__(self, core_engine=None, config=None):
        self.core = core_engine
        self.config = config

    def _int(self, attr: str, env: str, default: int) -> int:
        val = getattr(self.config, attr, None) if self.config is not None else None
        if val is None or not str(val).strip():
            val = os.getenv(env, "")
        try:
            return max(1, int(val or default))
        except Exception:
            return default

    def remote_agents(self) -> List[Dict[str, str]]:
        raw = ""
        if self.config is not None and getattr(self.config, "A2A_AGENTS", None):
            raw = str(self.config.A2A_AGENTS)
        else:
            raw = os.getenv("ACRONOUS_A2A_AGENTS", "")
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except Exception:
            return []
        if not isinstance(items, list):
            return []
        out = []
        for item in items[:4]:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if is_self_hosted_url(url):
                out.append({"name": safe_text(item.get("name") or "peer", 80), "url": url})
        return out

    def select_roles(self, query: str) -> List[str]:
        q = str(query or "").lower()
        roles: List[str] = []
        if any(w in q for w in ("folder", "project", "tree", "files", " scaffold", "create app")):
            roles.append("folder_agent")
        if any(w in q for w in ("code", "function", "bug", "script", "implement", "python", "dart")):
            roles.append("coder")
        if any(w in q for w in ("latest", "research", "search", "find", "news", "source")):
            roles.append("researcher")
        if any(w in q for w in ("compare", "versus", " vs ", "analyze", "trade-off", "pros")):
            roles.append("analyst")
        if any(w in q for w in ("review", "check", "critique", "verify")):
            roles.append("critic")
        if not roles:
            roles.append("planner")
        return roles[:2]

    def delegate_local(self, role: str, task: str, context: str = "") -> Dict[str, Any]:
        t0 = time.time()
        role = role if role in SPECIALIST_ROLES else "planner"
        info = SPECIALIST_ROLES[role]
        collector = current_collector()
        prompt = (f"Task: {safe_text(task, 900)}\n"
                  + (f"Context: {safe_text(context, 800)}\n" if context else "")
                  + f"Role: {info['description']}")
        with collector.span(f"delegate:{role}", kind="delegate",
                            input_summary=truncate(prompt, 200),
                            tokens_in=estimate_tokens(prompt)) as sp:
            out = {"role": role, "source": "local", "ok": False, "output": ""}
            try:
                llm = getattr(self.core, "llm", None) if self.core is not None else None
                if llm is not None:
                    sampling_task = ("code" if role == "coder" else
                                     "deterministic" if role in ("critic", "folder_agent", "planner")
                                     else "reasoning")
                    sampling = llm.sampling_for_task(sampling_task)
                    text = llm.generate(
                        prompt, system_prompt=info["prompt"],
                        max_tokens=180, model=llm.model_for_task("fast"),
                        task=sampling_task,
                    )
                    sp.meta["temperature"] = sampling["temperature"]
                    if text and text.strip():
                        out["output"] = safe_text(text, 1200)
                        out["ok"] = True
            except Exception as exc:
                logger.debug("local delegate %s failed: %s", role, exc)
            if not out["ok"]:
                # Deterministic fallback so delegation still yields something useful.
                out["output"] = self._fallback(role, task)
            out["output"] = guard_agentic_output(out["output"], task)
            out["latency_ms"] = round((time.time() - t0) * 1000.0, 2)
            sp.output_summary = truncate(out["output"], 220)
            sp.tokens_out = estimate_tokens(out["output"])
            sp.status = "ok" if out["ok"] else "error"
            return out

    @staticmethod
    def _fallback(role: str, task: str) -> str:
        t = safe_text(task, 140)
        if role == "planner":
            return f"1. Clarify goal: {t}\n2. Gather relevant context\n3. Produce a concise answer"
        if role == "critic":
            return "Check that claims are grounded in provided context and avoid unsupported specifics."
        if role == "folder_agent":
            return "README.md, src/main.py, config.json, tests/test_main.py (all relative, traversal-safe)"
        if role == "coder":
            return "Implement minimal, complete code with no unnecessary comments and validate inputs."
        if role == "analyst":
            return f"Compare options for '{t}' on cost, clarity, and maintainability."
        return f"Review available context for '{t}' and cite concrete facts only."

    def delegate_remote(self, agent: Dict[str, str], task: str, context: str = "") -> Dict[str, Any]:
        t0 = time.time()
        collector = current_collector()
        with collector.span(f"delegate_remote:{agent.get('name', 'peer')}", kind="delegate",
                            input_summary=truncate(task, 200)) as sp:
            out = {"role": "remote:" + safe_text(agent.get("name") or "peer", 60),
                   "source": "a2a", "ok": False, "output": ""}
            try:
                if not is_self_hosted_url(agent.get("url", "")):
                    out["output"] = "remote agent endpoint is not self-hosted"
                    return out
                import httpx
                payload = {
                    "jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": "tasks/send",
                    "params": {"id": uuid.uuid4().hex[:12],
                               "message": {"role": "user", "parts": [
                                   {"text": safe_text(task, 1200) +
                                    ("\nContext: " + safe_text(context, 400) if context else "")}
                               ]}},
                }
                with httpx.Client(timeout=3.0) as client:
                    resp = client.post(agent["url"], json=payload)
                if resp.status_code < 400:
                    data = resp.json()
                    if "error" in data:
                        out["output"] = safe_text(data["error"], 300)
                    else:
                        result = data.get("result") or {}
                        parts = ((result.get("status") or {}).get("message") or {}).get("parts") or []
                        out["output"] = safe_text(" ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)), 1200)
                        out["ok"] = bool(out["output"])
                else:
                    out["output"] = f"remote agent returned HTTP {resp.status_code}"
            except Exception as exc:
                out["output"] = f"{type(exc).__name__}: {str(exc)[:140]}"
            out["latency_ms"] = round((time.time() - t0) * 1000.0, 2)
            sp.output_summary = truncate(out["output"], 220)
            sp.status = "ok" if out["ok"] else "error"
            return out

    def _crew_run(self, roles: List[str], task: str, context: str, max_delegates: int) -> Optional[Dict[str, Any]]:
        """Optional CrewAI path — bounded to <=2 agents, falls back to native."""
        try:
            from crewai import Agent, Task, Crew
            from acronous_llm.core.llm import LocalLLM
            from acronous_llm.config import AcronousConfig
            cfg = AcronousConfig()
            llm = LocalLLM(cfg)
            agents = []
            for role in roles[:max_delegates]:
                info = SPECIALIST_ROLES[role]
                agents.append(Agent(
                    role=role, goal=info["description"],
                    backstory=info["prompt"], verbose=False,
                    allow_delegation=False, max_iter=2, llm=None,
                ))
            tasks = [Task(description=safe_text(task, 700) + ("\n" + safe_text(context, 500) if context else ""),
                          expected_output="Short, grounded answer (<=4 sentences).",
                          agent=a) for a in agents]
            result = Crew(agents=agents, tasks=tasks, verbose=False).kickoff()
            return {"delegates": [{"role": r, "source": "crewai", "ok": True,
                                   "output": safe_text(result, 1200)} for r in roles[:max_delegates]],
                    "summary": safe_text(result, 1200), "count": len(agents)}
        except Exception as exc:
            logger.debug("crewai unavailable, using native coordinator: %s", exc)
            return None

    def run(self, task: str, context: str = "", max_delegates: Optional[int] = None) -> Dict[str, Any]:
        cap = max(1, min(int(max_delegates or self._int("AGENTIC_MAX_DELEGATES", "AGENTIC_MAX_DELEGATES", 2)), 2))
        roles = self.select_roles(task)[:cap]
        use_crew = False
        raw = getattr(self.config, "CREW_ENABLED", None) if self.config is not None else None
        if raw is None:
            raw = os.getenv("ACRONOUS_CREW_ENABLED", "false")
        use_crew = str(raw).strip().lower() in ("1", "true", "yes", "on")
        if use_crew:
            crew = self._crew_run(roles, task, context, cap)
            if crew is not None:
                return crew

        delegates: List[Dict[str, Any]] = []
        # Sequential on the 4-core CPU box (Ollama NUM_PARALLEL=1 serializes anyway).
        for role in roles:
            delegates.append(self.delegate_local(role, task, context))
        remaining = cap - len(delegates)
        for peer in self.remote_agents()[:max(0, remaining)]:
            delegates.append(self.delegate_remote(peer, task, context))
        summary = "\n".join(f"[{d['role']}] {d['output']}" for d in delegates if d.get("output"))[:2000]
        return {"delegates": delegates[:cap], "summary": summary, "count": min(len(delegates), cap)}


__all__ = ["A2ACoordinator", "SPECIALIST_ROLES"]
