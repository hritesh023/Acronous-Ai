"""AcronousAgenticEngine — wires the full self-hosted agentic stack together.

All runtime state (folders, traces, memory, vectors, entitlements, checkpoints)
is stored on the Contabo VPS under DATA_DIR. No Cloudflare Workers/KV required.
"""
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.a2a import A2ACoordinator, SPECIALIST_ROLES
from acronous_llm.agentic.context import ContextAssembler, estimate_tokens
from acronous_llm.agentic.entitlements import FolderEntitlements
from acronous_llm.agentic.graph import AgenticGraph, NODES
from acronous_llm.agentic.mcp import AcronousMcpClient, AcronousMcpServer
from acronous_llm.agentic.memory import MemoryAdapter
from acronous_llm.agentic.observability import TraceCollector, current_collector
from acronous_llm.agentic.schemas import ToolCall
from acronous_llm.agentic.tools import ToolRegistry, analyze_folder_files, generate_folder_plan, plan_to_files
from acronous_llm.agentic.utils import dump_model, guard_agentic_output, safe_text, truncate
from acronous_llm.agentic.vector import VectorBackend
from acronous_llm.agentic.workflows import WorkflowConnector
from acronous_llm.agentic.workspace import FolderStorageFull, FolderWorkspace

logger = logging.getLogger(__name__)

_GREETING_RE = re.compile(
    r"^\s*(hi|hello|hey|yo|thanks|thank you|bye|goodbye|ok|okay|yes|no)\s*[!?.]*\s*$",
    re.IGNORECASE,
)


def _trace_payload(trace: Any) -> Dict[str, Any]:
    data = dump_model(trace)
    return {
        "trace_id": data.get("trace_id", ""),
        "name": data.get("name", ""),
        "session_id": data.get("session_id", "default"),
        "status": data.get("status", "ok"),
        "latency_ms": data.get("latency_ms", 0.0),
        "tokens_in": data.get("tokens_in", 0),
        "tokens_out": data.get("tokens_out", 0),
        "spans": data.get("spans") or [],
    }


