"""VPS-only folder workspace with strict storage quotas.

Every file created by the agentic stack lives on the Contabo VPS under
DATA_DIR/folders/<safe_user_key>/<safe_folder_name>/... — never on a client
device. All paths are sanitized, symlinks are refused, names/files/folders and
total disk usage are bounded, and oldest folders are pruned (LRU by mtime)
before a write can exceed the fixed VPS disk budget.
"""
import io
import logging
import math
import os
import re
import shutil
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

from acronous_llm.agentic.utils import data_dir, safe_text

logger = logging.getLogger(__name__)


class FolderStorageFull(Exception):
    """Raised when VPS folder quota or free-disk floor cannot be satisfied."""
    code = "storage_limit"

    def __init__(self, message: str = "VPS folder storage is full — download or delete an older folder to make room."):
        super().__init__(message)
        self.user_message = message


_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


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


class FolderWorkspace:
    """Bounded, traversal-safe file storage rooted at DATA_DIR/folders."""

    def __init__(self, root: Optional[str] = None, config=None):
        self.config = config
        data_root = (data_dir() / "folders").resolve()
        requested = str(root or os.getenv("ACRONOUS_FOLDER_ROOT", "") or "").strip()
        # Storage is fixed to the VPS DATA_DIR — never follow a configured root
        # that points outside DATA_DIR.
        if requested:
            try:
                cand = Path(requested).resolve()
                if cand == data_root or data_root in cand.parents:
                    self.root = cand
                else:
                    logger.warning("ignoring ACRONOUS_FOLDER_ROOT outside DATA_DIR")
                    self.root = data_root
            except Exception:
                self.root = data_root
        else:
            self.root = data_root
        self._lock = threading.RLock()
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.warning("folder workspace root unavailable: %s", exc)

    # ── config-driven limits ───────────────────────────────────────────
    def _limit(self, attr: str, env: str, default: Any) -> Any:
        cfg_val = getattr(self.config, attr, None) if self.config is not None else None
        if cfg_val is not None and str(cfg_val).strip():
            return cfg_val
        raw = os.getenv(env, "").strip()
        if raw:
            return raw
        return default

    def _int(self, attr: str, env: str, default: int) -> int:
        try:
            return max(1, int(self._limit(attr, env, default)))
        except Exception:
            return default

    def _float(self, attr: str, env: str, default: float) -> float:
        try:
            return max(0.0, float(self._limit(attr, env, default)))
        except Exception:
            return default

    @property
    def max_total_bytes(self) -> int:
        return self._int("FOLDER_MAX_TOTAL_MB", "ACRONOUS_FOLDER_MAX_TOTAL_MB", 2048) * 1024 * 1024

    @property
    def max_user_bytes(self) -> int:
        return self._int("FOLDER_MAX_USER_MB", "ACRONOUS_FOLDER_MAX_USER_MB", 256) * 1024 * 1024

    @property
    def max_folders_per_user(self) -> int:
        return self._int("FOLDER_MAX_FOLDERS_PER_USER", "ACRONOUS_FOLDER_MAX_FOLDERS_PER_USER", 50)

    @property
    def max_files_per_folder(self) -> int:
        return self._int("FOLDER_MAX_FILES_PER_FOLDER", "ACRONOUS_FOLDER_MAX_FILES_PER_FOLDER", 200)

    @property
    def max_file_bytes(self) -> int:
        return self._int("FOLDER_MAX_FILE_BYTES", "ACRONOUS_FOLDER_MAX_FILE_BYTES", 262144)

    @property
    def max_name_chars(self) -> int:
        return self._int("FOLDER_MAX_NAME_CHARS", "ACRONOUS_FOLDER_MAX_NAME_CHARS", 80)

    @property
    def max_depth(self) -> int:
        return self._int("FOLDER_MAX_DEPTH", "ACRONOUS_FOLDER_MAX_DEPTH", 8)

    @property
    def min_free_bytes(self) -> int:
        gb = self._float("FOLDER_MIN_FREE_GB", "ACRONOUS_FOLDER_MIN_FREE_GB", 40.0)
        return int(gb * 1_000_000_000)

    # ── safe name / path handling ──────────────────────────────────────
    def safe_user_key(self, user_key: Any) -> str:
        s = re.sub(r"[^A-Za-z0-9_-]+", "-", safe_text(user_key, 160)).strip("-").lower()
        return (s or "shared")[:min(48, self.max_name_chars)]

    def safe_folder_name(self, name: Any) -> str:
        s = safe_text(name, 300).replace("\\", "/").strip()
        s = s.split("/")[-1].strip()  # never allow nested folder names here
        s = re.sub(r"[^A-Za-z0-9._-]+", "-", s)
        s = s.strip(".-").replace("..", "-")
        s = re.sub(r"-{2,}", "-", s)
        limit = min(self.max_name_chars, 80)
        s = s[:limit].strip(".-")
        if not s or s.lower() in _RESERVED_NAMES:
            raise ValueError("invalid folder name")
        return s

    def safe_rel_path(self, path: Any) -> str:
        """Normalize and validate a relative path; reject traversal & symlinks."""
        return safe_rel_path(path, self.max_depth)

    def _resolve(self, user_key: str, folder_name: str = "", rel: str = "",
                 create: bool = False, is_dir: bool = False) -> Path:
        """Resolve inside root, verifying no symlink escapes the workspace."""
        u = self.safe_user_key(user_key)
        f = self.safe_folder_name(folder_name) if folder_name else ""
        parts = [p for p in (u, f, rel) if p]
        target = self.root.joinpath(*parts)
        # Check every existing ancestor for symlinks before resolving.
        cursor = self.root
        for part in parts:
            cursor = cursor / part
            try:
                if cursor.is_symlink():
                    raise ValueError("symlinks are not allowed in folder paths")
            except OSError:
                pass
        resolved = target.resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise ValueError("path escapes folder workspace")
        if create:
            (resolved if is_dir else resolved.parent).mkdir(parents=True, exist_ok=True)
        return resolved

    # ── disk accounting + LRU pruning ──────────────────────────────────
    def _scan(self) -> Tuple[int, Dict[str, int], Dict[str, int], Dict[Tuple[str, str], Dict[str, Any]]]:
        """Return (global_bytes, per_user_bytes, per_user_folder_count, folder_index)."""
        global_bytes = 0
        per_user: Dict[str, int] = {}
        per_user_folders: Dict[str, int] = {}
        folders: Dict[Tuple[str, str], Dict[str, Any]] = {}
        try:
            for uentry in os.scandir(self.root):
                if not uentry.is_dir(follow_symlinks=False):
                    continue
                u = self.safe_user_key(uentry.name)
                per_user.setdefault(u, 0)
                per_user_folders.setdefault(u, 0)
                for fentry in os.scandir(uentry.path):
                    if not fentry.is_dir(follow_symlinks=False):
                        continue
                    fname = fentry.name
                    if os.path.islink(fentry.path):
                        continue
                    try:
                        fstat = fentry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size = 0
                    file_count = 0
                    for dirpath, dirnames, filenames in os.walk(fentry.path, followlinks=False):
                        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
                        for fn in filenames:
                            fp = os.path.join(dirpath, fn)
                            if os.path.islink(fp):
                                continue
                            try:
                                size += os.stat(fp, follow_symlinks=False).st_size
                                file_count += 1
                            except OSError:
                                continue
                    global_bytes += size
                    per_user[u] = per_user.get(u, 0) + size
                    per_user_folders[u] = per_user_folders.get(u, 0) + 1
                    folders[(u, fname)] = {
                        "mtime": fstat.st_mtime,
                        "bytes": size,
                        "files": file_count,
                        "path": Path(fentry.path),
                    }
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.debug("folder scan failed: %s", exc)
        return global_bytes, per_user, per_user_folders, folders

    def _free_bytes(self) -> int:
        try:
            return int(shutil.disk_usage(self.root).free)
        except Exception:
            return 10 ** 15

    def _prune(self, needed_bytes: int, user_key: str, protect: Tuple[str, str]) -> None:
        """Prune oldest folders (LRU by mtime) until the projected write fits."""
        gbytes, per_user, per_user_folders, folders = self._scan()
        free = self._free_bytes()
        min_free = self.min_free_bytes
        max_total = self.max_total_bytes
        max_user = self.max_user_bytes
        max_folders = self.max_folders_per_user
        u = self.safe_user_key(user_key)
        protected_bytes = folders.get(protect, {}).get("bytes", 0)
        delta = max(0, needed_bytes - protected_bytes)
        projected_total = gbytes + delta
        projected_user = per_user.get(u, 0) + delta
        projected_folders = per_user_folders.get(u, 0) + (0 if protect in folders else 1)

        def fits() -> bool:
            return (
                projected_total <= max_total
                and projected_user <= max_user
                and projected_folders <= max_folders
                and free >= min_free
            )

        if fits():
            return
        candidates = sorted(
            ((info["mtime"], key, info) for key, info in folders.items() if key != protect),
            key=lambda t: (t[0], t[1][0], t[1][1]),
        )
        for _mtime, key, info in candidates:
            if fits():
                break
            try:
                shutil.rmtree(info["path"])
            except Exception as exc:
                logger.debug("folder prune failed for %s: %s", key, exc)
                continue
            freed = int(info["bytes"])
            gbytes = max(0, gbytes - freed)
            if key[0] == u:
                per_user[u] = max(0, per_user.get(u, 0) - freed)
                per_user_folders[u] = max(0, per_user_folders.get(u, 0) - 1)
            projected_total = gbytes + delta
            projected_user = per_user.get(u, 0) + delta
            projected_folders = per_user_folders.get(u, 0) + (0 if protect in folders else 1)
            free = self._free_bytes()  # refresh after actual deletion

        if not fits():
            raise FolderStorageFull()

    # ── public API ─────────────────────────────────────────────────────
    def create_folder(self, user_key: str, folder_name: str,
                      files: Optional[List[Dict[str, Any]]] = None,
                      folders: Optional[List[str]] = None) -> Dict[str, Any]:
        """Create a real folder + files on the VPS under bounded quotas."""
        u = self.safe_user_key(user_key)
        name = self.safe_folder_name(folder_name)
        prepared: Dict[str, bytes] = {}
        for item in files or []:
            if not isinstance(item, dict):
                continue
            rel = self.safe_rel_path(item.get("path") or item.get("name") or "")
            content = item.get("content", "")
            if isinstance(content, (bytes, bytearray)):
                data = bytes(content)
            else:
                data = safe_text(content if content is not None else "",
                                 self.max_file_bytes * 2 + 100).encode("utf-8", "replace")
            if len(data) > self.max_file_bytes:
                raise ValueError(f"file '{rel}' exceeds {self.max_file_bytes} byte limit")
            prepared[rel] = data
        if len(prepared) > self.max_files_per_folder:
            raise ValueError(f"folder exceeds {self.max_files_per_folder} file limit")

        dirs: List[str] = []
        for d in folders or []:
            rel = self.safe_rel_path(d)
            if rel not in dirs:
                dirs.append(rel)
        if len(dirs) > self.max_files_per_folder:
            raise ValueError("too many subdirectories")

        needed = sum(len(v) for v in prepared.values())
        with self._lock:
            # Enforce global/user quotas + the VPS free-disk floor (LRU prune).
            self._prune(needed, u, (u, name))
            target = self._resolve(u, name, create=True, is_dir=True)
            # Re-check the actual on-disk size of files we are about to overwrite
            # so repeated writes to the same folder cannot inflate usage.
            overwrite_savings = 0
            for rel, data in prepared.items():
                fp = self._resolve(u, name, rel)
                if fp.is_file() and not fp.is_symlink():
                    try:
                        overwrite_savings += min(fp.stat().st_size, len(data))
                    except OSError:
                        pass
            effective_needed = max(0, needed - overwrite_savings)
            if effective_needed:
                self._prune(effective_needed, u, (u, name))

            for rel in dirs:
                self._resolve(u, name, rel, create=True, is_dir=True)
            written = []
            for rel, data in prepared.items():
                fp = self._resolve(u, name, rel, create=True)
                tmp = fp.with_name(f".{fp.name}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    with open(tmp, "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                    self._atomic_replace(tmp, fp)
                except OSError as exc:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
                    if exc.errno in (28, 122):  # ENOSPC / EDQUOT
                        raise FolderStorageFull() from exc
                    raise
                written.append({"path": rel, "size": len(data)})
            # Build tree relative to the folder root.
            tree = self._tree_lines(target)
            created_at = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc).isoformat()
            return {
                "ok": True,
                "name": name,
                "user_key": u,
                "path": f"{u}/{name}",
                "files": written,
                "folders": dirs,
                "tree": tree,
                "bytes": sum(f["size"] for f in written),
                "created_at": created_at,
            }

    @staticmethod
    def _atomic_replace(tmp: Path, fp: Path):
        """Atomic replace with a short retry (Windows/AV handle races)."""
        import time
        last = None
        for attempt in range(4):
            try:
                os.replace(tmp, fp)
                return
            except (PermissionError, OSError) as exc:
                last = exc
                if os.name != "nt" and exc.errno in (28, 122):
                    raise FolderStorageFull() from exc
                time.sleep(0.02 * (attempt + 1))
        if last is not None:
            raise last

    def _tree_lines(self, folder_path: Path) -> List[str]:
        lines = []
        try:
            for dirpath, dirnames, filenames in os.walk(folder_path, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
                rel_dir = Path(dirpath).relative_to(folder_path)
                prefix = "" if str(rel_dir) == "." else str(rel_dir).replace("\\", "/") + "/"
                for d in dirnames:
                    lines.append(prefix + d + "/")
                for fn in sorted(filenames):
                    if fn.startswith(".") and fn.endswith(".tmp"):
                        continue
                    fp = os.path.join(dirpath, fn)
                    if os.path.islink(fp):
                        continue
                    lines.append(prefix + fn)
                if len(lines) >= self.max_files_per_folder + 100:
                    break
        except Exception:
            pass
        return sorted(lines)[:self.max_files_per_folder + 50]

    def list_folders(self, user_key: str) -> List[Dict[str, Any]]:
        u = self.safe_user_key(user_key)
        user_root = self._resolve(u)
        out = []
        try:
            for entry in os.scandir(user_root):
                if not entry.is_dir(follow_symlinks=False) or os.path.islink(entry.path):
                    continue
                try:
                    name = self.safe_folder_name(entry.name)
                except ValueError:
                    continue
                size, count = 0, 0
                for dirpath, dirnames, filenames in os.walk(entry.path, followlinks=False):
                    dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
                    for fn in filenames:
                        fp = os.path.join(dirpath, fn)
                        if os.path.islink(fp):
                            continue
                        try:
                            size += os.stat(fp, follow_symlinks=False).st_size
                            count += 1
                        except OSError:
                            continue
                st = entry.stat(follow_symlinks=False)
                out.append({
                    "name": name,
                    "user_key": u,
                    "path": f"{u}/{name}",
                    "file_count": min(count, self.max_files_per_folder),
                    "total_bytes": size,
                    "folders": self._tree_lines(Path(entry.path)),
                    "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    "mtime": round(st.st_mtime, 3),
                })
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.debug("list_folders failed: %s", exc)
        return sorted(out, key=lambda x: x["mtime"], reverse=True)

    def read_file(self, user_key: str, folder_name: str, path: str) -> str:
        rel = self.safe_rel_path(path)
        fp = self._resolve(user_key, folder_name, rel)
        if not fp.is_file() or fp.is_symlink():
            raise FileNotFoundError("file not found")
        if fp.stat().st_size > self.max_file_bytes:
            raise ValueError("file exceeds per-file limit")
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            return f.read(self.max_file_bytes)

    def folder_manifest(self, user_key: str, folder_name: str) -> Dict[str, Any]:
        u = self.safe_user_key(user_key)
        name = self.safe_folder_name(folder_name)
        target = self._resolve(u, name)
        if not target.is_dir():
            return {"folder_name": name, "user_key": u, "path": f"{u}/{name}",
                    "files": [], "folders": [], "tree": [], "created_at": ""}
        files = []
        folders = set()
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            base = Path(dirpath).relative_to(target)
            prefix = "" if str(base) == "." else str(base).replace("\\", "/") + "/"
            for d in dirnames:
                folders.add(prefix + d)
            for fn in sorted(filenames):
                if len(files) >= self.max_files_per_folder:
                    break
                fp = os.path.join(dirpath, fn)
                if os.path.islink(fp):
                    continue
                try:
                    size = os.stat(fp, follow_symlinks=False).st_size
                    if size > self.max_file_bytes:
                        content = ""
                    else:
                        with open(fp, "r", encoding="utf-8", errors="replace") as f:
                            content = f.read(self.max_file_bytes)
                except OSError:
                    continue
                rel = prefix + fn
                files.append({"path": rel, "name": fn, "size": size, "content": content})
        st = target.stat()
        return {
            "folder_name": name,
            "user_key": u,
            "path": f"{u}/{name}",
            "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "files": files,
            "folders": sorted(folders)[:self.max_files_per_folder],
            "tree": self._tree_lines(target),
        }

    def delete_folder(self, user_key: str, folder_name: str) -> bool:
        try:
            target = self._resolve(user_key, folder_name)
        except (ValueError, OSError):
            return False
        if target == self.root or self.root not in target.parents:
            return False
        with self._lock:
            try:
                if not target.is_dir() or target.is_symlink():
                    return False
                shutil.rmtree(target)
                return True
            except Exception as exc:
                logger.debug("delete_folder failed: %s", exc)
                return False

    def iter_folder_zip(self, user_key: str, folder_name: str) -> Iterable[bytes]:
        """Build a bounded ZIP in memory on the VPS and yield streaming chunks.

        No temporary copy on VPS disk and no client-side generation.
        """
        manifest = self.folder_manifest(user_key, folder_name)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in manifest.get("files") or []:
                zf.writestr(item["path"], item.get("content", "").encode("utf-8", "replace"))
        buf.seek(0)
        while True:
            chunk = buf.read(65536)
            if not chunk:
                break
            yield chunk

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            gbytes, per_user, per_user_folders, folders = self._scan()
        return {
            "used_mb": round(gbytes / (1024 * 1024), 2),
            "max_total_mb": round(self.max_total_bytes / (1024 * 1024), 2),
            "max_user_mb": round(self.max_user_bytes / (1024 * 1024), 2),
            "free_gb": round(self._free_bytes() / 1_000_000_000, 2),
            "min_free_gb": round(self.min_free_bytes / 1_000_000_000, 2),
            "folders": len(folders),
            "users": len(per_user),
            "max_folders_per_user": self.max_folders_per_user,
            "max_files_per_folder": self.max_files_per_folder,
            "max_file_bytes": self.max_file_bytes,
            "root": "DATA_DIR/folders",
        }


__all__ = ["FolderWorkspace", "FolderStorageFull"]
