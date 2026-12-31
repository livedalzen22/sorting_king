import os
import re
import shutil
import threading
import time
import unicodedata
from collections import deque

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.text import Text
    HAS_RICH = True
except ImportError:
    HAS_RICH = False

import config_loader as cfg_mod
from meter import fmt_duration, fmt_hms, fmt_size_mb, write_log

state_lock = threading.RLock()

_SEC_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)s\b")
_HMS_RE = re.compile(r"(\d+):(\d{2}):(\d{2})(?:\.\d+)?")
_RATE_RANGE_RE = re.compile(r"速率\s+([0-9.]+)\s*~\s*([0-9.]+)(?:\s*MB/s)?")
_TOTAL_TIME_RE = re.compile(r"(?:總耗時|查詢總耗時|複製總耗時)\s+([0-9:.]+s?)")


def _display_width(text: str) -> int:
    w = 0
    for ch in text:
        if unicodedata.east_asian_width(ch) in ("F", "W"):
            w += 2
        else:
            w += 1
    return w


def _pad_label(label: str, target_width: int) -> str:
    pad = max(0, target_width - _display_width(label))
    return label + (" " * pad)


def _format_kv_rows(rows: list[tuple[str, str]]) -> list[str]:
    max_w = max((_display_width(lbl) for lbl, _ in rows), default=0) + 1
    return [f"{_pad_label(lbl, max_w)}: {val}" for lbl, val in rows]


def _parse_hms_to_sec(val: str):
    if not val:
        return None
    s = val.strip()
    if s.endswith("s"):
        try:
            return float(s[:-1])
        except ValueError:
            return None
    m = _HMS_RE.search(s)
    if not m:
        return None
    h, mi, sec = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return float(h * 3600 + mi * 60 + sec)


def _fmt_sec_to_hms(sec: float) -> str:
    return fmt_hms(max(0.0, float(sec)))


def _normalize_durations_to_sec_hms(text: str) -> str:
    if not text:
        return text
    txt = _HMS_RE.sub(
        lambda m: _fmt_sec_to_hms(
            int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + (0.5 if ".8" in m.group(0) else 0.0)
        ),
        text,
    )
    txt = re.sub(
        r"((?:查詢總耗時|查詢耗時|複製總耗時|複製耗時|總耗時)\s+)(\d+(?:\.\d+)?)s\b",
        lambda m: f"{m.group(1)}{_fmt_sec_to_hms(float(m.group(2)))}",
        txt,
    )
    return txt


def _split_parts(status_text: str) -> list:
    txt = _normalize_durations_to_sec_hms((status_text or "").strip())
    if not txt:
        return ["(無狀態)"]
    return [p.strip() for p in txt.split("|") if p.strip()]


def _normalize_rg_copy_part(part: str) -> str:
    p = part.strip()
    if p.startswith("複製 "):
        p = "已複製 " + p[3:]
    p = p.replace("均 ", "均速 ").replace("複製總計 ", "複製總耗時 ").replace("複製耗時 ", "複製總耗時 ")
    m = _RATE_RANGE_RE.search(p)
    if m:
        p = _RATE_RANGE_RE.sub(f"速率 {m.group(1)}~{m.group(2)} MB/s", p)
    return p


def _extract_total_sec(parts: list, prefix: str):
    total = 0.0
    found = False
    for p in parts:
        if prefix and not p.startswith(prefix):
            continue
        m = _TOTAL_TIME_RE.search(p)
        if m:
            sec = _parse_hms_to_sec(m.group(1))
            if sec is not None:
                total += sec
                found = True
    return total if found else None


