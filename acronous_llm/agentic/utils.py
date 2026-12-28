"""Tiny stdlib helpers shared by the self-hosted agentic stack.

No optional packages, no secrets in logs, CPU-only friendly.
"""
import ipaddress
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urlparse


def now_ms() -> float:
    return time.time() * 1000.0


def data_dir() -> Path:
    """Resolve DATA_DIR the same way as acronous_llm.config without importing it."""
    env = os.getenv("DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "data"


def agentic_dir() -> Path:
    path = data_dir() / "agentic"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return path


def dump_model(obj: Any) -> Any:
    """Serialize a Pydantic v1 or v2 model (or nested containers) to plain data."""
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump()
        except Exception:
            pass
    if hasattr(obj, "dict"):
        try:
            return obj.dict()
        except Exception:
            pass
    if isinstance(obj, dict):
        return {k: dump_model(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [dump_model(v) for v in obj]
    return obj


def safe_text(value: Any, max_chars: int = 1000) -> str:
    """Coerce untrusted JSON values into a bounded string (mirrors worker safeText)."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            text = str(value)
    else:
        text = str(value)
    text = text.replace("\x00", " ").strip()
    return text[:max_chars] if max_chars > 0 else text


# ── Output guardrails (mirror cloudflare-worker.js redaction policy) ─────
_INFRA_REDACT_RE = re.compile(
    r"\b(?:cloudflare|workers\s+ai|ollama|qwen(?:\s?[\d.]+[a-z]*)?|llava|searxng|"
    r"duckduckgo|bing|mojeek|rembg|edge[- ]?tts|stable\s+diffusion|instructpix2pix|"
    r"flux\.?1|real[- ]?esrgan|whisper|moviepy|image[- ]?service|nominatim|sana|"
    r"contabo\s+cloud|wikipedia\s+api|google\s+news\s+rss|hugging\s*face|"
    r"langgraph|crewai|langfuse|phoenix|logfire|weave|qdrant|pgvector|milvus|"
    r"weaviate|chroma|mem0|letta|zep|n8n|dify|flowise|langflow)\b", re.I)
_THIRD_PARTY_REDACT_RE = re.compile(
    r"\b(?:chatgpt|gpt[- ]?[45o]?(?:\s*(?:turbo|mini))?|gpt|claude|anthropic|"
    r"openai|gemini(?:\s+\d)?|mistral|deepseek|llama(?:[- ]?\d(?:\.\d)?)?|"
    r"groq|cohere)\b", re.I)
_THIRD_PARTY_TOPIC_RE = re.compile(
    r"\b(?:chatgpt|gpt|claude|gemini|anthropic|openai|deepseek|mistral|groq|"
    r"cohere|llama|copilot|nvidia|amd|intel)\b", re.I)
_IDENTITY_CLAIM_RE = re.compile(
    r"\b(?:I'm|I am)\s+(?:chatgpt|gpt[- ]?[45o]?(?:\s*(?:turbo|mini))?|gpt|"
    r"claude|gemini(?:\s+\d)?|llama|mistral|deepseek|openai|anthropic|groq|cohere)\b", re.I)


def guard_agentic_output(text: Any, user_message: Any = "") -> str:
    """Word-level redaction + anti-refusal for agentic responses.

    Mirrors `sanitizeForClient` in cloudflare-worker.js: own infra names are
    always redacted, third-party assistant names pass through only when the
    user raised them as the topic, identity claims are rewritten, and stack
    traces / backend detail phrases are stripped. Never trims inside tokens.
    """
    s = safe_text(text, 12000)
    if not s:
        return ""
    topic_ok = bool(_THIRD_PARTY_TOPIC_RE.search(safe_text(user_message, 4000)))

    def _redact(t: str) -> str:
        t = _IDENTITY_CLAIM_RE.sub("I am Acronous AI", t)
        t = _INFRA_REDACT_RE.sub("Acronous", t)
        if not topic_ok:
            t = _THIRD_PARTY_REDACT_RE.sub("Acronous", t)
        return t

    s = _redact(s)
    s = re.sub(
        r"(?:powered\s+by|brought\s+to\s+you\s+by|sponsored\s+by|supported\s+by|"
        r"in\s+partnership\s+with|provided\s+by)\s+[^\n]*", "", s, flags=re.I)
    s = re.sub(
        r"^\s*(?:I'm|I am)\s+(?:a\s+)?(?:large language model|AI|artificial "
        r"intelligence|chatbot|language model|neural network)\b[^.]*\.\s*", "", s, flags=re.I)
    s = re.sub(r"\bAs\s+an?\s+AI(?:\s+\w+)*?,\s*", "", s, flags=re.I)
    s = re.sub(
        r"\b(?:my training data|my knowledge cutoff|my training|training data "
        r"cutoff|knowledge cutoff date|based on my training)\b", "", s, flags=re.I)
    # Never leak Python tracebacks / file paths from the VPS.
    s = re.sub(r"Traceback \(most recent call last\):[\s\S]*", "", s)
    s = re.sub(r"(?:/app/|/data/brain/)[A-Za-z0-9_./-]+", "", s)
    # Final redaction pass + safe constant fallback (never unguarded text).
    s = _redact(s).strip()
    return s or "I'm Acronous AI — how can I help?"


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def env_csv(name: str) -> list:
    raw = os.getenv(name, "")
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def parse_json_object(raw: Any, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Best-effort JSON parse for model output / env vars."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return dict(default or {})
    text = safe_text(raw, 12000)
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return dict(default or {})


# ── Self-hosted URL guard ────────────────────────────────────────────────
# Data fetching from the public internet is allowed by policy, but agentic
# *actions* (http_fetch, remote A2A, workflow webhooks, external adapters)
# default to local/self-hosted endpoints only. Set ACRONOUS_HTTP_ALLOWLIST
# with comma-separated host suffixes or URL prefixes to opt in explicitly.
_LOCAL_HOST_SUFFIXES = (
    ".localhost", ".local", ".internal", ".lan", ".home",
    ".acronous.com", ".acronous.internal",
)
_PRIVATE_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_self_hosted_url(url: str, allowlist: Optional[Iterable[str]] = None) -> bool:
    """True for loopback/private IP or Acronous/local hostnames.

    Explicit allowlist entries match a hostname suffix (e.g. "example.com") or
    a URL prefix (e.g. "https://hooks.example.com/team/"). Never allows
    file://, gopher://, etc.
    """
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().strip(".")
    if not host:
        return False

    extra = list(allowlist or []) + env_csv("ACRONOUS_HTTP_ALLOWLIST")
    for entry in extra:
        e = str(entry).lower().strip()
        if not e:
            continue
        if str(url).lower().startswith(e):
            return True
        if host == e or host.endswith("." + e.lstrip(".")):
            return True

    if host in ("localhost", "localhost.localdomain", "ip6-localhost"):
        return True
    # Unqualified Docker/service hostnames (brain, ollama, n8n, qdrant, ...)
    # resolve only on the VPS-local network — treat as self-hosted.
    if "." not in host:
        return True
    if any(host.endswith(suf) for suf in _LOCAL_HOST_SUFFIXES):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return any(addr in net for net in _PRIVATE_NETWORKS)
    except ValueError:
        return False


def truncate(text: Any, limit: int = 300) -> str:
    s = safe_text(text, max(limit * 2, limit))
    return s if len(s) <= limit else s[:limit] + "…"


def slugify(text: Any, max_len: int = 48) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", safe_text(text, 200)).strip("-").lower()
    return (s or "item")[:max_len]