class AcronousAgenticEngine:
    def __init__(self, core_engine, agent_engine=None, config=None):
        from acronous_llm.config import AcronousConfig
        self.config = config or AcronousConfig()
        self.core = core_engine
        self.agent_engine = agent_engine

        self.trace_collector = TraceCollector(
            trace_limit=getattr(self.config, "AGENTIC_TRACE_MAX", 500),
            export_timeout=getattr(self.config, "AGENTIC_EXPORTER_TIMEOUT_S", 1.0),
        )
        self.workspace = FolderWorkspace(config=self.config)
        self.entitlements = FolderEntitlements(config=self.config)
        self.memory = MemoryAdapter(config=self.config, core_engine=core_engine)
        self.vector = VectorBackend(config=self.config)
        self.context = ContextAssembler(config=self.config, core_engine=core_engine)
        self.tools = ToolRegistry(
            core_engine=core_engine, config=self.config,
            workspace=self.workspace, memory_adapter=self.memory,
            vector_backend=self.vector,
        )
        self.workflows = WorkflowConnector(config=self.config)
        self.a2a = A2ACoordinator(core_engine=core_engine, config=self.config)
        self.mcp_client = AcronousMcpClient(config=self.config)
        self.mcp_server = AcronousMcpServer(
            registry=self.tools, entitlements=self.entitlements, config=self.config,
        )
        self.graph = AgenticGraph(config=self.config, handlers=self._graph_handlers())

    # ── capabilities ──────────────────────────────────────────────────
    def capabilities(self) -> Dict[str, Any]:
        cfg = self.config
        return {
            "enabled": bool(getattr(cfg, "AGENTIC_ENABLED", True)),
            "runtime": "vps_local",
            "cloudflare_required": False,
            "graph_nodes": list(NODES),
            "tools": self.tools.list_tools(),
            "mcp_tools": [t["name"] for t in self.tools.mcp_tools()],
            "mcp_url": getattr(cfg, "MCP_URL", "") or "http://brain:8000/v1/mcp",
            "mcp_required": self.mcp_server.required,
            "specialist_roles": sorted(SPECIALIST_ROLES.keys()),
            "memory_backend": self.memory.backend,
            "vector_backend": self.vector.backend,
            "workflows": self.workflows.list_configured(),
            "remote_a2a_agents": len(self.a2a.remote_agents()),
            "exporters": {
                "langfuse": bool(getattr(cfg, "LANGFUSE_HOST", "")),
                "phoenix": bool(getattr(cfg, "PHOENIX_ENDPOINT", "")),
                "logfire": bool(getattr(cfg, "LOGFIRE_URL", "") or getattr(cfg, "LOGFIRE_TOKEN", "")),
                "weave": bool(getattr(cfg, "WEAVE_ENDPOINT", "") or getattr(cfg, "WANDB_BASE_URL", "")),
                "langsmith": bool(getattr(cfg, "LANGSMITH_ENDPOINT", "")),
            },
            "budgets": {
                "max_steps": getattr(cfg, "AGENTIC_MAX_STEPS", 6),
                "deadline_s": getattr(cfg, "AGENTIC_DEADLINE_S", 60),
                "max_delegates": getattr(cfg, "AGENTIC_MAX_DELEGATES", 2),
                "context_tokens": getattr(cfg, "AGENTIC_CONTEXT_TOKEN_BUDGET", 1800),
            },
            "folder_gate": bool(getattr(cfg, "FOLDER_GATE", True)),
            "storage": self.workspace.stats(),
        }

    def list_traces(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.trace_collector.list_traces(limit)

    # ── graph node handlers ───────────────────────────────────────────
    def _graph_handlers(self) -> Dict[str, Any]:
        return {
            "plan": self._node_plan,
            "assemble_context": self._node_assemble_context,
            "delegate": self._node_delegate,
            "tool_loop": self._node_tool_loop,
            "reflect": self._node_reflect,
            "respond": self._node_respond,
        }

    @staticmethod
    def _classify_intent(query: str) -> str:
        q = str(query or "").lower()
        if _GREETING_RE.match(str(query or "")):
            return "greeting"
        if any(w in q for w in ("folder", "scaffold", "file tree", "project structure")):
            return "folder"
        if any(w in q for w in ("summarize", "summary", "tldr")):
            return "summarize"
        if any(w in q for w in ("mcp",)):
            return "mcp"
        if any(w in q for w in ("trigger workflow", "n8n", "dify", "flowise", "langflow")):
            return "workflow"
        if any(w in q for w in ("latest", "search the web", "look up", "news")):
            return "research"
        if any(w in q for w in ("remember", "recall", "what did i")):
            return "memory"
        if any(w in q for w in ("code", "function", "bug", "python", "dart")):
            return "code"
        return "general"

    def _node_plan(self, state: Dict[str, Any]) -> Dict[str, Any]:
        query = safe_text(state.get("query"), 4000)
        intent = self._classify_intent(query)
        plan = []
        if intent == "greeting":
            pass
        elif intent == "folder":
            plan.append(("folder_inspect", {"folder_name": state.get("folder_name", ""),
                                            "files": state.get("files") or []}))
            plan.append(("folder_plan", {"prompt": query}))
        elif intent == "research":
            plan.append(("web_search", {"query": query, "max_results": 3}))
            plan.append(("rag_search", {"query": query, "k": 3}))
        elif intent == "summarize":
            plan.append(("summarize", {"text": state.get("context") or query}))
        elif intent == "memory":
            if "remember" in query.lower():
                plan.append(("memory_save", {"content": query}))
            else:
                plan.append(("memory_recall", {"query": query}))
        elif intent == "mcp":
            plan.append(("mcp_call", {"name": state.get("mcp_tool", "folder_list"),
                                      "arguments": state.get("mcp_arguments", {})}))
        elif intent == "workflow":
            plan.append(("workflow_trigger", {"platform": state.get("platform", "n8n"),
                                             "workflow_id": state.get("workflow_id", ""),
                                             "payload": {"query": query}}))
        else:
            plan.append(("rag_search", {"query": query, "k": 3}))
        return {
            "intent": intent,
            "tool_plan": plan[:2],
            "needs_tools": bool(plan) and intent != "greeting",
            "needs_delegate": intent in ("research", "code", "folder", "general") and len(query) > 60,
            "more_tools": False,
            "tool_loops": 0,
            "reflections": 0,
            "retry": False,
            "plan": {"intent": intent, "tools": [p[0] for p in plan[:2]]},
        }

    def _node_assemble_context(self, state: Dict[str, Any]) -> Dict[str, Any]:
        query = safe_text(state.get("query"), 4000)
        rag = []
        try:
            if self.core is not None and getattr(self.core, "rag", None) is not None:
                res = self.core.rag.search(query, k=3)
                rag = res.get("results") or []
        except Exception:
            pass
        mem = []
        try:
            mem = self.memory.recall(query, session_id=str(state.get("session_id") or "default"), limit=4)
        except Exception:
            pass
        assembled = self.context.assemble(
            query, session_id=str(state.get("session_id") or "default"),
            messages=state.get("messages"),
            rag_snippets=rag, memory_items=mem,
            folder_inventory=state.get("folder_inventory"),
            extra_context=state.get("context"),
        )
        return {"assembled": assembled, "prompt": self.context.to_prompt(assembled),
                "context_tokens": assembled.get("tokens", 0)}

    def _node_delegate(self, state: Dict[str, Any]) -> Dict[str, Any]:
        cap = getattr(self.config, "AGENTIC_MAX_DELEGATES", 2)
        out = self.a2a.run(safe_text(state.get("query"), 1000),
                           context=truncate(state.get("context") or "", 400),
                           max_delegates=cap)
        return {"delegates": out.get("delegates") or [],
                "delegation_summary": out.get("summary", "")}

    def _node_tool_loop(self, state: Dict[str, Any]) -> Dict[str, Any]:
        plan = list(state.get("tool_plan") or [])
        results = list(state.get("tool_results") or [])
        used = list(state.get("tools_used") or [])
        user_key = str(state.get("user_key") or "shared")
        deadline = float(state.get("deadline") or (time.time() + 60))
        collector = current_collector()
        for name, args in plan[:2]:
            if time.time() > deadline:
                break
            with collector.span(f"agentic.dispatch:{name}", kind="tool_dispatch",
                                input_summary=truncate(str(args), 180)) as sp:
                res = self.tools.execute(ToolCall(name=name, arguments=args), user_key=user_key)
            results.append(dump_model(res))
            if name not in used:
                used.append(name)
            sp.output_summary = truncate(str(res.payload()), 200)
            if res.code == FolderStorageFull.code:
                state["storage_error"] = res.error
                break
        state["tool_loops"] = int(state.get("tool_loops", 0)) + 1
        return {"tool_results": results, "tools_used": used, "more_tools": False}

    def _node_reflect(self, state: Dict[str, Any]) -> Dict[str, Any]:
        has_content = bool(state.get("tool_results") or state.get("delegation_summary") or state.get("context"))
        return {"retry": False, "confidence": 0.8 if has_content else 0.3}

    def _llm_answer(self, prompt: str, system_prompt: str, max_tokens: int = 420,
                    task: str = "reasoning") -> tuple:
        collector = current_collector()
        sampling = {}
        with collector.span("llm:agentic", kind="llm",
                            input_summary=truncate(prompt, 220),
                            tokens_in=estimate_tokens(prompt)) as sp:
            text = ""
            try:
                llm = getattr(self.core, "llm", None) if self.core is not None else None
                if llm is not None:
                    sampling = llm.sampling_for_task(task)
                    text = safe_text(llm.generate(
                        prompt, system_prompt=system_prompt, max_tokens=max_tokens,
                        model=llm.model_for_task("fast"), task=task), 6000)
            except Exception as exc:
                logger.debug("agentic LLM answer failed: %s", exc)
            if sampling:
                sp.meta["temperature"] = sampling["temperature"]
                sp.meta["repeat_penalty"] = sampling["repeat_penalty"]
            sp.output_summary = truncate(text, 220)
            sp.tokens_out = estimate_tokens(text)
            sp.status = "ok" if text else "error"
            return text, estimate_tokens(prompt) + estimate_tokens(system_prompt), estimate_tokens(text)

    def _deterministic_response(self, state: Dict[str, Any]) -> str:
        query = safe_text(state.get("query"), 400)
        if state.get("storage_error"):
            return FolderStorageFull().user_message
        results = state.get("tool_results") or []
        bits = []
        for r in results:
            if not isinstance(r, dict) or not r.get("ok"):
                continue
            out = r.get("output") or r.get("data") or {}
            if isinstance(out, dict):
                for key in ("response", "summary", "context", "text"):
                    if out.get(key):
                        bits.append(safe_text(out[key], 500))
                        break
                else:
                    if out.get("results"):
                        bits.append("; ".join(safe_text(x.get("text") or x.get("title"), 160)
                                              for x in out["results"][:3] if isinstance(x, dict)))
                    elif out.get("tree"):
                        bits.append(safe_text(out["tree"], 700))
                    elif out.get("items"):
                        bits.append("; ".join(safe_text(x.get("content"), 160)
                                              for x in out["items"][:3] if isinstance(x, dict)))
            elif out:
                bits.append(safe_text(out, 500))
        if state.get("delegation_summary"):
            bits.append(safe_text(state["delegation_summary"], 500))
        if bits:
            return ("Here's what I found:\n" + "\n".join("- " + b for b in bits[:4]))[:2500]
        return (f"I'm ready to help with '{query[:140]}'. The local model is temporarily "
                "unavailable, so ask me to inspect a VPS folder or try again shortly.")

    def _node_respond(self, state: Dict[str, Any]) -> Dict[str, Any]:
        query = safe_text(state.get("query"), 4000)
        if _GREETING_RE.match(query):
            return {"response": "Hi! I'm Acronous AI — ask me to research, plan, or build a folder on the VPS.",
                    "tokens_in": estimate_tokens(query), "tokens_out": 20}
        if state.get("storage_error"):
            return {"response": FolderStorageFull().user_message, "error": "storage_limit"}
        persona = self.context.static_persona()
        prompt = state.get("prompt") or query
        tool_bits = []
        for r in state.get("tool_results") or []:
            if isinstance(r, dict) and r.get("ok"):
                tool_bits.append(truncate(str(r.get("output") or r.get("data") or ""), 400))
        if tool_bits:
            prompt += "\n\n[Tool results]\n" + "\n".join(tool_bits[:3])
        if state.get("delegation_summary"):
            prompt += "\n\n[Specialist notes]\n" + truncate(state["delegation_summary"], 500)
        prompt += "\n\nAnswer the user's request directly and completely using the context above."
        intent = str(state.get("intent") or "").lower()
        task = "creative" if intent in ("creative", "writing", "brainstorm") else (
            "folder" if intent in ("folder", "plan") else "reasoning")
        text, tin, tout = self._llm_answer(prompt, persona, max_tokens=420, task=task)
        if not text:
            text = self._deterministic_response(state)
            tin += estimate_tokens(prompt)
            tout = estimate_tokens(text)
        return {"response": guard_agentic_output(text, state.get("query", "")),
                "tokens_in": tin, "tokens_out": tout}

    # ── public API ────────────────────────────────────────────────────
    def run_agentic(self, query: str, session_id: str = "default", context: str = "",
                    messages: Any = None, source: str = "unknown", api_key: str = "") -> Dict[str, Any]:
        q = safe_text(query, 4000)
        sid = safe_text(session_id or "default", 120)
        if not bool(getattr(self.config, "AGENTIC_ENABLED", True)):
            # Kill-switch: keep a useful answer without running the graph.
            try:
                llm = getattr(self.core, "llm", None)
                text = llm.generate(q, system_prompt=self.context.static_persona(),
                                    max_tokens=420, model=llm.model_for_task("fast")) if llm else ""
            except Exception:
                text = ""
            return {"ok": True,
                    "response": guard_agentic_output(
                        text or self._deterministic_response({"query": q}), q),
                    "type": "agentic_disabled", "session_id": sid, "tools_used": [], "spans": []}

        with self.trace_collector.start_trace("agentic.run", session_id=sid, query=q,
                                              meta={"source": safe_text(source, 60)}) as trace:
            state = {
                "query": q, "session_id": sid, "context": safe_text(context, 2000),
                "messages": messages or [], "source": safe_text(source, 60),
                "api_key": safe_text(api_key, 200),
            }
            try:
                state = self.graph.run(state)
            except Exception as exc:
                logger.debug("agentic graph run failed: %s", exc)
                state["response"] = self._deterministic_response(state)
                state["errors"] = [f"graph: {str(exc)[:160]}"]
            response = guard_agentic_output(state.get("response"), q)
            # Best-effort local memory + vector capture (never blocks response).
            if q and response:
                try:
                    self.memory.remember(q[:600], session_id=sid, kind="episodic",
                                         metadata={"source": safe_text(source, 40),
                                                   "intent": state.get("intent", "")})
                except Exception:
                    pass
                try:
                    self.vector.upsert([{
                        "id": f"turn-{trace.trace_id}",
                        "text": (q[:600] + "\n" + response[:600])[:1200],
                        "metadata": {"session": sid, "source": safe_text(source, 40)},
                    }])
                except Exception:
                    pass
            tp = _trace_payload(trace)
            return {
                "ok": True, "response": response, "type": "agentic",
                "session_id": sid, "trace_id": trace.trace_id,
                "intent": state.get("intent", "general"),
                "tools_used": state.get("tools_used") or [],
                "steps": state.get("steps") or [],
                "delegates": dump_model(state.get("delegates") or []),
                "trace": tp, "spans": tp["spans"],
                "latency_ms": tp["latency_ms"],
                "tokens_in": tp["tokens_in"], "tokens_out": tp["tokens_out"],
            }

    def analyze_folder(self, folder_name: str = "", files: Any = None, message: str = "",
                       session_id: str = "default", source: str = "unknown",
                       user_key: str = "shared") -> Dict[str, Any]:
        fname = safe_text(folder_name, 120)
        u = safe_text(user_key or "shared", 120)
        with self.trace_collector.start_trace("agentic.folder.analyze", session_id=session_id,
                                              query=message or fname,
                                              meta={"folder": fname, "source": safe_text(source, 60)}) as trace:
            collector = current_collector()
            source_kind = "inline"
            manifest = None
            if not files and fname:
                with collector.span("workspace:manifest", kind="workspace",
                                    input_summary=fname) as sp:
                    manifest = self.workspace.folder_manifest(u, fname)
                    files = manifest.get("files") or []
                    source_kind = "vps_workspace"
                    sp.output_summary = f"{len(files)} files"
            with collector.span("folder:inspect", kind="tool",
                                input_summary=truncate(fname, 160)) as sp:
                analysis = analyze_folder_files(
                    files, folder_name=fname or "inline", user_key=u, source=source_kind,
                    max_files=getattr(self.config, "FOLDER_MAX_FILES_PER_FOLDER", 200),
                    max_file_bytes=getattr(self.config, "FOLDER_MAX_FILE_BYTES", 262144),
                )
                sp.output_summary = truncate(analysis.summary, 240)
            response = analysis.summary
            if message and self.core is not None and getattr(self.core, "llm", None) is not None:
                prompt = ("Folder analysis: " + truncate(analysis.summary, 700)
                          + "\nKey lines: " + truncate(" | ".join(
                              l for f in analysis.files[:5] for l in f.key_lines[:2]), 500)
                          + f"\nUser question: {safe_text(message, 500)}\n"
                          "Answer in 2-4 grounded sentences, no invented facts.")
                text, _tin, _tout = self._llm_answer(
                    prompt, self.context.static_persona(), max_tokens=180, task="folder")
                if text:
                    response = text
            tp = _trace_payload(trace)
            ad = dump_model(analysis)
            return {
                "ok": True, "type": "folder_analysis",
                "response": guard_agentic_output(response, message),
                "analysis": ad, "folder_name": analysis.folder_name,
                "user_key": analysis.user_key, "total_files": analysis.total_files,
                "categories": analysis.categories, "counts": analysis.counts,
                "tree": analysis.tree, "files": ad["files"],
                "key_findings": analysis.key_findings,
                "recommendations": analysis.recommendations,
                "source": source_kind, "session_id": safe_text(session_id, 120),
                "trace_id": trace.trace_id, "trace": tp, "spans": tp["spans"],
                "latency_ms": tp["latency_ms"],
            }

    def plan_folder(self, prompt: str, folder_name: str = "", existing_files: Any = None,
                    session_id: str = "default", source: str = "unknown",
                    user_key: str = "shared", llm_assist: bool = True) -> Dict[str, Any]:
        p = safe_text(prompt, 1200)
        u = safe_text(user_key or "shared", 120)
        with self.trace_collector.start_trace("agentic.folder.plan", session_id=session_id,
                                              query=p, meta={"source": safe_text(source, 60)}) as trace:
            with current_collector().span("folder:plan", kind="tool", input_summary=truncate(p, 200)) as sp:
                plan = generate_folder_plan(
                    p, folder_name=safe_text(folder_name, 120), existing_files=existing_files,
                    core_engine=self.core, llm_assist=llm_assist, user_key=u,
                )
                sp.output_summary = f"{len(plan.files)} files ({plan.generated_by})"
            pd = dump_model(plan)
            response = (f"Proposed folder '{plan.folder_name}' ({len(plan.files)} files, "
                        f"{len(plan.directories)} directories):\n"
                        + "\n".join("- " + f.path + (f" — {f.purpose}" if f.purpose else "")
                                    for f in plan.files))
            tp = _trace_payload(trace)
            return {
                "ok": True, "type": "folder_plan",
                "response": guard_agentic_output(response, p),
                "plan": pd, "folder_name": plan.folder_name, "session_id": safe_text(session_id, 120),
                "trace_id": trace.trace_id, "trace": tp, "spans": tp["spans"],
                "latency_ms": tp["latency_ms"],
            }

    def create_folder(self, prompt: str, folder_name: str = "", user_key: str = "shared",
                      files: Any = None, folders: Any = None, existing_files: Any = None,
                      session_id: str = "default", source: str = "unknown",
                      llm_assist: bool = True) -> Dict[str, Any]:
        """Generate a safe plan AND create real files in the VPS workspace."""
        p = safe_text(prompt, 1200)
        u = safe_text(user_key or "shared", 120)
        with self.trace_collector.start_trace("agentic.folder.create", session_id=session_id,
                                              query=p, meta={"source": safe_text(source, 60)}) as trace:
            collector = current_collector()
            plan = None
            if files:
                write_files = [{"path": f.get("path") or f.get("name"),
                                "content": f.get("content", "")}
                               for f in files if isinstance(f, dict)]
                dirs = [str(d) for d in (folders or [])]
                name = safe_text(folder_name, 120) or "project"
            else:
                with collector.span("folder:plan", kind="tool", input_summary=truncate(p, 200)) as sp:
                    plan = generate_folder_plan(
                        p, folder_name=safe_text(folder_name, 120), existing_files=existing_files,
                        core_engine=self.core, llm_assist=llm_assist, user_key=u,
                    )
                    name = safe_text(folder_name, 120) or plan.folder_name
                    write_files = plan_to_files(plan, name)
                    dirs = list(plan.directories)
                    sp.output_summary = f"{len(plan.files)} files"
            with collector.span("workspace:create", kind="workspace",
                                input_summary=truncate(name, 160)) as sp:
                created = self.workspace.create_folder(u, name, files=write_files, folders=dirs)
                sp.output_summary = f"{created['path']} ({len(created['files'])} files)"
            tp = _trace_payload(trace)
            response = (f"Created VPS folder '{created['path']}' with {len(created['files'])} files."
                        + (f" Tree:\n" + "\n".join("- " + line for line in created["tree"][:25])
                           if created["tree"] else ""))
            return {
                "ok": True, "type": "folder_created",
                "response": guard_agentic_output(response, p),
                "plan": dump_model(plan) if plan else None,
                "folder": created,
                "session_id": safe_text(session_id, 120),
                "trace_id": trace.trace_id, "trace": tp, "spans": tp["spans"],
                "latency_ms": tp["latency_ms"],
            }

    def serve_mcp(self, rpc_body: Any, api_key: str = "") -> Dict[str, Any]:
        return self.mcp_server.handle_jsonrpc(rpc_body, api_key=api_key)

    def trigger_workflow(self, platform: str, workflow_id: str = "",
                         payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.workflows.trigger(platform, workflow_id=workflow_id, payload=payload or {})


__all__ = ["AcronousAgenticEngine"]