def _format_rg_rows(status_text: str) -> list[tuple[str, str]]:
    parts = _split_parts(status_text)
    if len(parts) <= 1:
        return [
            ("RG 狀態", parts[0]),
            ("RG 查詢", "-"),
            ("RG 複製", "-"),
        ]

    state_part = parts[0]
    query_parts = []
    copy_parts = []

    for p in parts[1:]:
        if p.startswith(("查詢耗時", "查詢總耗時")):
            query_parts.append(p.replace("查詢耗時", "查詢總耗時"))
        elif p.startswith(("命中", "查速")):
            query_parts.append(p)
        elif p.startswith(("複製", "已複製", "均", "均速", "複製總計", "複製耗時", "複製總耗時")):
            copy_parts.append(_normalize_rg_copy_part(p))
        else:
            query_parts.append(p)

    if "總耗時" not in state_part:
        q_sec = _extract_total_sec(query_parts, "查詢總耗時")
        c_sec = _extract_total_sec(copy_parts, "複製總耗時")
        if q_sec is not None and c_sec is not None:
            state_part = f"{state_part} | 總耗時 {_fmt_sec_to_hms(q_sec + c_sec)}"
        elif q_sec is not None:
            state_part = f"{state_part} | 總耗時 {_fmt_sec_to_hms(q_sec)}"
        elif c_sec is not None:
            state_part = f"{state_part} | 總耗時 {_fmt_sec_to_hms(c_sec)}"

    return [
        ("RG 狀態", state_part),
        ("RG 查詢", " | ".join(query_parts) if query_parts else "-"),
        ("RG 複製", " | ".join(copy_parts) if copy_parts else "-"),
    ]


def _format_stream_rows(status_text: str, current_file_elapsed_sec=None) -> list[tuple[str, str]]:
    parts = _split_parts(status_text)
    if len(parts) <= 1:
        state_part = parts[0]
        if current_file_elapsed_sec is not None and state_part.startswith("RUNNING"):
            hms = _fmt_sec_to_hms(current_file_elapsed_sec)
            if "目前檔案已進行" in state_part:
                state_part = re.sub(r"(?:目前檔案已進行\s*)?[0-9:]+", hms, state_part)
            else:
                state_part = f"RUNNING ({hms})"
        return [
            ("串流 狀態", state_part),
            ("串流 查詢", "-"),
            ("串流 複製", "-"),
        ]

    state_part = parts[0]
    if current_file_elapsed_sec is not None and "RUNNING" in state_part:
        hms = _fmt_sec_to_hms(current_file_elapsed_sec)
        if "目前檔案已進行" in state_part:
            state_part = re.sub(r"(?:目前檔案已進行\s*)?[0-9:]+", hms, state_part)
        else:
            state_part = state_part.replace("RUNNING", f"RUNNING ({hms})", 1)

    query_parts = []
    copy_parts = []
    explicit_total_part = None

    for p in parts[1:]:
        if p.startswith("總耗時 "):
            explicit_total_part = p
        elif p.startswith(("查速", "查詢總耗時", "查詢耗時", "其他/掛載")):
            query_parts.append(p.replace("查詢耗時", "查詢總耗時"))
        elif p.startswith(("✅", "已複製", "複速", "錯誤", "複製耗時", "複製總耗時")):
            cleaned = p.replace("✅", "已複製 ").strip()
            cleaned = re.sub(r"^已複製\s+", "已複製 ", cleaned)
            cleaned = cleaned.replace("複製耗時", "複製總耗時")
            copy_parts.append(cleaned)
        elif p.startswith("累計"):
            if any(x.startswith("複速") for x in copy_parts):
                copy_parts.append(p)
            else:
                query_parts.append(p)
        else:
            state_part = f"{state_part} | {p}"

    if explicit_total_part:
        state_part = f"{state_part} | {explicit_total_part}"
    elif "總耗時" not in state_part:
        q_sec = _extract_total_sec(query_parts, "查詢總耗時")
        c_sec = _extract_total_sec(copy_parts, "複製總耗時")
        if q_sec is not None and c_sec is not None:
            state_part = f"{state_part} | 總耗時 {_fmt_sec_to_hms(q_sec + c_sec)}"

    return [
        ("串流 狀態", state_part),
        ("串流 查詢", " | ".join(query_parts) if query_parts else "-"),
        ("串流 複製", " | ".join(copy_parts) if copy_parts else "-"),
    ]


def _format_rg_lines(status_text: str) -> list:
    return _format_kv_rows(_format_rg_rows(status_text))


def _format_stream_lines(status_text: str, current_file_elapsed_sec=None) -> list:
    return _format_kv_rows(_format_stream_rows(status_text, current_file_elapsed_sec))


