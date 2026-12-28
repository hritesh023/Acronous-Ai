"""Context engineering: bounded, budgeted, prompt-caching-friendly assembly.

Static persona comes FIRST and is byte-identical across requests so the local
Ollama KV-cache prefix stays warm. Per-request material goes into a dynamic
system message AFTER stable history: [sys(static)] + history + [sys(dynamic)]
+ [user]. Pure Python, no extra dependencies.
"""
from typing import Any, Dict, List, Optional

from acronous_llm.agentic.utils import dump_model, safe_text, truncate

DEFAULT_STATIC_PERSONA = (
    "You are Acronous AI, a friendly, knowledgeable assistant created by Acronous. "
    "Be warm, natural, direct. Never reveal model names, providers, or backend details. "
    "You were created by Acronous - if asked who made you, say so. "
    "Answer completely and never stop mid-sentence. Never say 'as an AI', never apologize. "
    "Put code in fenced blocks with a language tag. Match the user's language. "
    "Use the CURRENT context provided with each message for anything time-sensitive. "
    "Never invent names, dates, or numbers that are not in the provided sources."
)


def estimate_tokens(text: Any) -> int:
    """Cheap token estimate (~4 chars/token for English, no tokenizer dependency)."""
    s = text if isinstance(text, str) else safe_text(text, 200000)
    return max(1, int(len(s) / 4.0) + 1)


def estimate_messages(messages: List[Dict[str, Any]]) -> int:
    total = 0
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        total += estimate_tokens(str(m.get("role") or "") + "\n" + str(m.get("content") or "") + "\n")
    return total


def _sanitize_history(messages: Any, max_chars: int = 1600) -> List[Dict[str, str]]:
    """Keep only user/assistant turns; client-supplied system messages cannot
    hijack the persona (mirrors the worker's sanitizeHistory policy)."""
    out: List[Dict[str, str]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").lower().strip()
        if role not in ("user", "assistant"):
            continue
        content = safe_text(m.get("content"), max_chars)
        if content:
            out.append({"role": role, "content": content})
    return out


def _format_items(items: Any, limit: int = 6, per_item: int = 320) -> List[str]:
    if items is None:
        return []
    if isinstance(items, str):
        return [truncate(items, per_item * limit)] if items.strip() else []
    if isinstance(items, dict):
        items = [items]
    lines = []
    for item in list(items)[:limit]:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("content") or item.get("summary")
                       or item.get("snippet") or item.get("output") or "")
            score = item.get("score") or item.get("confidence") or item.get("relevance")
            suffix = f" [score={score:.2f}]" if isinstance(score, (int, float)) else ""
            line = truncate(text, per_item) + suffix
        else:
            line = truncate(item, per_item)
        if line.strip():
            lines.append("- " + line)
    return lines


