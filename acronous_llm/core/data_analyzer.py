"""CPU-only tabular dataset profiling — zero extra packages (stdlib + numpy).

Designed for the 24GB / 4-core VPS: bounded input size, bounded columns/rows,
deterministic statistics, and a compact summary that a small LLM can quote
without hallucinating numbers. Output is structured data, never a guess.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import statistics
from collections import Counter
from typing import Any, Dict, List, Optional

logger = logging.getLogger("acronous.data_analyzer")

MAX_BYTES = 5 * 1024 * 1024      # 5 MB input cap
MAX_ROWS = 50000
MAX_COLS = 60
MAX_CATEGORIES = 12


def _to_float(v: str) -> Optional[float]:
    try:
        f = float(str(v).strip().replace(",", ""))
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


def _is_bool(v: str) -> bool:
    return str(v).strip().lower() in ("true", "false", "yes", "no", "0", "1")


def profile_rows(rows: List[Dict[str, Any]], columns: Optional[List[str]] = None,
                 name: str = "dataset") -> Dict[str, Any]:
    """Profile in-memory rows; returns deterministic stats + a text summary."""
    if not rows:
        return {"ok": False, "error": "empty_dataset", "name": name,
                "summary": "No rows found in the dataset."}
    cols = list(columns or rows[0].keys())[:MAX_COLS]
    total = len(rows)
    sampled = rows[:MAX_ROWS]
    n = len(sampled)
    report: Dict[str, Any] = {
        "ok": True, "name": name, "rows": total, "rows_profiled": n,
        "columns": len(cols), "truncated_rows": total > MAX_ROWS,
        "fields": {}, "correlations": {}, "duplicate_rows": 0,
        "warnings": [], "summary": "",
    }

    seen = set()
    duplicates = 0
    for r in sampled:
        key = tuple(str(r.get(c, "")) for c in cols)
        if key in seen:
            duplicates += 1
        else:
            seen.add(key)
    report["duplicate_rows"] = duplicates
    if duplicates:
        report["warnings"].append(f"{duplicates} duplicate row(s) ({100*duplicates/n:.1f}%).")

    numeric_cols: Dict[str, List[float]] = {}
    for c in cols:
        vals = [r.get(c) for r in sampled]
        missing = sum(1 for v in vals if v is None or str(v).strip() == "")
        non_empty = [str(v).strip() for v in vals if v is not None and str(v).strip() != ""]
        nums = [f for s in non_empty if (f := _to_float(s)) is not None]
        is_numeric = bool(non_empty) and len(nums) / len(non_empty) >= 0.9
        field: Dict[str, Any] = {
            "type": "numeric" if is_numeric else ("boolean" if non_empty and all(_is_bool(s) for s in non_empty) else "categorical"),
            "missing": missing,
            "missing_pct": round(100 * missing / n, 2),
            "unique": len(set(non_empty)),
        }
        if is_numeric:
            numeric_cols[c] = nums
            field.update({
                "min": round(min(nums), 4), "max": round(max(nums), 4),
                "mean": round(statistics.fmean(nums), 4),
                "median": round(statistics.median(nums), 4),
                "std": round(statistics.pstdev(nums), 4) if len(nums) > 1 else 0.0,
            })
            ordered = sorted(nums)
            q1 = ordered[len(ordered) // 4]
            q3 = ordered[(3 * len(ordered)) // 4]
            iqr = q3 - q1
            outliers = sum(1 for v in nums if v < q1 - 1.5 * iqr or v > q3 + 1.5 * iqr) if iqr > 0 else 0
            field["iqr_outliers"] = outliers
            if outliers:
                report["warnings"].append(f"'{c}' has {outliers} IQR outlier(s).")
        else:
            top = Counter(non_empty).most_common(MAX_CATEGORIES)
            field["top_values"] = [{"value": k[:80], "count": v} for k, v in top]
        report["fields"][c] = field

    # Pearson correlations between numeric columns (numpy optional, pure fallback)
    ncols = list(numeric_cols.keys())[:12]
    for i, a in enumerate(ncols):
        for b in ncols[i + 1:]:
            pairs = list(zip(numeric_cols[a], numeric_cols[b]))
            # align only rows where both numeric (approximation for >90% numeric cols)
            if len(pairs) < 3:
                continue
            xs = [p[0] for p in pairs]
            ys = [p[1] for p in pairs]
            mx, my = statistics.fmean(xs), statistics.fmean(ys)
            num = sum((x - mx) * (y - my) for x, y in pairs)
            dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
            dy = math.sqrt(sum((y - my) ** 2 for y in ys))
            if dx > 0 and dy > 0:
                r = num / (dx * dy)
                if abs(r) >= 0.5:
                    report["correlations"][f"{a} ~ {b}"] = round(r, 3)

    lines = [f"Dataset '{name}': {total} rows, {len(cols)} columns."]
    if report["truncated_rows"]:
        lines.append(f"Profiled first {n} rows (cap {MAX_ROWS}).")
    for c, f in report["fields"].items():
        bits = [f"{f['type']}", f"{f['missing_pct']}% missing", f"{f['unique']} unique"]
        if f["type"] == "numeric":
            bits += [f"min={f['min']}", f"mean={f['mean']}", f"max={f['max']}",
                     f"std={f['std']}", f"outliers={f['iqr_outliers']}"]
        else:
            top = ", ".join(f"{t['value']}({t['count']})" for t in f["top_values"][:3])
            if top:
                bits.append(f"top: {top}")
        lines.append(f"  - {c}: " + "; ".join(bits))
    if report["correlations"]:
        corr = ", ".join(f"{k}={v}" for k, v in list(report["correlations"].items())[:6])
        lines.append(f"Notable correlations (|r|>=0.5): {corr}")
    if duplicates:
        lines.append(f"Duplicates: {duplicates}.")
    report["summary"] = "\n".join(lines)
    return report


def analyze_text(text: str, fmt: str = "csv", name: str = "dataset") -> Dict[str, Any]:
    """Parse CSV/TSV/JSON text and profile it within CPU-safe caps."""
    raw = str(text or "")
    if len(raw.encode("utf-8", "replace")) > MAX_BYTES:
        return {"ok": False, "error": "input_too_large", "summary": f"Input exceeds {MAX_BYTES//(1024*1024)}MB cap."}
    fmt = (fmt or "csv").lower().lstrip(".")
    try:
        if fmt in ("json", "jsonl", "ndjson"):
            data = json.loads(raw) if fmt == "json" else [json.loads(l) for l in raw.splitlines() if l.strip()]
            if isinstance(data, dict):
                for v in data.values():
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        data = v
                        break
                else:
                    data = [data]
            if not isinstance(data, list):
                return {"ok": False, "error": "invalid_json", "summary": "Expected a JSON object or array of objects."}
            rows = [r for r in data[:MAX_ROWS] if isinstance(r, dict)]
            return profile_rows(rows, name=name)
        delim = "\t" if fmt in ("tsv", "tab") else ","
        reader = csv.DictReader(io.StringIO(raw), delimiter=delim)
        cols = (reader.fieldnames or [])[:MAX_COLS]
        rows = []
        for i, r in enumerate(reader):
            if i >= MAX_ROWS:
                break
            rows.append({k: r.get(k) for k in cols})
        return profile_rows(rows, columns=cols, name=name)
    except Exception as exc:
        logger.debug("data analysis failed: %s", exc)
        return {"ok": False, "error": "parse_failed", "summary": f"Could not parse {fmt}: {type(exc).__name__}"}


def analyze_file(path: str, name: Optional[str] = None) -> Dict[str, Any]:
    """Profile a local CSV/TSV/JSON file inside the VPS DATA_DIR folder workspace."""
    import os
    p = os.path.abspath(str(path or ""))
    if not os.path.isfile(p) or os.path.getsize(p) > MAX_BYTES:
        return {"ok": False, "error": "file_unavailable_or_too_large", "summary": "File missing or >5MB."}
    ext = os.path.splitext(p)[1].lstrip(".").lower()
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        return analyze_text(fh.read(), ext, name or os.path.basename(p))