def _format_tail(size_bytes=None, elapsed_sec=None) -> str:
    parts = []
    if size_bytes is not None:
        try:
            parts.append(fmt_size_mb(int(size_bytes)))
        except (TypeError, ValueError):
            parts.append(str(size_bytes))
    if elapsed_sec is not None:
        try:
            parts.append(fmt_duration(float(elapsed_sec)))
        except (TypeError, ValueError):
            parts.append(str(elapsed_sec))
    return f" | {' | '.join(parts)}" if parts else ""


class StatusPanel:
    def __init__(
        self,
        source_folder,
        dest_folder,
        mode,
        now_str,
        total_files,
        candidate_files,
        min_refresh_sec=None,
        max_log_lines=None,
        use_live=None,
    ):
        self.state = {
            "source": source_folder,
            "dest": dest_folder,
            "mode": mode,
            "now_str": now_str,
            "total_files": total_files,
            "candidate_files": candidate_files,
            "rg_status": "WAITING | 尚未開始",
            "stream_status": "WAITING | 尚未開始",
            "diff_status": "WAITING | 尚未對帳",
            "current_file_elapsed_sec": None,
            "current_file_start_ts": None,
            "current_file_active": False,
        }
        self._live = None
        self._console = Console() if HAS_RICH else None
        self._refresh_lock = threading.Lock()
        self._last_refresh = 0.0
        self._last_plain_print = 0.0
        self._min_refresh_sec = max(
            0.1,
            cfg_mod.PANEL_MIN_REFRESH_SEC if min_refresh_sec is None else min_refresh_sec,
        )
        self._max_log_lines = int(cfg_mod.MAX_LIVE_LOG_LINES if max_log_lines is None else max_log_lines)
        self._recent_logs = deque(maxlen=max(1, self._max_log_lines))
        self._ticker_stop = threading.Event()
        self._ticker_thread = None

        env_disable = os.environ.get("SORTING_KING_NO_LIVE", "").strip().lower() in ("1", "true", "yes")
        if use_live is None:
            self._use_live = HAS_RICH and (not env_disable)
        else:
            self._use_live = HAS_RICH and bool(use_live)

    def set_current_file_elapsed(self, elapsed_sec, force=False, active=False):
        with state_lock:
            self.state["current_file_elapsed_sec"] = elapsed_sec
            if active:
                if (
                    (not self.state["current_file_active"])
                    or self.state["current_file_start_ts"] is None
                    or float(elapsed_sec or 0.0) == 0.0
                ):
                    self.state["current_file_start_ts"] = time.perf_counter() - float(elapsed_sec or 0.0)
                self.state["current_file_active"] = True
            else:
                self.state["current_file_start_ts"] = None
                self.state["current_file_active"] = False
        if self._use_live and self._live is not None:
            self._flush_locked(force=force)

    def _effective_file_elapsed(self, s: dict):
        if s.get("current_file_active") and s.get("current_file_start_ts") is not None:
            return max(0.0, time.perf_counter() - float(s["current_file_start_ts"]))
        return s.get("current_file_elapsed_sec")

    def _visible_log_slice(self, logs: list, panel_content_lines: int) -> list:
        if not logs:
            return []
        term_h = 0
        if self._console is not None:
            try:
                term_h = int(self._console.size.height)
            except Exception:
                term_h = 0
        if term_h <= 0:
            term_h = shutil.get_terminal_size(fallback=(120, 36)).lines

        avail = max(3, term_h - (panel_content_lines + 2))
        limit = min(self._max_log_lines, avail)
        return logs[-limit:]

    def _build_renderable(self):
        with state_lock:
            s, logs = dict(self.state), list(self._recent_logs)
        cur_file_elapsed = self._effective_file_elapsed(s)
        dest_display = s["dest"] if s["dest"] else "無 (僅搜尋不複製)"

        rows = [
            ("輸出位置", dest_display),
            ("來源位置", s["source"]),
            ("執行模式", f"{s['mode']} (lite={cfg_mod.LITE_MODE}) | {s['now_str']} | {s['candidate_files']:,} / {s['total_files']:,} 檔"),
            ("log_prefix", repr(cfg_mod.log_prefix)),
            ("match_any", repr(cfg_mod.match_any)),
            ("match_all", repr(cfg_mod.match_all)),
            ("start_time", repr(cfg_mod.start_time)),
            ("end_time", repr(cfg_mod.end_time)),
            ("filename_must", repr(cfg_mod.filename_must)),
            ("filename_any", repr(cfg_mod.filename_any)),
            ("filename_blacklist", repr(cfg_mod.filename_blacklist)),
            ("對帳狀態", s["diff_status"]),
        ]
        rows.extend(_format_rg_rows(s["rg_status"]))
        rows.extend(_format_stream_rows(s["stream_status"], cur_file_elapsed))
        lines = _format_kv_rows(rows)

        visible_logs = self._visible_log_slice(logs, len(lines))
        log_text = "\n".join(visible_logs) if visible_logs else "(等待輸出...)"
        return Group(
            Panel(Text("\n".join(lines), overflow="fold", no_wrap=False), title="Pinned Status", expand=True),
            Text(log_text, overflow="ellipsis", no_wrap=True),
        )

    def _flush_locked(self, force=False):
        if not (self._use_live and self._live is not None):
            return
        with self._refresh_lock:
            now = time.perf_counter()
            if not force and (now - self._last_refresh < self._min_refresh_sec):
                return
            self._last_refresh = now
            self._live.update(self._build_renderable(), refresh=True)

    def _ticker_loop(self):
        while not self._ticker_stop.wait(1.0):
            with state_lock:
                is_active = bool(self.state.get("current_file_active"))
            if is_active and self._use_live and self._live is not None:
                self._flush_locked(force=True)

    def __enter__(self):
        if self._use_live:
            self._live = Live(
                self._build_renderable(),
                console=self._console,
                auto_refresh=False,
                transient=False,
                refresh_per_second=10,
            )
            self._live.__enter__()
            self._last_refresh = time.perf_counter()
            self._ticker_stop.clear()
            self._ticker_thread = threading.Thread(target=self._ticker_loop, daemon=True)
            self._ticker_thread.start()
        return self

    def log_hit(self, msg: str, log_file=None, also_print: bool = True, size_bytes=None, elapsed_sec=None):
        clean_msg = msg.replace("\r", " ").replace("\n", " ")
        if log_file is not None:
            write_log(log_file, clean_msg)
        if not also_print:
            return
        panel_msg = clean_msg + _format_tail(size_bytes=size_bytes, elapsed_sec=elapsed_sec)
        with state_lock:
            self._recent_logs.append(panel_msg)
        if self._use_live and self._live is not None:
            self._flush_locked(force=True)
        else:
            print(panel_msg, flush=True)

    def log_panel_only(self, msg: str, size_bytes=None, elapsed_sec=None):
        self.log_hit(msg, log_file=None, also_print=True, size_bytes=size_bytes, elapsed_sec=elapsed_sec)

    def update(self, rg_status=None, stream_status=None, diff_status=None, force=False):
        with state_lock:
            if rg_status is not None:
                self.state["rg_status"] = rg_status
            if stream_status is not None:
                self.state["stream_status"] = stream_status
            if diff_status is not None:
                self.state["diff_status"] = diff_status
        if self._use_live and self._live is not None:
            self._flush_locked(force=force)
        else:
            now = time.perf_counter()
            if force or (now - self._last_plain_print >= 5.0):
                self._last_plain_print = now
                with state_lock:
                    cur_file_elapsed = self._effective_file_elapsed(self.state)
                    rg_s = " / ".join(_format_rg_lines(self.state["rg_status"]))
                    st_s = " / ".join(
                        _format_stream_lines(self.state["stream_status"], cur_file_elapsed)
                    )
                    print(
                        f"[STATUS] RG: {rg_s} || "
                        f"STREAM: {st_s} || "
                        f"DIFF: {self.state['diff_status']}",
                        flush=True,
                    )

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._ticker_stop.set()
        if self._ticker_thread is not None:
            self._ticker_thread.join(timeout=1.5)
        if self._use_live and self._live is not None:
            self._flush_locked(force=True)
            self._live.__exit__(exc_type, exc_val, exc_tb)