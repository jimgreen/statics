"""按天存储、默认 90 天可配置自动清理的运行日志文件引擎与高密度 Web 日志查看器。

零第三方依赖，线程安全，不写数据库，支持：
- 按天滚动存储 ``{module}-{tag}-YYYYMMDD.log``；
- 默认保留 90 天（可通过配置文件、环境变量或 Web API 动态设置 1..3650 天并定期自动删除过期文件）；
- 高频循环冷却限频（防止持续异常刷爆磁盘）；
- 按日期选择文件、按名称过滤文件、按类型/级别/关键字筛选日志内容与原始文件下载；
- 内置符合工程高密度与三语（中/英/俄）规范的独立运行日志人机界面。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import html
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

LOG = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 90
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3650
_CLEANUP_INTERVAL_SEC = 3600.0
_CONFIG_FILENAME = ".runtime-log-config.json"

_DATE_IN_NAME_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")
_STRUCTURED_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)\s+"
    r"\[(?P<level>[A-Za-z]+)\]\s+"
    r"\[(?P<type>[^\]]+)\]\s+"
    r"\[(?P<event>[^\]]+)\]\s*"
    r"(?P<msg>.*)$"
)
_GENERIC_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?|\d{2}:\d{2}:\d{2})\s+"
    r"(?:\[?(?P<level>DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL|FATAL|PROCESS|错误|警告|日志|进程)\]?)[:\s-]*"
    r"(?P<msg>.*)$",
    re.IGNORECASE,
)
_SAFE_TAG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_LEVEL_MAP = {
    "WARN": "WARNING",
    "FATAL": "ERROR",
    "CRITICAL": "ERROR",
    "错误": "ERROR",
    "警告": "WARNING",
    "日志": "INFO",
    "进程": "INFO",
}


def _normalize_level(level: str | None) -> str:
    raw = str(level or "INFO").strip().upper()
    return _LEVEL_MAP.get(raw, raw if raw in {"DEBUG", "INFO", "WARNING", "ERROR"} else "INFO")


def _clean_single_line(text: Any, *, max_len: int = 2000) -> str:
    s = str(text if text is not None else "").replace("\r", " ").replace("\n", " | ").strip()
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


def _parse_retention_days(value: Any, *, default: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError("日志保留天数必须是 1 到 3650 之间的整数")
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        if default is not None:
            return default
        raise ValueError("日志保留天数必须是 1 到 3650 之间的整数") from exc
    if days < MIN_RETENTION_DAYS or days > MAX_RETENTION_DAYS:
        if default is not None:
            return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, days))
        raise ValueError(f"日志保留天数必须在 {MIN_RETENTION_DAYS} 到 {MAX_RETENTION_DAYS} 之间")
    return days


def _extract_file_date(filename: str, fallback_mtime: float | None = None) -> str:
    m = _DATE_IN_NAME_RE.search(filename)
    if m:
        y, mo, d = m.group(1), m.group(2), m.group(3)
        try:
            return date(int(y), int(mo), int(d)).isoformat()
        except ValueError:
            pass
    if fallback_mtime is not None:
        try:
            return datetime.fromtimestamp(fallback_mtime).strftime("%Y-%m-%d")
        except (OSError, ValueError, OverflowError):
            pass
    return ""


def _parse_log_line(raw_line: str, line_no: int) -> dict[str, Any]:
    line = raw_line.rstrip("\r\n")
    m = _STRUCTURED_LINE_RE.match(line)
    if m:
        return {
            "line_no": line_no,
            "timestamp": m.group("ts"),
            "level": _normalize_level(m.group("level")),
            "type": m.group("type").strip() or "system",
            "event": m.group("event").strip() or "-",
            "message": m.group("msg").strip(),
            "raw": line,
        }
    g = _GENERIC_LINE_RE.match(line)
    if g:
        return {
            "line_no": line_no,
            "timestamp": g.group("ts"),
            "level": _normalize_level(g.group("level")),
            "type": "system",
            "event": "-",
            "message": g.group("msg").strip(),
            "raw": line,
        }
    return {
        "line_no": line_no,
        "timestamp": "",
        "level": "INFO",
        "type": "raw",
        "event": "-",
        "message": line,
        "raw": line,
    }


class DailyRuntimeLogger:
    """线程安全的按天滚动 .log 日志写入、90 天自动清理与检索器。"""

    def __init__(
        self,
        log_dir: str | Path,
        *,
        module: str,
        env_prefix: str | None = None,
        default_retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self.log_dir = Path(log_dir).resolve()
        self.module = _SAFE_TAG_RE.sub("_", str(module or "app").strip().lower()).strip("_") or "app"
        self.env_prefix = (env_prefix or self.module).upper()
        self._default_retention_days = _parse_retention_days(
            default_retention_days, default=DEFAULT_RETENTION_DAYS
        )
        self._lock = threading.RLock()
        self._throttle: dict[str, tuple[float, int, str]] = {}
        self._last_cleanup_mono = 0.0
        self._last_day_key = ""
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    @property
    def config_path(self) -> Path:
        return self.log_dir / _CONFIG_FILENAME

    def _env_retention_days(self) -> int:
        for key in (f"{self.env_prefix}_LOG_RETENTION_DAYS", "QINLING_LOG_RETENTION_DAYS"):
            raw = os.environ.get(key)
            if raw and raw.strip():
                return _parse_retention_days(raw, default=self._default_retention_days)
        return self._default_retention_days

    def get_retention_days(self) -> int:
        cfg_path = self.config_path
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "retention_days" in data:
                    return _parse_retention_days(data["retention_days"], default=self._default_retention_days)
            except (OSError, ValueError, TypeError):
                pass
        return self._env_retention_days()

    def get_config(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "log_dir": str(self.log_dir),
            "retention_days": self.get_retention_days(),
            "default_retention_days": DEFAULT_RETENTION_DAYS,
        }

    def set_retention_days(self, retention_days: Any) -> dict[str, Any]:
        days = _parse_retention_days(retention_days)
        with self._lock:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.log_dir / f"{_CONFIG_FILENAME}.tmp"
            payload = {
                "retention_days": days,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.config_path)
        return {
            "module": self.module,
            "log_dir": str(self.log_dir),
            "retention_days": days,
            "updated_at": payload["updated_at"],
        }

    def _safe_file_tag(self, file_tag: str | None) -> str:
        cleaned = _SAFE_TAG_RE.sub("-", str(file_tag or "runtime").strip().lower()).strip("-")
        return cleaned or "runtime"

    def current_file_path(self, *, file_tag: str = "runtime", now: datetime | None = None) -> Path:
        dt = now or datetime.now()
        tag = self._safe_file_tag(file_tag)
        return self.log_dir / f"{self.module}-{tag}-{dt.strftime('%Y%m%d')}.log"

    def log(
        self,
        level: str,
        log_type: str,
        event: str,
        message: str,
        *,
        file_tag: str = "runtime",
        details: dict[str, Any] | None = None,
        exc: BaseException | None = None,
    ) -> Path | None:
        """同步追加一条按天滚动日志到 .log 文件；任何写盘异常绝不反噬主流程。"""
        lv = _normalize_level(level)
        ltype = _clean_single_line(log_type or "system", max_len=64).replace("]", ")")
        ev = _clean_single_line(event or "event", max_len=80).replace("]", ")")
        msg = _clean_single_line(message, max_len=1600)
        extras: list[str] = []
        if details:
            for k, v in list(details.items())[:16]:
                if v is None or v == "":
                    continue
                extras.append(f"{k}={_clean_single_line(v, max_len=240)}")
        if exc is not None:
            extras.append(f"exc={type(exc).__name__}: {_clean_single_line(exc, max_len=400)}")
        body = f"{msg} | {' '.join(extras)}" if extras else msg
        now = datetime.now()
        ts = now.strftime("%Y-%m-%d %H:%M:%S.") + f"{now.microsecond // 1000:03d}"
        line = f"{ts} [{lv}] [{ltype}] [{ev}] {body}\n"
        day_key = now.strftime("%Y%m%d")
        try:
            with self._lock:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                path = self.current_file_path(file_tag=file_tag, now=now)
                with path.open("a", encoding="utf-8", newline="\n") as fp:
                    fp.write(line)
                if day_key != self._last_day_key or (time.monotonic() - self._last_cleanup_mono) >= _CLEANUP_INTERVAL_SEC:
                    self._last_day_key = day_key
                    self._cleanup_locked(force=False)
                return path
        except Exception:
            LOG.debug("runtime file log write skipped (%s): %s", self.module, msg, exc_info=True)
            return None

    def log_throttled(
        self,
        key: str,
        level: str,
        log_type: str,
        event: str,
        message: str,
        *,
        cooldown_sec: float = 60.0,
        file_tag: str = "runtime",
        details: dict[str, Any] | None = None,
        exc: BaseException | None = None,
    ) -> bool:
        """高频循环防刷屏写入：首次立即落盘，冷却期内聚合抑制次数。"""
        lv = _normalize_level(level)
        sig = f"{lv}:{log_type}:{event}:{str(message)[:200]}"
        now_mono = time.monotonic()
        suppressed = 0
        with self._lock:
            prev = self._throttle.get(key)
            if prev is not None and cooldown_sec > 0:
                last_ts, cnt, prev_sig = prev
                if prev_sig == sig and (now_mono - last_ts) < cooldown_sec:
                    self._throttle[key] = (last_ts, cnt + 1, prev_sig)
                    return False
                suppressed = cnt
            self._throttle[key] = (now_mono, 0, sig)
        merged_details = dict(details or {})
        if suppressed > 0:
            merged_details["suppressed"] = suppressed
        self.log(
            lv,
            log_type,
            event,
            message,
            file_tag=file_tag,
            details=merged_details or None,
            exc=exc,
        )
        return True

    def clear_throttle(
        self,
        key: str,
        recovered_message: str = "",
        *,
        log_type: str = "system",
        event: str = "recovered",
        file_tag: str = "runtime",
    ) -> bool:
        """故障恢复时清空限频状态并可选写入一条恢复日志。"""
        with self._lock:
            prev = self._throttle.pop(key, None)
        if prev is not None and recovered_message:
            _, suppressed, _ = prev
            details = {"suppressed": suppressed} if suppressed > 0 else None
            self.log("INFO", log_type, event, recovered_message, file_tag=file_tag, details=details)
            return True
        return False

    def _cleanup_locked(self, *, force: bool = False) -> dict[str, Any]:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_cleanup_mono) < _CLEANUP_INTERVAL_SEC:
            return {
                "skipped": True,
                "retention_days": self.get_retention_days(),
                "removed_files": 0,
                "freed_bytes": 0,
            }
        self._last_cleanup_mono = now_mono
        days = self.get_retention_days()
        cutoff_date = date.today() - timedelta(days=days)
        cutoff_ts = time.time() - float(days) * 86400.0
        removed = 0
        freed = 0
        if self.log_dir.is_dir():
            for entry in list(self.log_dir.iterdir()):
                if not entry.is_file() or entry.suffix.lower() != ".log":
                    continue
                try:
                    resolved = entry.resolve()
                    if not resolved.is_relative_to(self.log_dir):
                        continue
                    st = entry.stat()
                    fdate = _extract_file_date(entry.name)
                    expired = False
                    if fdate:
                        try:
                            expired = date.fromisoformat(fdate) < cutoff_date
                        except ValueError:
                            expired = st.st_mtime < cutoff_ts
                    else:
                        expired = st.st_mtime < cutoff_ts
                    if expired:
                        size = st.st_size
                        entry.unlink()
                        removed += 1
                        freed += size
                except OSError:
                    continue
        return {
            "skipped": False,
            "log_dir": str(self.log_dir),
            "retention_days": days,
            "removed_files": removed,
            "freed_bytes": freed,
        }

    def cleanup_expired(self, *, force: bool = True) -> dict[str, Any]:
        with self._lock:
            return self._cleanup_locked(force=force)

    def _scan_files(self) -> list[dict[str, Any]]:
        if not self.log_dir.is_dir():
            return []
        files: list[dict[str, Any]] = []
        for entry in self.log_dir.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".log":
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            fdate = _extract_file_date(entry.name, st.st_mtime)
            files.append(
                {
                    "name": entry.name,
                    "date": fdate,
                    "size": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "_mtime_ts": st.st_mtime,
                }
            )
        files.sort(key=lambda item: (item["date"], item["_mtime_ts"], item["name"]), reverse=True)
        for item in files:
            item.pop("_mtime_ts", None)
        return files

    def list_files(self, *, date_str: str = "", name_filter: str = "") -> dict[str, Any]:
        all_files = self._scan_files()
        all_dates = sorted({f["date"] for f in all_files if f["date"]}, reverse=True)
        d_filter = str(date_str or "").strip()
        n_filter = str(name_filter or "").strip().lower()
        filtered = []
        for item in all_files:
            if d_filter and item["date"] != d_filter:
                continue
            if n_filter and n_filter not in item["name"].lower():
                continue
            filtered.append(item)
        return {
            "module": self.module,
            "log_dir": str(self.log_dir),
            "retention_days": self.get_retention_days(),
            "dates": all_dates,
            "total_files": len(all_files),
            "files": filtered,
        }

    def resolve_file_path(self, file_name: str) -> Path:
        raw = str(file_name or "").strip()
        if not raw or "/" in raw or "\\" in raw or ".." in raw or not raw.lower().endswith(".log"):
            raise ValueError("无效的日志文件名")
        candidate = (self.log_dir / raw).resolve()
        if not candidate.is_relative_to(self.log_dir) or not candidate.is_file():
            raise FileNotFoundError(f"日志文件不存在: {raw}")
        return candidate

    def read_logs(
        self,
        *,
        file_name: str = "",
        date_str: str = "",
        name_filter: str = "",
        level: str = "",
        log_type: str = "",
        keyword: str = "",
        limit: int = 500,
        order: str = "desc",
    ) -> dict[str, Any]:
        try:
            max_items = max(1, min(5000, int(limit or 500)))
        except (TypeError, ValueError):
            max_items = 500
        listing = self.list_files(date_str=date_str, name_filter=name_filter)
        target_name = str(file_name or "").strip()
        if not target_name:
            if listing["files"]:
                target_name = listing["files"][0]["name"]
            else:
                return {
                    "module": self.module,
                    "log_dir": str(self.log_dir),
                    "retention_days": listing["retention_days"],
                    "file": "",
                    "date": str(date_str or ""),
                    "total_lines": 0,
                    "matched_lines": 0,
                    "truncated": False,
                    "levels": [],
                    "types": [],
                    "items": [],
                }
        path = self.resolve_file_path(target_name)
        lv_filter = _normalize_level(level) if str(level or "").strip() else ""
        type_filter = str(log_type or "").strip().lower()
        kw_filter = str(keyword or "").strip().lower()

        levels_seen: set[str] = set()
        types_seen: set[str] = set()
        matched: list[dict[str, Any]] = []
        total_lines = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fp:
                for idx, raw_line in enumerate(fp, start=1):
                    if not raw_line.strip():
                        continue
                    total_lines += 1
                    rec = _parse_log_line(raw_line, idx)
                    levels_seen.add(rec["level"])
                    types_seen.add(rec["type"])
                    if lv_filter and rec["level"] != lv_filter:
                        continue
                    if type_filter and rec["type"].lower() != type_filter:
                        continue
                    if kw_filter and kw_filter not in rec["raw"].lower():
                        continue
                    matched.append(rec)
        except OSError as exc:
            raise FileNotFoundError(f"无法读取日志文件: {target_name}") from exc

        matched_total = len(matched)
        truncated = matched_total > max_items
        sliced = matched[-max_items:]
        if str(order or "desc").lower() != "asc":
            sliced.reverse()
        return {
            "module": self.module,
            "log_dir": str(self.log_dir),
            "retention_days": listing["retention_days"],
            "file": path.name,
            "date": _extract_file_date(path.name),
            "total_lines": total_lines,
            "matched_lines": matched_total,
            "truncated": truncated,
            "levels": sorted(levels_seen),
            "types": sorted(types_seen),
            "items": sliced,
        }


def render_runtime_log_viewer_html(
    *,
    module_title: str,
    api_prefix: str,
    back_url: str = "/",
) -> str:
    """生成高密度、深浅双主题自洽、支持中/英/俄三语的运行日志文件查看器 HTML。"""
    title_esc = html.escape(str(module_title or "运行日志"))
    prefix_json = json.dumps(str(api_prefix).rstrip("/"))
    back_esc = html.escape(str(back_url or "/"))
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{title_esc}</title>
<style>
:root, [data-theme="dark"] {{
  color-scheme: dark;
  --bg-app: #0b1220;
  --bg-surface: #111a2e;
  --bg-subtle: #16223a;
  --bg-hover: rgba(56, 189, 248, 0.08);
  --bg-selected: rgba(56, 189, 248, 0.16);
  --border: rgba(148, 163, 184, 0.18);
  --text-primary: #f1f5f9;
  --text-secondary: #94a3b8;
  --accent: #38bdf8;
  --accent-text: #082f49;
  --ok: #34d399;
  --ok-soft: rgba(52, 211, 153, 0.14);
  --warn: #fbbf24;
  --warn-soft: rgba(251, 191, 36, 0.14);
  --danger: #f87171;
  --danger-soft: rgba(248, 113, 113, 0.15);
  --table-stripe: rgba(255, 255, 255, 0.02);
}}
[data-theme="light"] {{
  color-scheme: light;
  --bg-app: #f1f5f9;
  --bg-surface: #ffffff;
  --bg-subtle: #f8fafc;
  --bg-hover: rgba(2, 132, 199, 0.06);
  --bg-selected: rgba(2, 132, 199, 0.12);
  --border: #cbd5e1;
  --text-primary: #0f172a;
  --text-secondary: #475569;
  --accent: #0284c7;
  --accent-text: #ffffff;
  --ok: #059669;
  --ok-soft: rgba(5, 150, 105, 0.12);
  --warn: #b45309;
  --warn-soft: rgba(217, 119, 6, 0.12);
  --danger: #dc2626;
  --danger-soft: rgba(220, 38, 38, 0.11);
  --table-stripe: #f8fafc;
}}
* {{ box-sizing: border-box; scrollbar-width: thin; scrollbar-color: var(--border) transparent; }}
html, body {{ margin: 0; height: 100%; overflow: hidden; font-family: "Inter","PingFang SC","Microsoft YaHei","Segoe UI",Roboto,Arial,sans-serif; font-size: 13px; background: var(--bg-app); color: var(--text-primary); accent-color: var(--accent); }}
select option {{ background: var(--bg-surface); color: var(--text-primary); }}
.shell {{ display: flex; flex-direction: column; height: 100vh; min-height: 0; }}
.topbar {{ display: flex; align-items: center; gap: 8px; height: 40px; padding: 0 10px; background: var(--bg-surface); border-bottom: 1px solid var(--border); flex: 0 0 auto; overflow-x: auto; }}
.topbar h1 {{ margin: 0; font-size: 16px; font-weight: 600; white-space: nowrap; }}
.dir-badge {{ font-family: "JetBrains Mono",ui-monospace,monospace; font-size: 11px; color: var(--text-secondary); background: var(--bg-subtle); border: 1px solid var(--border); padding: 2px 6px; border-radius: 4px; max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.spacer {{ flex: 1 1 auto; }}
.ctrl {{ height: 26px; padding: 0 8px; font-size: 12px; color: var(--text-primary); background: var(--bg-subtle); border: 1px solid var(--border); border-radius: 4px; outline: none; }}
.ctrl:focus {{ border-color: var(--accent); }}
.btn {{ height: 26px; padding: 0 9px; font-size: 12px; font-weight: 500; color: var(--text-primary); background: var(--bg-subtle); border: 1px solid var(--border); border-radius: 4px; cursor: pointer; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px; text-decoration: none; }}
.btn:hover {{ background: var(--bg-hover); border-color: var(--accent); }}
.btn.primary {{ background: var(--accent); border-color: var(--accent); color: var(--accent-text); }}
.btn.danger {{ color: var(--danger); border-color: var(--danger); background: var(--danger-soft); }}
.retention-box {{ display: inline-flex; align-items: center; gap: 4px; font-size: 12px; color: var(--text-secondary); white-space: nowrap; }}
.retention-box input {{ width: 58px; text-align: right; font-variant-numeric: tabular-nums; }}
.main {{ display: flex; flex: 1 1 auto; min-height: 0; gap: 6px; padding: 6px; }}
.sidebar {{ width: 270px; flex: 0 0 270px; display: flex; flex-direction: column; min-height: 0; background: var(--bg-surface); border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }}
.panel-head {{ display: flex; align-items: center; justify-content: space-between; height: 32px; padding: 0 8px; background: var(--bg-subtle); border-bottom: 1px solid var(--border); font-size: 12px; font-weight: 600; flex: 0 0 auto; }}
.side-filters {{ display: flex; flex-direction: column; gap: 5px; padding: 6px; border-bottom: 1px solid var(--border); flex: 0 0 auto; }}
.side-row {{ display: flex; gap: 4px; }}
.side-row > * {{ min-width: 0; flex: 1 1 auto; }}
.file-list {{ flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 4px; display: flex; flex-direction: column; gap: 2px; }}
.file-item {{ text-align: left; width: 100%; border: 0; border-radius: 4px; padding: 6px 8px; background: transparent; color: var(--text-primary); cursor: pointer; display: flex; flex-direction: column; gap: 2px; }}
.file-item:hover {{ background: var(--bg-hover); }}
.file-item.selected {{ background: var(--bg-selected); box-shadow: inset 3px 0 0 var(--accent); }}
.file-name {{ font-family: "JetBrains Mono",ui-monospace,monospace; font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.file-meta {{ font-size: 11px; color: var(--text-secondary); display: flex; justify-content: space-between; font-variant-numeric: tabular-nums; }}
.content {{ flex: 1 1 auto; min-width: 0; min-height: 0; display: flex; flex-direction: column; background: var(--bg-surface); border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }}
.filterbar {{ display: flex; align-items: center; flex-wrap: wrap; gap: 6px; padding: 6px 8px; background: var(--bg-subtle); border-bottom: 1px solid var(--border); flex: 0 0 auto; }}
.filterbar .kw {{ flex: 1 1 180px; min-width: 140px; }}
.summary-pill {{ font-size: 11px; color: var(--text-secondary); font-variant-numeric: tabular-nums; white-space: nowrap; }}
.table-wrap {{ flex: 1 1 auto; min-height: 0; overflow: auto; }}
table {{ width: 100%; border-collapse: collapse; table-layout: fixed; font-family: "JetBrains Mono",ui-monospace,monospace; font-size: 12px; }}
thead th {{ position: sticky; top: 0; z-index: 2; background: var(--bg-subtle); color: var(--text-secondary); font-weight: 600; text-align: left; padding: 5px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; white-space: nowrap; }}
tbody td {{ padding: 4px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; line-height: 1.4; word-break: break-word; }}
tbody tr:nth-child(even) {{ background: var(--table-stripe); }}
tbody tr:hover {{ background: var(--bg-hover); }}
tbody tr.lv-ERROR {{ background: var(--danger-soft); }}
tbody tr.lv-WARNING {{ background: var(--warn-soft); }}
.badge {{ display: inline-block; padding: 1px 6px; border-radius: 3px; font-size: 11px; font-weight: 600; }}
.badge.ERROR {{ color: var(--danger); background: var(--danger-soft); }}
.badge.WARNING {{ color: var(--warn); background: var(--warn-soft); }}
.badge.INFO {{ color: var(--ok); background: var(--ok-soft); }}
.badge.DEBUG {{ color: var(--text-secondary); background: var(--bg-subtle); }}
.empty {{ text-align: center; color: var(--text-secondary); padding: 28px; }}
.modal-mask {{ position: fixed; inset: 0; background: rgba(2, 6, 23, 0.65); display: none; align-items: center; justify-content: center; z-index: 50; }}
.modal-mask.open {{ display: flex; }}
.modal {{ width: 360px; max-width: 92vw; background: var(--bg-surface); border: 1px solid var(--border); border-radius: 8px; padding: 14px; display: flex; flex-direction: column; gap: 12px; }}
.modal-title {{ font-size: 14px; font-weight: 600; }}
.modal-actions {{ display: flex; justify-content: flex-end; gap: 8px; }}
.toast {{ position: fixed; right: 14px; bottom: 14px; padding: 7px 12px; border-radius: 6px; background: var(--bg-surface); border: 1px solid var(--accent); color: var(--text-primary); font-size: 12px; display: none; z-index: 60; }}
.toast.show {{ display: block; }}
@media (max-width: 820px) {{
  .main {{ flex-direction: column; }}
  .sidebar {{ width: 100%; flex: 0 0 210px; }}
}}
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <h1>{title_esc}</h1>
    <span class="dir-badge" id="dirPath" title="">—</span>
    <div class="spacer"></div>
    <div class="retention-box">
      <span data-i18n="retention">保留</span>
      <input id="retentionInput" class="ctrl" type="number" min="1" max="3650" value="90" />
      <span data-i18n="days">天</span>
      <button id="saveRetentionBtn" class="btn" type="button" data-i18n="save">保存</button>
      <button id="cleanupBtn" class="btn danger" type="button" data-i18n="cleanup">清理</button>
    </div>
    <button id="themeBtn" class="btn" type="button" data-i18n="theme">主题</button>
    <select id="langSel" class="ctrl" aria-label="Language">
      <option value="zh-CN">中文</option>
      <option value="en-US">English</option>
      <option value="ru-RU">Русский</option>
    </select>
    <a class="btn" href="{back_esc}" data-i18n="back">返回</a>
  </header>

  <main class="main">
    <aside class="sidebar">
      <div class="panel-head">
        <span data-i18n="files">日志文件</span>
        <span class="summary-pill" id="fileCount">0</span>
      </div>
      <div class="side-filters">
        <div class="side-row">
          <select id="dateSel" class="ctrl" aria-label="Date"></select>
          <input id="datePicker" class="ctrl" type="date" aria-label="Calendar" />
        </div>
        <input id="nameFilter" class="ctrl" type="search" data-i18n-ph="namePh" placeholder="按名称过滤文件…" />
      </div>
      <div class="file-list" id="fileList"></div>
    </aside>

    <section class="content">
      <div class="filterbar">
        <select id="typeSel" class="ctrl" aria-label="Type"></select>
        <select id="levelSel" class="ctrl" aria-label="Level">
          <option value="" data-i18n="allLevels">全部级别</option>
          <option value="ERROR">ERROR</option>
          <option value="WARNING">WARNING</option>
          <option value="INFO">INFO</option>
          <option value="DEBUG">DEBUG</option>
        </select>
        <input id="kwInput" class="ctrl kw" type="search" data-i18n-ph="kwPh" placeholder="关键字过滤内容…" />
        <select id="limitSel" class="ctrl" aria-label="Limit">
          <option value="200">200</option>
          <option value="500" selected>500</option>
          <option value="1000">1000</option>
          <option value="2000">2000</option>
        </select>
        <button id="orderBtn" class="btn" type="button">↓</button>
        <label class="retention-box"><input id="autoRefresh" type="checkbox" /> <span data-i18n="auto">自动</span></label>
        <button id="refreshBtn" class="btn primary" type="button" data-i18n="refresh">刷新</button>
        <a id="downloadBtn" class="btn" href="#" target="_blank" data-i18n="download">下载</a>
        <span class="summary-pill" id="lineStat">—</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th style="width:54px">#</th>
              <th style="width:170px" data-i18n="colTime">时间</th>
              <th style="width:78px" data-i18n="colLevel">级别</th>
              <th style="width:110px" data-i18n="colType">类型</th>
              <th style="width:140px" data-i18n="colEvent">事件</th>
              <th data-i18n="colMsg">内容</th>
            </tr>
          </thead>
          <tbody id="logBody"></tbody>
        </table>
      </div>
    </section>
  </main>
</div>

<div class="modal-mask" id="cleanupModal" role="dialog" aria-modal="true">
  <div class="modal">
    <div class="modal-title" id="cleanupText"></div>
    <div class="modal-actions">
      <button id="cancelCleanupBtn" class="btn" type="button" data-i18n="cancel">取消</button>
      <button id="confirmCleanupBtn" class="btn danger" type="button" data-i18n="confirmCleanup">确认清理</button>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
(() => {{
  const API = {prefix_json};
  const I18N = {{
    "zh-CN": {{
      retention: "保留", days: "天", save: "保存", cleanup: "清理", theme: "主题", back: "返回",
      files: "日志文件", namePh: "按名称过滤文件…", allDates: "全部日期", allTypes: "全部类型",
      allLevels: "全部级别", kwPh: "关键字过滤内容…", auto: "自动", refresh: "刷新", download: "下载",
      colTime: "时间", colLevel: "级别", colType: "类型", colEvent: "事件", colMsg: "内容",
      empty: "—", cancel: "取消", confirmCleanup: "确认清理",
      cleanupAsk: "清理超过 {{days}} 天的过期 .log 文件？",
      saved: "已保存保留 {{days}} 天", cleaned: "已删除 {{n}} 个过期文件",
      invalidDays: "保留天数须为 1–3650 整数"
    }},
    "en-US": {{
      retention: "Retain", days: "d", save: "Save", cleanup: "Purge", theme: "Theme", back: "Back",
      files: "Log Files", namePh: "Filter file name…", allDates: "All Dates", allTypes: "All Types",
      allLevels: "All Levels", kwPh: "Filter keyword…", auto: "Auto", refresh: "Refresh", download: "Download",
      colTime: "Time", colLevel: "Level", colType: "Type", colEvent: "Event", colMsg: "Message",
      empty: "—", cancel: "Cancel", confirmCleanup: "Confirm Purge",
      cleanupAsk: "Delete .log files older than {{days}} days?",
      saved: "Retention saved: {{days}}d", cleaned: "Removed {{n}} expired files",
      invalidDays: "Retention must be 1–3650"
    }},
    "ru-RU": {{
      retention: "Хранить", days: "дн", save: "Сохр.", cleanup: "Очист.", theme: "Тема", back: "Назад",
      files: "Файлы логов", namePh: "Фильтр имени…", allDates: "Все даты", allTypes: "Все типы",
      allLevels: "Все уровни", kwPh: "Ключевое слово…", auto: "Авто", refresh: "Обновить", download: "Скачать",
      colTime: "Время", colLevel: "Уровень", colType: "Тип", colEvent: "Событие", colMsg: "Сообщение",
      empty: "—", cancel: "Отмена", confirmCleanup: "Удалить",
      cleanupAsk: "Удалить файлы .log старше {{days}} дн.?",
      saved: "Сохранено: {{days}} дн.", cleaned: "Удалено файлов: {{n}}",
      invalidDays: "Срок: 1–3650 дн."
    }}
  }};

  const $ = (id) => document.getElementById(id);
  const state = {{
    lang: localStorage.getItem("qinling_log_lang") || "zh-CN",
    theme: localStorage.getItem("qinling_log_theme") || "dark",
    file: "",
    order: "desc",
    timer: null,
  }};

  function t(k, vars) {{
    const dict = I18N[state.lang] || I18N["zh-CN"];
    let s = dict[k] || I18N["zh-CN"][k] || k;
    if (vars) Object.keys(vars).forEach((vk) => {{ s = s.replace("{{" + vk + "}}", String(vars[vk])); }});
    return s;
  }}

  function applyI18n() {{
    document.documentElement.lang = state.lang;
    document.querySelectorAll("[data-i18n]").forEach((el) => {{ el.textContent = t(el.dataset.i18n); }});
    document.querySelectorAll("[data-i18n-ph]").forEach((el) => {{ el.placeholder = t(el.dataset.i18nPh); }});
  }}

  function applyTheme() {{
    document.documentElement.dataset.theme = state.theme;
  }}

  function toast(msg) {{
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 2600);
  }}

  function esc(v) {{
    return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
  }}

  async function reqJson(url, opts) {{
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({{}}));
    if (!res.ok) throw new Error(data.error || data.detail || res.statusText);
    return data;
  }}

  async function loadFiles(keepSelection = true) {{
    const dateVal = $("datePicker").value || $("dateSel").value;
    const nameVal = $("nameFilter").value.trim();
    const qs = new URLSearchParams();
    if (dateVal) qs.set("date", dateVal);
    if (nameVal) qs.set("name", nameVal);
    const data = await reqJson(`${{API}}/files?${{qs.toString()}}`);
    $("dirPath").textContent = data.log_dir || "—";
    $("dirPath").title = data.log_dir || "";
    if (data.retention_days != null && document.activeElement !== $("retentionInput")) {{
      $("retentionInput").value = String(data.retention_days);
    }}
    const prevDate = $("dateSel").value;
    const dates = data.dates || [];
    $("dateSel").innerHTML = `<option value="">${{esc(t("allDates"))}}</option>` +
      dates.map((d) => `<option value="${{esc(d)}}">${{esc(d)}}</option>`).join("");
    if (dates.includes(prevDate)) $("dateSel").value = prevDate;

    const files = data.files || [];
    $("fileCount").textContent = `${{files.length}} / ${{data.total_files ?? files.length}}`;
    if (!keepSelection || !files.some((f) => f.name === state.file)) {{
      state.file = files.length ? files[0].name : "";
    }}
    const listEl = $("fileList");
    if (!files.length) {{
      listEl.innerHTML = `<div class="empty">${{esc(t("empty"))}}</div>`;
    }} else {{
      listEl.innerHTML = files.map((f) => `
        <button type="button" class="file-item ${{f.name === state.file ? "selected" : ""}}" data-file="${{esc(f.name)}}" title="${{esc(f.name)}}">
          <span class="file-name">${{esc(f.name)}}</span>
          <span class="file-meta"><span>${{esc(f.date || "—")}}</span><span>${{(Number(f.size || 0) / 1024).toFixed(1)}} KB</span></span>
        </button>
      `).join("");
      listEl.querySelectorAll(".file-item").forEach((btn) => {{
        btn.addEventListener("click", () => {{
          state.file = btn.dataset.file || "";
          listEl.querySelectorAll(".file-item").forEach((b) => b.classList.toggle("selected", b.dataset.file === state.file));
          loadLogs().catch((e) => toast(e.message));
        }});
      }});
    }}
    await loadLogs();
  }}

  async function loadLogs() {{
    const qs = new URLSearchParams();
    if (state.file) qs.set("file", state.file);
    const dateVal = $("datePicker").value || $("dateSel").value;
    if (dateVal) qs.set("date", dateVal);
    if ($("levelSel").value) qs.set("level", $("levelSel").value);
    if ($("typeSel").value) qs.set("type", $("typeSel").value);
    if ($("kwInput").value.trim()) qs.set("keyword", $("kwInput").value.trim());
    qs.set("limit", $("limitSel").value || "500");
    qs.set("order", state.order);
    const data = await reqJson(`${{API}}/read?${{qs.toString()}}`);

    const prevType = $("typeSel").value;
    const types = data.types || [];
    $("typeSel").innerHTML = `<option value="">${{esc(t("allTypes"))}}</option>` +
      types.map((tp) => `<option value="${{esc(tp)}}">${{esc(tp)}}</option>`).join("");
    if (types.includes(prevType)) $("typeSel").value = prevType;

    const dl = $("downloadBtn");
    if (data.file) {{
      dl.href = `${{API}}/download?file=${{encodeURIComponent(data.file)}}`;
      dl.style.pointerEvents = "";
      dl.style.opacity = "";
    }} else {{
      dl.href = "#";
      dl.style.pointerEvents = "none";
      dl.style.opacity = "0.5";
    }}

    const items = data.items || [];
    $("lineStat").textContent = `${{items.length}} / ${{data.matched_lines ?? items.length}} (${{data.total_lines ?? 0}})`;
    const body = $("logBody");
    if (!items.length) {{
      body.innerHTML = `<tr><td colspan="6" class="empty">${{esc(t("empty"))}}</td></tr>`;
      return;
    }}
    body.innerHTML = items.map((it) => `
      <tr class="lv-${{esc(it.level)}}">
        <td>${{esc(it.line_no)}}</td>
        <td>${{esc(it.timestamp || "—")}}</td>
        <td><span class="badge ${{esc(it.level)}}">${{esc(it.level)}}</span></td>
        <td>${{esc(it.type || "—")}}</td>
        <td>${{esc(it.event || "—")}}</td>
        <td>${{esc(it.message || it.raw)}}</td>
      </tr>
    `).join("");
  }}

  $("langSel").value = state.lang;
  applyTheme();
  applyI18n();

  $("langSel").addEventListener("change", () => {{
    state.lang = $("langSel").value;
    localStorage.setItem("qinling_log_lang", state.lang);
    applyI18n();
    loadFiles(true).catch(() => {{}});
  }});
  $("themeBtn").addEventListener("click", () => {{
    state.theme = state.theme === "dark" ? "light" : "dark";
    localStorage.setItem("qinling_log_theme", state.theme);
    applyTheme();
  }});
  $("dateSel").addEventListener("change", () => {{
    $("datePicker").value = $("dateSel").value;
    loadFiles(false).catch((e) => toast(e.message));
  }});
  $("datePicker").addEventListener("change", () => {{
    $("dateSel").value = $("datePicker").value;
    loadFiles(false).catch((e) => toast(e.message));
  }});
  let nameTimer = null;
  $("nameFilter").addEventListener("input", () => {{
    clearTimeout(nameTimer);
    nameTimer = setTimeout(() => loadFiles(false).catch((e) => toast(e.message)), 180);
  }});
  $("typeSel").addEventListener("change", () => loadLogs().catch((e) => toast(e.message)));
  $("levelSel").addEventListener("change", () => loadLogs().catch((e) => toast(e.message)));
  $("limitSel").addEventListener("change", () => loadLogs().catch((e) => toast(e.message)));
  let kwTimer = null;
  $("kwInput").addEventListener("input", () => {{
    clearTimeout(kwTimer);
    kwTimer = setTimeout(() => loadLogs().catch((e) => toast(e.message)), 200);
  }});
  $("orderBtn").addEventListener("click", () => {{
    state.order = state.order === "desc" ? "asc" : "desc";
    $("orderBtn").textContent = state.order === "desc" ? "↓" : "↑";
    loadLogs().catch((e) => toast(e.message));
  }});
  $("refreshBtn").addEventListener("click", () => loadFiles(true).catch((e) => toast(e.message)));
  $("autoRefresh").addEventListener("change", () => {{
    clearInterval(state.timer);
    if ($("autoRefresh").checked) {{
      state.timer = setInterval(() => loadFiles(true).catch(() => {{}}), 5000);
    }}
  }});
  $("saveRetentionBtn").addEventListener("click", async () => {{
    const days = Number($("retentionInput").value);
    if (!Number.isInteger(days) || days < 1 || days > 3650) {{
      toast(t("invalidDays"));
      return;
    }}
    try {{
      const res = await reqJson(`${{API}}/config`, {{
        method: "PUT",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ retention_days: days }}),
      }});
      $("retentionInput").value = String(res.retention_days ?? days);
      toast(t("saved", {{ days: res.retention_days ?? days }}));
    }} catch (e) {{
      toast(e.message);
    }}
  }});
  $("cleanupBtn").addEventListener("click", () => {{
    const days = Number($("retentionInput").value) || 90;
    $("cleanupText").textContent = t("cleanupAsk", {{ days }});
    $("cleanupModal").classList.add("open");
    $("cancelCleanupBtn").focus();
  }});
  $("cancelCleanupBtn").addEventListener("click", () => $("cleanupModal").classList.remove("open"));
  $("confirmCleanupBtn").addEventListener("click", async () => {{
    $("cleanupModal").classList.remove("open");
    try {{
      const res = await reqJson(`${{API}}/cleanup`, {{ method: "POST", body: "{{}}" }});
      toast(t("cleaned", {{ n: res.removed_files ?? 0 }}));
      loadFiles(true).catch(() => {{}});
    }} catch (e) {{
      toast(e.message);
    }}
  }});

  loadFiles(false).catch((e) => toast(e.message));
}})();
</script>
</body>
</html>"""


_GLOBAL_LOCK = threading.Lock()
_GLOBAL_LOGGER: DailyRuntimeLogger | None = None


def configure_runtime_logger(log_dir: str | Path, *, module: str = "statics", env_prefix: str = "STATICS") -> DailyRuntimeLogger:
    """初始化并注册全局按天运行日志文件写入器（默认保留 90 天）。"""
    global _GLOBAL_LOGGER
    with _GLOBAL_LOCK:
        _GLOBAL_LOGGER = DailyRuntimeLogger(log_dir, module=module, env_prefix=env_prefix)
        return _GLOBAL_LOGGER


def get_runtime_logger() -> DailyRuntimeLogger | None:
    """获取当前进程已注册的运行日志文件写入器。"""
    return _GLOBAL_LOGGER