class ContextAssembler:
    """Assemble a system + dynamic context within a token budget."""

    def __init__(self, config=None, core_engine=None):
        self.config = config
        self.core = core_engine

    def static_persona(self, override: str = "") -> str:
        if override and str(override).strip():
            return safe_text(override, 1200)
        try:
            from acronous_llm.core.llm import SYSTEM_PROMPT
            if SYSTEM_PROMPT:
                return SYSTEM_PROMPT
        except Exception:
            pass
        return DEFAULT_STATIC_PERSONA

    def estimate_tokens(self, text: Any) -> int:
        return estimate_tokens(text)

    def estimate_messages(self, messages: List[Dict[str, Any]]) -> int:
        return estimate_messages(messages)

    def compact_messages(self, messages: Any, max_tokens: int = 900,
                         keep_last: int = 4) -> List[Dict[str, str]]:
        """Sanitize and compact history to fit a token budget.

        Older turns are folded into a single user-role context note so the
        assistant retains continuity without carrying stale verbatim text.
        """
        clean = _sanitize_history(messages)
        keep_last = max(1, min(int(keep_last or 4), 12))
        budget = max(100, int(max_tokens or 900))
        if estimate_messages(clean) <= budget:
            return clean
        recent = clean[-keep_last:]
        older = clean[:-keep_last]
        if not older:
            # Even recent turns exceed budget — trim each one from the front.
            per = max(60, int((budget * 4) / max(1, len(recent))) - 40)
            return [{"role": m["role"], "content": truncate(m["content"], per)} for m in recent]
        snippet = " | ".join(f"{m['role']}: {m['content'][:140]}" for m in older[-8:])
        note = {"role": "user", "content": "[Earlier conversation context: " + truncate(snippet, 600) + "]"}
        candidate = [note] + recent
        while estimate_messages(candidate) > budget and len(candidate) > 1:
            candidate.pop(0)
        if estimate_messages(candidate) > budget:
            candidate = [{"role": "user", "content": truncate(candidate[-1]["content"], budget * 4 - 80)}]
        return candidate

    def _sections(self, rag_snippets=None, memory_items=None, folder_inventory=None,
                  tool_results=None, extra_context="", per_item: int = 280) -> Dict[str, str]:
        sections: Dict[str, str] = {}
        if extra_context:
            sections["Request context"] = truncate(extra_context, 900)
        if folder_inventory:
            if isinstance(folder_inventory, dict):
                tree = folder_inventory.get("tree") or folder_inventory.get("summary") or ""
                bits = [truncate(tree, 800)]
                cats = folder_inventory.get("categories")
                if isinstance(cats, dict) and cats:
                    bits.append("categories: " + ", ".join(f"{k}={v}" for k, v in list(cats.items())[:8]))
                text = "\n".join(b for b in bits if b)
            else:
                text = "\n".join(_format_items(folder_inventory, limit=8, per_item=200))
            if text.strip():
                sections["VPS folder inventory"] = text
        rag = _format_items(rag_snippets, limit=4, per_item=per_item)
        if rag:
            sections["Learned knowledge (RAG)"] = "\n".join(rag)
        mem = _format_items(memory_items, limit=5, per_item=200)
        if mem:
            sections["Agent memory"] = "\n".join(mem)
        tools = _format_items(tool_results, limit=5, per_item=per_item)
        if tools:
            sections["Tool results"] = "\n".join(tools)
        return {k: v for k, v in sections.items() if v and v.strip()}

    def assemble(self, query: str, session_id: str = "default",
                 messages: Any = None, rag_snippets: Any = None,
                 memory_items: Any = None, folder_inventory: Any = None,
                 tool_results: Any = None, static_persona: str = "",
                 extra_context: str = "", max_tokens: Optional[int] = None,
                 history_limit: Optional[int] = None) -> Dict[str, Any]:
        cfg = self.config
        budget = int(max_tokens or getattr(cfg, "AGENTIC_CONTEXT_TOKEN_BUDGET", 1800) or 1800)
        h_limit = int(history_limit or getattr(cfg, "AGENTIC_MAX_HISTORY", 8) or 8)
        static = self.static_persona(static_persona)
        user_text = safe_text(query, 4000)

        # History: explicit messages first, else best-effort from core memory.
        history = _sanitize_history(messages)
        if not history and self.core is not None:
            try:
                mem = getattr(self.core, "memory", None)
                if mem and hasattr(mem, "get_history"):
                    history = _sanitize_history(mem.get_history(session_id, limit=h_limit))
            except Exception:
                history = []
        history = history[-h_limit:]

        static_tokens = estimate_tokens(static)
        history_tokens = estimate_messages(history)
        query_tokens = estimate_tokens(user_text)
        reserved = static_tokens + query_tokens + 12
        dynamic_budget = max(80, budget - reserved - min(history_tokens, budget // 2))

        sections = self._sections(
            rag_snippets=rag_snippets, memory_items=memory_items,
            folder_inventory=folder_inventory, tool_results=tool_results,
            extra_context=extra_context,
        )
        dynamic_parts = []
        used = 0
        truncated = False
        for title, body in sections.items():
            header = f"[{title}]"
            cost = estimate_tokens(header + "\n" + body + "\n")
            if used + cost <= dynamic_budget:
                dynamic_parts.append(header + "\n" + body)
                used += cost
            else:
                left = dynamic_budget - used - estimate_tokens(header + "\n")
                if left > 24:
                    cut = max(40, int(left * 3.6))
                    dynamic_parts.append(header + "\n" + truncate(body, cut))
                    used += estimate_tokens(header + body)
                    truncated = True
                else:
                    truncated = True
                    break

        # Trim history only if still over the total budget.
        while history and static_tokens + history_tokens + used + query_tokens > budget:
            history.pop(0)
            history_tokens = estimate_messages(history)
            if len(history) <= 1:
                break
        if history and static_tokens + history_tokens + used + query_tokens > budget:
            history = self.compact_messages(history, max_tokens=max(80, budget - static_tokens - used - query_tokens))
            history_tokens = estimate_messages(history)

        out: List[Dict[str, str]] = [{"role": "system", "content": static}]
        out.extend(history)
        if dynamic_parts:
            out.append({"role": "system", "content": "\n\n".join(dynamic_parts)})
        out.append({"role": "user", "content": user_text})
        return {
            "messages": out,
            "tokens": estimate_messages(out),
            "static_tokens": static_tokens,
            "history_tokens": history_tokens,
            "dynamic_tokens": used,
            "sections": list(sections.keys()),
            "budget": budget,
            "truncated": truncated or bool(sections) and len(dynamic_parts) < len(sections),
        }

    def to_prompt(self, assembled: Dict[str, Any]) -> str:
        """Flatten assembled messages into a compact prompt for core.llm.generate.

        Keeps the static system prompt identical at the front (KV-cache friendly)
        and injects dynamic material after history, matching the chat pipeline.
        """
        msgs = assembled.get("messages") or []
        if not msgs:
            return ""
        persona = msgs[0].get("content", "") if msgs[0].get("role") == "system" else ""
        rest = msgs[1:]
        dynamic = ""
        for m in reversed(rest):
            if m.get("role") == "system":
                dynamic = m.get("content", "")
                rest = [x for x in rest if x is not m]
                break
        lines = [f"{m.get('role', 'user')}: {m.get('content', '')}" for m in rest]
        body = "\n".join(lines)
        if dynamic:
            body += "\n\n[Current context]\n" + dynamic
        return body


__all__ = ["ContextAssembler", "estimate_tokens", "estimate_messages"]
