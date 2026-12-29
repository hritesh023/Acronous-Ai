"""CPU-only code execution feedback + verify-and-repair loop.

External execution feedback is the reliable form of LLM self-correction: the
model sees actual tracebacks and wrong outputs, not self-generated guesses.

Sandbox note: uses `python -I -S` (isolated, no site-packages), a restricted
builtins wrapper, CPU/memory/time limits, and no network imports. This is basic
isolation suitable for a private VPS; production multi-tenant use should run
untrusted code in a dedicated network-less container.
"""
from __future__ import annotations

import ast
import json
import logging
import re
import subprocess
import sys
import textwrap
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("acronous.code_runner")

TIMEOUT_S = 6
MAX_OUTPUT = 4000
MAX_REPAIR_ROUNDS = 3

_BLOCKED_NAMES = {
    "open", "exec", "eval", "compile", "__import__", "input", "breakpoint",
    "globals", "locals", "vars", "exit", "quit", "help",
}
_ALLOWED_IMPORTS = {
    "math", "collections", "itertools", "functools", "heapq", "bisect",
    "string", "re", "array", "operator", "statistics", "decimal", "fractions",
    "typing", "dataclasses", "enum", "copy", "random", "datetime", "json",
}

_RUNNER_TEMPLATE = '''
import sys, builtins, json
_ALLOWED = set(json.loads(sys.argv[1]))
_BLOCKED = set(json.loads(sys.argv[2]))
_real_import = builtins.__import__
def _safe_import(name, *a, **kw):
    root = name.split(".")[0]
    if root not in _ALLOWED:
        raise ImportError("import not allowed: " + root)
    return _real_import(name, *a, **kw)
_safe_builtins = dict(vars(builtins))
_safe_builtins["__import__"] = _safe_import
for n in _BLOCKED:
    _safe_builtins.pop(n, None)
builtins.__dict__.clear()
builtins.__dict__.update(_safe_builtins)
sys.argv = ["solution"]
'''

_FENCE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_code(text: str) -> str:
    """Extract Python code from a fenced block; fall back to raw text if it parses."""
    s = str(text or "")
    m = _FENCE_RE.search(s)
    candidate = textwrap.dedent(m.group(1)).strip() if m else textwrap.dedent(s).strip()
    try:
        ast.parse(candidate)
        return candidate
    except SyntaxError:
        # Try all fenced blocks; first syntactically valid wins
        for block in _FENCE_RE.findall(s):
            c = textwrap.dedent(block).strip()
            try:
                ast.parse(c)
                return c
            except SyntaxError:
                continue
        return candidate


def safe_exec(code: str, test_code: str = "", timeout_s: int = TIMEOUT_S) -> Dict[str, Any]:
    """Run code + optional test assertions in a restricted child process."""
    script = (code or "").strip()
    if not script:
        return {"ok": False, "error": "empty_code", "output": "No code produced."}
    try:
        ast.parse(script)
    except SyntaxError as exc:
        return {"ok": False, "error": "syntax_error", "output": f"SyntaxError: {exc}"}
    full = script + ("\n\n" + textwrap.dedent(test_code).strip() if test_code.strip() else "")
    payload = _RUNNER_TEMPLATE + "\n" + full
    try:
        import resource
        def _limits():
            resource.setrlimit(resource.RLIMIT_CPU, (timeout_s, timeout_s + 1))
            resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
        preexec = _limits
    except (ImportError, OSError, ValueError):
        preexec = None

    cmd = [sys.executable, "-I", "-S", "-c", payload,
           json.dumps(sorted(_ALLOWED_IMPORTS)), json.dumps(sorted(_BLOCKED_NAMES))]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s,
            preexec_fn=preexec, env={"PATH": "", "HOME": "", "TMPDIR": ""},
        )
        out = (proc.stdout + proc.stderr)[:MAX_OUTPUT]
        return {"ok": proc.returncode == 0, "returncode": proc.returncode,
                "output": out.strip() or ("passed" if proc.returncode == 0 else "failed")}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "output": f"Execution exceeded {timeout_s}s."}
    except Exception as exc:
        return {"ok": False, "error": "runner_error", "output": f"{type(exc).__name__}: {exc}"}


def entry_function(code: str) -> Optional[str]:
    """Find the first top-level function name for test harness generation."""
    try:
        tree = ast.parse(code)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name
    except SyntaxError:
        pass
    return None


def auto_tests(code: str, cases: Optional[List[str]] = None) -> str:
    """Build a minimal smoke-test harness; caller-supplied cases always take priority."""
    if cases:
        return "\n".join(cases)
    fn = entry_function(code)
    if not fn:
        return ""
    # Generic callable smoke check (cannot invent domain assertions safely)
    return f"assert callable({fn}), 'missing solution function {fn}'"


def verify_solution(code: str, test_code: str = "", cases: Optional[List[str]] = None) -> Dict[str, Any]:
    """Run extracted code against supplied or smoke test cases."""
    cleaned = extract_code(code)
    tests = test_code or auto_tests(cleaned, cases)
    res = safe_exec(cleaned, tests)
    res["code"] = cleaned
    return res


def verify_and_repair(
    problem: str,
    generate: Callable[[str], str],
    test_code: str = "",
    cases: Optional[List[str]] = None,
    max_rounds: int = MAX_REPAIR_ROUNDS,
) -> Dict[str, Any]:
    """Generate → execute → feed real failure back → repair, up to max_rounds.

    `generate(prompt)` returns a model answer string (any backend).
    """
    history: List[Dict[str, Any]] = []
    prompt = (
        "Solve this programming problem. Return ONLY one fenced Python code block "
        "with a clean function solution and no explanation.\n\n" + problem
    )
    last = None
    for round_idx in range(max(1, max_rounds)):
        try:
            answer = generate(prompt)
        except Exception as exc:
            return {"ok": False, "error": "generation_failed", "detail": str(exc), "rounds": history}
        res = verify_solution(answer, test_code, cases)
        history.append({"round": round_idx + 1, "ok": res["ok"], "output": res["output"][:600]})
        last = res
        if res["ok"]:
            return {"ok": True, "code": res["code"], "rounds": history,
                    "output": res["output"], "summary": f"Passed verification in {round_idx + 1} round(s)."}
        prompt = (
            "Your previous Python solution failed verification. Fix the exact error below "
            "and return ONLY one corrected fenced Python code block.\n\n"
            "PROBLEM:\n" + problem + "\n\nVERIFICATION FAILURE:\n" + res["output"][:2000]
        )
    return {"ok": False, "code": (last or {}).get("code", ""), "rounds": history,
            "output": (last or {}).get("output", ""),
            "summary": f"Did not pass verification after {len(history)} round(s)."}
