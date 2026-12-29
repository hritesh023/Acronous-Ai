"""Acronous self-hosted agentic stack.

All runtime state stays on the Contabo VPS under DATA_DIR. No GPU, no
Cloudflare Workers/KV dependency, and zero external model services — all LLM
inference goes through core.llm (Ollama on the VPS).
"""
from acronous_llm.agentic.engine import AcronousAgenticEngine

CAPABILITY_SUMMARY = {
    "runtime": "vps_local",
    "graph": ["plan", "assemble_context", "delegate", "tool_loop", "reflect", "respond"],
    "tools": [
        "rag_search", "memory_recall", "memory_save", "web_search",
        "folder_inspect", "acronous.folder.analyze",
        "http_fetch", "mcp_call", "workflow_trigger", "summarize",
    ],
    "storage": "No public folder storage; runtime state only in DATA_DIR/agentic",
    "traces": "DATA_DIR/agentic/traces.jsonl + optional self-hosted exporters",
    "memory": "DATA_DIR/agentic/memory.db + optional Mem0/Letta/Zep",
    "vector": "DATA_DIR/agentic/vectors.db + optional Qdrant/pgvector/Milvus/Weaviate/Chroma",
    "mcp": "JSON-RPC 2.0 at /v1/mcp (VPS-local API keys)",
    "workflows": ["n8n", "dify", "flowise", "langflow"],
    "max_delegates_per_turn": 2,
}


def get_capability_summary() -> dict:
    return dict(CAPABILITY_SUMMARY)


__all__ = ["AcronousAgenticEngine", "CAPABILITY_SUMMARY", "get_capability_summary"]
