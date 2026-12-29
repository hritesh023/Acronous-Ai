"""Tool registry + CPU-friendly built-in tools for the self-hosted agentic stack.

Every execution is Pydantic-validated, emits a nested span, and returns a
structured ToolResult — no exception ever escapes into the chat path.
"""
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from acronous_llm.agentic.context import estimate_tokens
from acronous_llm.agentic.observability import current_collector
from acronous_llm.agentic.schemas import FolderAnalysis, FolderFile, ToolCall, ToolResult, ToolSpec
from acronous_llm.agentic.utils import (dump_model, guard_agentic_output, is_self_hosted_url,
                                        parse_json_object, safe_text, truncate)

logger = logging.getLogger(__name__)

CODE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".dart", ".java", ".go", ".rs",
             ".c", ".cpp", ".h", ".hpp", ".sh", ".sql", ".rb", ".php", ".swift",
             ".kt", ".vue", ".svelte", ".html", ".css", ".scss", ".mjs", ".cjs"}
DOC_EXTS = {".md", ".txt", ".rst", ".adoc", ".pdf", ".doc", ".docx"}
DATA_EXTS = {".json", ".yaml", ".yml", ".toml", ".csv", ".xml", ".ini", ".tsv", ".parquet"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".heic"}
CONFIG_EXTS = {".conf", ".cfg", ".env", ".properties", ".editorconfig", ".gitignore"}
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".pdf",
               ".doc", ".docx", ".zip", ".tar", ".gz", ".bin", ".exe", ".so", ".pyc", ".heic"}
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_NAMES = frozenset(
    [*(f"con{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))]
)


def safe_rel_path(path: Any, max_depth: int = 8) -> str:
    """Normalize and validate a relative path; reject traversal and absolute paths."""
    raw = safe_text(path, 400).replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        raise ValueError("invalid file path")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("absolute paths are not allowed")
    segments = []
    for seg in raw.split("/"):
        if seg == "..":
            raise ValueError("path traversal is not allowed")
        if seg in ("", "."):
            continue
        if not _SEGMENT_RE.match(seg):
            seg = re.sub(r"[^A-Za-z0-9._-]+", "-", seg).strip(".-")
        if not seg or seg in (".", "..") or seg.lower() in _RESERVED_NAMES:
            raise ValueError("invalid path segment")
        segments.append(seg[:100])
    if not segments or len(segments) > max_depth:
        raise ValueError("path too deep")
    rel = "/".join(segments)
    if len(rel) > 240:
        raise ValueError("path too long")
    return rel


# ── inline folder analysis ───────
def _normalize_files(files: Any, max_files: int = 200, max_file_bytes: int = 262144) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in files or []:
        if isinstance(item, FolderFile):
            d = dump_model(item)
        elif isinstance(item, dict):
            d = dict(item)
        elif isinstance(item, str):
            d = {"path": item, "name": item.split("/")[-1]}
        else:
            continue
        raw_path = str(d.get("path") or d.get("name") or "file")
        try:
            rel = safe_rel_path(raw_path)
        except ValueError:
            rel = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_path.replace("\\", "/").split("/")[-1]).strip(".-") or "file"
        content = d.get("content", "")
        if isinstance(content, bytes):
            content = content.decode("utf-8", "replace")
        content = safe_text(content, max_file_bytes) if content is not None else ""
        size = int(d.get("size") or len(content.encode("utf-8", "replace")) or 0)
        out.append({"path": rel, "name": rel.split("/")[-1], "content": content, "size": size})
        if len(out) >= max_files:
            break
    return out


def _categorize(path: str) -> Tuple[str, str]:
    ext = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path.rsplit("/", 1)[-1] else ""
    base = path.rsplit("/", 1)[-1].lower()
    if base in ("dockerfile", "makefile", "cmakelists.txt") or ext in CONFIG_EXTS:
        group = "config"
    elif ext in CODE_EXTS:
        group = "code"
    elif ext in DOC_EXTS or base.startswith("readme"):
        group = "doc"
    elif ext in DATA_EXTS:
        group = "data"
    elif ext in IMAGE_EXTS:
        group = "image"
    else:
        group = "other"
    return group, ext


_KEY_LINE_RE = re.compile(
    r"^\s*(?:import |from .+ import |def |class |async def |export |function |const |"
    r"interface |struct |package |#include|func |pub fn|CREATE TABLE|SELECT |"
    r"#+\s|title:|name:|version:|\{|\"name\"|\"version\")",
    re.IGNORECASE,
)


def _extract_key_lines(content: str, group: str, limit: int = 5) -> List[str]:
    if not content:
        return []
    out = []
    for line in content.splitlines()[:200]:
        s = line.strip()
        if s and len(s) <= 160 and _KEY_LINE_RE.match(s):
            out.append(s[:140])
            if len(out) >= limit:
                break
    if not out and group in ("doc", "data"):
        out = [l.strip()[:140] for l in content.splitlines()[:3] if l.strip()]
    return out


def analyze_folder_files(files: Any, folder_name: str = "", user_key: str = "shared",
                         source: str = "inline", max_files: int = 200,
                         max_file_bytes: int = 262144) -> FolderAnalysis:
    """Deterministic folder categorization + key-line extraction + tree."""
    items = _normalize_files(files, max_files=max_files, max_file_bytes=max_file_bytes)
    counts = {"code": 0, "doc": 0, "data": 0, "image": 0, "config": 0, "other": 0}
    kinds: Dict[str, int] = {}
    entries: List[FolderFile] = []
    dirs = set()
    for item in items:
        rel = item["path"]
        group, ext = _categorize(rel)
        counts[group] = counts.get(group, 0) + 1
        ek = ext or group
        kinds[ek] = kinds.get(ek, 0) + 1
        parts = rel.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
        is_binary = ext in BINARY_EXTS or "\x00" in item["content"]
        content = "" if is_binary else item["content"]
        key_lines = [] if is_binary else _extract_key_lines(content, group)
        lines = 0 if is_binary else len(content.splitlines())
        entries.append(FolderFile(
            name=item["name"], path=rel, size=item["size"],
            kind=group, category=group, extension=ext, lines=lines,
            key_lines=key_lines, is_binary=is_binary, content=content[:2000],
        ))
    tree_lines = []
    for d in sorted(dirs):
        tree_lines.append(d + "/")
    for e in sorted(entries, key=lambda x: x.path):
        tree_lines.append(e.path)
    findings = []
    total = len(entries)
    active = [f"{k}={v}" for k, v in counts.items() if v]
    findings.append(f"{total} file{'s' if total != 1 else ''} analyzed" +
                    (f" ({', '.join(active)})" if active else "") + ".")
    entry_points = [e.path for e in entries
                    if e.path.rsplit("/", 1)[-1].lower() in
                    ("main.py", "app.py", "index.ts", "index.js", "main.dart", "cli.py", "main.go")]
    if entry_points:
        findings.append("Entry points: " + ", ".join(entry_points[:4]) + ".")
    cfg = [e.path for e in entries if e.category == "config"]
    if cfg:
        findings.append("Configuration: " + ", ".join(cfg[:4]) + ".")
    docs = [e.path for e in entries if e.category == "doc"]
    findings.append("Documentation present: " + (", ".join(docs[:3]) if docs else "none detected") + ".")
    total_bytes = sum(int(e.size or 0) for e in entries)
    recommendations = []
    if counts["code"] and not docs:
        recommendations.append("Add a README.md describing setup and usage.")
    if counts["code"] and not any("test" in e.path.lower() for e in entries):
        recommendations.append("Add a tests/ directory with at least one smoke test.")
    if counts["data"] and not any(e.extension in (".md", ".yaml", ".json") for e in entries):
        recommendations.append("Document the data schema and field meanings.")
    if counts["code"] and not counts["config"] and not any("requirements" in e.path.lower() or "package.json" in e.path for e in entries):
        recommendations.append("Add a dependency manifest (requirements.txt or package.json).")
    if not recommendations:
        recommendations.append("Keep the folder tree small and document any new entry points.")
    summary = (f"Folder '{folder_name or 'inline'}': {total} files, {total_bytes} bytes. "
               + " ".join(findings[:2]))
    return FolderAnalysis(
        folder_name=folder_name or "inline", user_key=safe_text(user_key or "shared", 48),
        total_files=total, total_bytes=total_bytes,
        categories=dict(counts), counts=dict(counts), kinds=kinds,
        files=entries, tree="\n".join(tree_lines), tree_lines=tree_lines,
        key_findings=findings, recommendations=recommendations,
        summary=summary, generated_by="deterministic", source=source,
    )


# ── ToolRegistry ───────────────────────────────────────────────────────
class ToolRegistry:
    def __init__(self, core_engine=None, config=None,
                 memory_adapter=None, vector_backend=None):
        self.core = core_engine
        self.config = config
        self.memory = memory_adapter
        self.vector = vector_backend
        self.tools: Dict[str, ToolSpec] = {}
        self.handlers: Dict[str, Callable[..., Any]] = {}
        self._register_builtins()

    def register(self, spec: ToolSpec, handler: Callable[..., Any]):
        name = (spec.name or "").strip()
        if not name:
            return
        if not spec.input_schema and spec.parameters:
            spec.input_schema = spec.parameters
        self.tools[name] = spec
        self.handlers[name] = handler

    def list_tools(self) -> List[Dict[str, Any]]:
        return [dump_model(s) for s in self.tools.values() if s.enabled]

    def mcp_tools(self) -> List[Dict[str, Any]]:
        return [{
            "name": s.name,
            "description": s.description,
            "inputSchema": s.input_schema or {
                "type": "object", "properties": {}, "additionalProperties": True,
            },
        } for s in self.tools.values() if s.enabled]

    def execute(self, call: Any = None, arguments: Optional[Dict[str, Any]] = None,
                user_key: str = "shared", **ctx) -> ToolResult:
        """Validate a tool call, emit a span, and return a structured result."""
        if isinstance(call, ToolCall):
            parsed = call
        else:
            name = call if isinstance(call, str) else ""
            args = arguments or (call.get("arguments") if isinstance(call, dict) else None) or {}
            parsed = ToolCall(name=name, arguments=args)
        name = (parsed.name or parsed.tool or "").strip()
        args = dict(parsed.arguments or parsed.args or {})
        if not args and isinstance(call, dict):
            args = dict(call.get("arguments") or call.get("params") or {})
        call_id = parsed.call_id or parsed.id or ""
        started = current_collector()
        input_brief = truncate(json.dumps(args, ensure_ascii=False, default=str), 240)
        with started.span(f"tool:{name or 'unknown'}", kind="tool",
                          input_summary=input_brief,
                          tokens_in=estimate_tokens(input_brief)) as sp:
            result = None
            try:
                handler = self.handlers.get(name)
                if handler is None:
                    result = ToolResult(ok=False, tool=name, call_id=call_id,
                                        error=f"unknown tool: {name}", code="unknown_tool")
                else:
                    run_ctx = {"user_key": safe_text(user_key or "shared", 48),
                               "core": self.core, "config": self.config,
                               "memory": self.memory,
                               "vector": self.vector}
                    run_ctx.update(ctx)
                    out = handler(args, **run_ctx)
                    if isinstance(out, ToolResult):
                        result = out
                    else:
                        result = ToolResult(ok=True, tool=name, call_id=call_id,
                                            output=dump_model(out))
                result.tool = result.tool or name
                result.call_id = result.call_id or call_id
            except Exception as exc:
                logger.debug("tool %s failed: %s", name, exc)
                result = ToolResult(ok=False, tool=name, call_id=call_id,
                                    error=f"{type(exc).__name__}: {str(exc)[:200]}",
                                    code="tool_error")
            out_brief = truncate(json.dumps(result.payload(), ensure_ascii=False, default=str), 240)
            sp.output_summary = out_brief
            sp.tokens_out = estimate_tokens(out_brief)
            sp.status = "ok" if result.ok else "error"
            if not result.ok:
                sp.error = result.error
            return result

    # ── CPU-safe data + code handlers ─────────────────────────────────
    def _tool_data_profile(self, args, **ctx):
        from acronous_llm.core.data_analyzer import analyze_file, analyze_text
        if args.get("file"):
            return analyze_file(str(args["file"]), args.get("name"))
        return analyze_text(str(args.get("text") or ""),
                            str(args.get("format") or "csv"),
                            str(args.get("name") or "dataset"))

    def _tool_code_verify(self, args, **ctx):
        from acronous_llm.core.code_runner import verify_solution
        return verify_solution(str(args.get("code") or ""),
                               str(args.get("test_code") or ""),
                               args.get("cases"))

    # ── built-in handlers ─────────────────────────────────────────────
    def _register_builtins(self):
        def _schema(**props):
            return {"type": "object", "properties": props, "additionalProperties": True}

        self.register(ToolSpec(
            name="data_profile", description="Profile CSV/TSV/JSON tabular data with deterministic CPU statistics",
            input_schema=_schema(text={"type": "string"}, format={"type": "string"},
                                 file={"type": "string"}, name={"type": "string"}),
            category="data"), self._tool_data_profile)
        self.register(ToolSpec(
            name="code_verify", description="Run Python code in a restricted sandbox against test cases",
            input_schema=_schema(code={"type": "string"}, test_code={"type": "string"},
                                 cases={"type": "array"}), category="code"), self._tool_code_verify)
        self.register(ToolSpec(
            name="rag_search", description="Search learned RAG knowledge on the VPS",
            input_schema=_schema(query={"type": "string"}, k={"type": "integer"}),
            category="knowledge"), self._tool_rag_search)
        self.register(ToolSpec(
            name="memory_recall", description="Recall episodic/semantic/procedural memory",
            input_schema=_schema(query={"type": "string"}, kind={"type": "string"}, limit={"type": "integer"}),
            category="memory"), self._tool_memory_recall)
        self.register(ToolSpec(
            name="memory_save", description="Save a memory on the VPS",
            input_schema=_schema(content={"type": "string"}, kind={"type": "string"}),
            category="memory"), self._tool_memory_save)
        self.register(ToolSpec(
            name="web_search", description="Search the internet (data fetching only)",
            input_schema=_schema(query={"type": "string"}, max_results={"type": "integer"}),
            category="research"), self._tool_web_search)
        self.register(ToolSpec(
            name="folder_inspect", description="Inspect an inline file manifest",
            input_schema=_schema(folder_name={"type": "string"}, user_key={"type": "string"},
                                 files={"type": "array"}), category="folder"),
            self._tool_folder_inspect)
        # Documented `acronous.*` MCP aliases (match api.html / docs.html)
        self.register(ToolSpec(
            name="acronous.folder.analyze", description="Analyze inline text/code files in-memory",
            input_schema=_schema(folder_name={"type": "string"}, user_key={"type": "string"},
                                 files={"type": "array"}, message={"type": "string"}),
            category="folder"), self._tool_folder_inspect)
        self.register(ToolSpec(
            name="acronous.rag.search", description="Search learned RAG knowledge on the VPS",
            input_schema=_schema(query={"type": "string"}, k={"type": "integer"}),
            category="knowledge"), self._tool_rag_search)
        self.register(ToolSpec(
            name="acronous.memory.recall", description="Recall VPS episodic/semantic/procedural memory",
            input_schema=_schema(query={"type": "string"}, kind={"type": "string"}, limit={"type": "integer"}),
            category="memory"), self._tool_memory_recall)
        self.register(ToolSpec(
            name="acronous.workflow.trigger", description="Trigger a self-hosted n8n/Dify/Flowise/Langflow workflow",
            input_schema=_schema(platform={"type": "string"}, workflow_id={"type": "string"},
                                 payload={"type": "object"}),
            category="integration"), self._tool_workflow_trigger)
        self.register(ToolSpec(
            name="acronous.chat", description="Chat with the VPS-hosted Acronous LLM brain",
            input_schema=_schema(message={"type": "string"}, session_id={"type": "string"}),
            category="reasoning"), self._tool_acronous_chat)
        self.register(ToolSpec(
            name="acronous.agentic.run", description="Run the bounded VPS agentic workflow",
            input_schema=_schema(query={"type": "string"}, session_id={"type": "string"}),
            category="reasoning"), self._tool_acronous_chat)
        self.register(ToolSpec(
            name="acronous.brain.info", description="VPS brain identity and capabilities",
            input_schema=_schema(), category="knowledge"), self._tool_brain_info)
        self.register(ToolSpec(
            name="http_fetch", description="Fetch a self-hosted URL only (allowlist configurable)",
            input_schema=_schema(url={"type": "string"}, allowlist={"type": "array"}),
            category="network"), self._tool_http_fetch)
        self.register(ToolSpec(
            name="mcp_call", description="Call a self-hosted MCP tool via JSON-RPC 2.0",
            input_schema=_schema(name={"type": "string"}, arguments={"type": "object"},
                                 url={"type": "string"}, api_key={"type": "string"}),
            category="integration"), self._tool_mcp_call)
        self.register(ToolSpec(
            name="workflow_trigger", description="Trigger a self-hosted n8n/Dify/Flowise/Langflow workflow",
            input_schema=_schema(platform={"type": "string"}, workflow_id={"type": "string"},
                                 payload={"type": "object"}),
            category="integration"), self._tool_workflow_trigger)
        self.register(ToolSpec(
            name="summarize", description="Summarize text deterministically or via local Ollama",
            input_schema=_schema(text={"type": "string"}, max_sentences={"type": "integer"},
                                 use_llm={"type": "boolean"}),
            category="reasoning"), self._tool_summarize)

    def _tool_rag_search(self, args, core=None, **_):
        q = safe_text(args.get("query"), 1000)
        k = max(1, min(int(args.get("k") or 4), 8))
        if core is None or getattr(core, "rag", None) is None:
            return {"query": q, "results": [], "context": "", "confidence": 0.0}
        res = core.rag.search(q, k=k)
        results = res.get("results") or []
        return {
            "query": q,
            "results": [{"text": safe_text(r.get("text"), 600), "score": float(r.get("score") or 0)}
                        for r in results[:k]],
            "context": core.rag._format_context(results)[:2000] if results else "",
            "confidence": float(res.get("confidence") or 0.0),
            "answerable": bool(res.get("answerable")),
        }

    def _tool_memory_recall(self, args, memory=None, user_key="shared", core=None, **_):
        q = safe_text(args.get("query"), 500)
        limit = max(1, min(int(args.get("limit") or 6), 20))
        kind = safe_text(args.get("kind"), 30) or None
        if memory is not None:
            items = memory.recall(q, session_id=user_key, kind=kind, limit=limit)
            return {"query": q, "items": items, "count": len(items)}
        if core is not None and getattr(core, "memory", None) is not None:
            rows = core.memory.search_knowledge(q, limit=limit) or []
            return {"query": q, "items": rows, "count": len(rows)}
        return {"query": q, "items": [], "count": 0}

    def _tool_memory_save(self, args, memory=None, user_key="shared", core=None, vector=None, **_):
        content = safe_text(args.get("content") or args.get("text"), 2000)
        kind = safe_text(args.get("kind"), 30) or "episodic"
        if not content:
            return {"ok": False, "error": "empty content"}
        out = None
        if memory is not None:
            out = memory.remember(content, session_id=user_key, kind=kind)
        elif core is not None and getattr(core, "memory", None) is not None:
            core.memory.store_knowledge(f"agentic:{content[:80]}", content[:400])
            out = {"ok": True, "content": content[:400]}
        else:
            out = {"ok": False, "error": "no memory backend"}
        if out and out.get("ok") and vector is not None:
            try:
                vector.upsert([{"id": f"mem-{user_key}-{len(content)}-{hash(content) & 0xffff}",
                                "text": content[:1000], "metadata": {"kind": kind}}])
            except Exception:
                pass
        return out

    def _tool_web_search(self, args, core=None, **_):
        q = safe_text(args.get("query"), 600)
        n = max(1, min(int(args.get("max_results") or 3), 5))
        if not q or core is None or getattr(core, "search", None) is None:
            return {"query": q, "results": []}
        try:
            res = core.search.search(q, max_results=n) or []
        except Exception as exc:
            return {"query": q, "results": [], "error": str(exc)[:160]}
        clean = []
        for r in res[:n]:
            if isinstance(r, dict):
                clean.append({"title": safe_text(r.get("title"), 180),
                              "url": safe_text(r.get("url"), 400),
                              "snippet": safe_text(r.get("snippet") or r.get("content"), 400)})
        return {"query": q, "results": clean}

    def _tool_folder_inspect(self, args, user_key="shared", config=None, **_):
        folder_name = safe_text(args.get("folder_name"), 120)
        files = args.get("files") or []
        source = "inline"
        analysis = analyze_folder_files(
            files, folder_name=folder_name, user_key=user_key, source=source,
            max_files=getattr(config, "FOLDER_MAX_FILES_PER_FOLDER", 200) if config else 200,
            max_file_bytes=getattr(config, "FOLDER_MAX_FILE_BYTES", 262144) if config else 262144,
        )
        return dump_model(analysis)

    def _tool_http_fetch(self, args, **_):
        url = safe_text(args.get("url"), 600)
        allowlist = args.get("allowlist") if isinstance(args.get("allowlist"), list) else None
        if not is_self_hosted_url(url, allowlist):
            return {"ok": False, "url": url, "error": "only self-hosted URLs are allowed by default"}
        try:
            import httpx
            with httpx.Client(timeout=3.0, follow_redirects=False) as client:
                resp = client.get(url)
            if resp.status_code >= 400:
                return {"ok": False, "url": url, "status": resp.status_code, "error": "fetch failed"}
            raw = resp.text[:4000]
            title = ""
            m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
            if m:
                title = safe_text(m.group(1), 180)
            try:
                from bs4 import BeautifulSoup
                text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)[:3000]
            except Exception:
                text = re.sub(r"<[^>]+>", " ", raw)
                text = re.sub(r"\s+", " ", text).strip()[:3000]
            return {"ok": True, "url": url, "status": resp.status_code,
                    "title": title, "text": text, "length": len(text), "truncated": len(resp.text) > 4000}
        except Exception as exc:
            return {"ok": False, "url": url, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    def _tool_mcp_call(self, args, config=None, **_):
        from acronous_llm.agentic.mcp import AcronousMcpClient
        name = safe_text(args.get("name") or args.get("tool"), 120)
        url = safe_text(args.get("url"), 400) or None
        key = safe_text(args.get("api_key"), 300) or None
        client = AcronousMcpClient(url=url, api_key=key, config=config)
        try:
            client.initialize()
            return client.call_tool(name, args.get("arguments") or args.get("params") or {})
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    def _tool_workflow_trigger(self, args, **_):
        from acronous_llm.agentic.workflows import WorkflowConnector
        connector = WorkflowConnector()
        return connector.trigger(
            safe_text(args.get("platform"), 40),
            workflow_id=safe_text(args.get("workflow_id"), 120),
            payload=args.get("payload") if isinstance(args.get("payload"), dict) else {},
        )

    def _tool_summarize(self, args, core=None, **_):
        text = safe_text(args.get("text") or args.get("content"), 6000)
        n = max(1, min(int(args.get("max_sentences") or 4), 8))
        if not text:
            return {"summary": "", "sentences": 0}
        if args.get("use_llm") and core is not None and getattr(core, "llm", None) is not None:
            try:
                out = core.llm.generate(
                    "Summarize concisely in " + str(n) + " sentences:\n" + text,
                    system_prompt="Summarize accurately using only the given text. No preamble.",
                    max_tokens=180, model=core.llm.model_for_task("fast"),
                    task="deterministic")
                if out:
                    return {"summary": safe_text(out, 1200), "sentences": n,
                            "generated_by": "local_llm", "source_chars": len(text)}
            except Exception:
                pass
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]
        words = re.findall(r"[a-z0-9]{3,}", text.lower())
        freq: Dict[str, int] = {}
        for w in words:
            freq[w] = freq.get(w, 0) + 1
        scored = []
        for i, s in enumerate(sentences[:120]):
            score = sum(freq.get(w, 0) for w in re.findall(r"[a-z0-9]{3,}", s.lower()))
            score += max(0, 4 - i) * 0.5
            scored.append((score, i, s))
        scored.sort(key=lambda t: (-t[0], t[1]))
        chosen = [s for _, _, s in sorted(scored[:n], key=lambda t: t[1])]
        return {"summary": " ".join(chosen)[:1200], "sentences": len(chosen),
                "generated_by": "deterministic", "source_chars": len(text)}

    def _tool_acronous_chat(self, args, core=None, **_):
        msg = safe_text(args.get("message") or args.get("query"), 4000)
        if not msg:
            return {"response": "", "error": "empty_message"}
        llm = getattr(core, "llm", None) if core is not None else None
        if llm is None:
            return {"response": "The local brain is warming up. Try again shortly.",
                    "error": "llm_unavailable"}
        try:
            out = llm.generate(msg, max_tokens=512, task="reasoning")
            return {"response": guard_agentic_output(out, msg), "generated_by": "vps_ollama"}
        except Exception:
            return {"response": "The local brain is briefly unavailable.",
                    "error": "generation_failed"}

    def _tool_brain_info(self, args, core=None, **_):
        cfg = self.config or (getattr(core, "config", None) if core is not None else None)
        return {
            "brain": "Acronous LLM",
            "host": getattr(cfg, "BRAIN_HOST", "brain.acronous.com") if cfg else "brain.acronous.com",
            "runtime": "contabo_vps_cpu_only",
            "storage": "vps_local",
            "tools": sorted(self.tools.keys()),
        }


__all__ = ["ToolRegistry", "analyze_folder_files", "safe_rel_path"]
