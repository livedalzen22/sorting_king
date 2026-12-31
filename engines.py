import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import config_loader as cfg_mod
from meter import TransferMeter, fmt_hms

_LINE_REGEX_PREFIX = "re:"

_active_rg_lock = threading.Lock()
_active_rg_proc = None

_TS_PATTERNS = (
    re.compile(r"\[(\d{4}_\d{2}_\d{2} \d{2}_\d{2}_\d{2})\]"),
    re.compile(r"(\d{4}_\d{2}_\d{2} \d{2}_\d{2}_\d{2})"),
)


def kill_active_rg_proc(timeout: float = 3.0) -> bool:
    global _active_rg_proc
    with _active_rg_lock:
        proc = _active_rg_proc
        if proc is None or proc.poll() is not None:
            _active_rg_proc = None
            return False
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        return False
    finally:
        with _active_rg_lock:
            if _active_rg_proc is proc:
                _active_rg_proc = None
    return True


def _parse_cfg_timestamp(raw):
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%Y_%m_%d %H_%M_%S", "%Y-%m-%d %H:%M:%S", "%Y%m%d_%H%M%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _extract_file_timestamp(file_path: Path):
    name = file_path.name
    for pat in _TS_PATTERNS:
        m = pat.search(name)
        if m:
            dt = _parse_cfg_timestamp(m.group(1))
            if dt is not None:
                return dt
    try:
        return datetime.fromtimestamp(file_path.stat().st_mtime)
    except OSError:
        return None


def _emit_scan_tick(on_tick, total_found: int, cand_found: int):
    if on_tick is None:
        return
    try:
        on_tick(total_found, cand_found)
    except TypeError:
        try:
            on_tick(total_found)
        except Exception:
            pass


def scan_candidates(
    source_folder: str,
    start_ts=None,
    end_ts=None,
    filename_must=None,
    filename_any=None,
    filename_blacklist=None,
    on_tick=None,
):
    root = Path(source_folder)
    if not root.exists():
        return [], []

    must_list = list(filename_must if filename_must is not None else (getattr(cfg_mod, "filename_must", []) or []))
    any_list = list(filename_any if filename_any is not None else (getattr(cfg_mod, "filename_any", []) or []))
    blacklist = list(
        filename_blacklist if filename_blacklist is not None else (getattr(cfg_mod, "filename_blacklist", []) or [])
    )

    start_dt = _parse_cfg_timestamp(start_ts) if start_ts is not None else _parse_cfg_timestamp(getattr(cfg_mod, "start_time", ""))
    end_dt = _parse_cfg_timestamp(end_ts) if end_ts is not None else _parse_cfg_timestamp(getattr(cfg_mod, "end_time", ""))

    all_found: list[str] = []
    candidates: list[str] = []
    last_tick = time.perf_counter()

    for dirpath, _, filenames in os.walk(root):
        for fname in filenames:
            full_path = os.path.normpath(os.path.join(dirpath, fname))
            all_found.append(full_path)

            passed = True
            if blacklist and any(b in fname for b in blacklist):
                passed = False
            elif must_list and not all(m in fname for m in must_list):
                passed = False
            elif any_list and not any(a in fname for a in any_list):
                passed = False
            elif start_dt is not None or end_dt is not None:
                ts = _extract_file_timestamp(Path(full_path))
                if ts is not None:
                    if start_dt is not None and ts < start_dt:
                        passed = False
                    elif end_dt is not None and ts > end_dt:
                        passed = False

            if passed:
                candidates.append(full_path)

            if on_tick is not None:
                now = time.perf_counter()
                if now - last_tick >= 0.25:
                    last_tick = now
                    _emit_scan_tick(on_tick, len(all_found), len(candidates))

    all_found.sort()
    candidates.sort()
    _emit_scan_tick(on_tick, len(all_found), len(candidates))
    return all_found, candidates


def _is_line_regex_pattern(pattern: str) -> bool:
    s = (pattern or "").strip()
    return s.startswith(_LINE_REGEX_PREFIX) or (".*" in s)


def _compile_line_regex(pattern: str) -> re.Pattern:
    s = (pattern or "").strip()
    if s.startswith(_LINE_REGEX_PREFIX):
        expr = s[len(_LINE_REGEX_PREFIX) :].strip()
    else:
        expr = re.sub(r"(?<!\\)\.\*", r"[^\\r\\n]*", s)
    return re.compile(expr, re.IGNORECASE)


def _split_match_all_patterns(match_all=None) -> tuple[list[str], list[re.Pattern]]:
    raw_list = list(match_all if match_all is not None else (getattr(cfg_mod, "match_all", []) or []))
    plain_patterns: list[str] = []
    line_regexes: list[re.Pattern] = []
    for pat in raw_list:
        if not pat:
            continue
        s = str(pat).strip()
        if _is_line_regex_pattern(s):
            line_regexes.append(_compile_line_regex(s))
        else:
            plain_patterns.append(s)
    return plain_patterns, line_regexes


def _meter_snapshot(meter: TransferMeter) -> tuple[int, int, float, float]:
    if meter is None:
        return 0, 0, 0.0, 0.0
    snap = meter.snapshot()
    if isinstance(snap, dict):
        bytes_done = int(float(snap.get("total_mb", 0.0)) * 1024 * 1024)
        files_done = int(snap.get("files_done", 0))
        elapsed = float(snap.get("elapsed", 0.0))
        rate_mb_s = float(snap.get("rate_mb_s", 0.0))
        return bytes_done, files_done, elapsed, rate_mb_s
    bytes_done, files_done, elapsed, rate_mb_s = snap
    return int(bytes_done), int(files_done), float(elapsed), float(rate_mb_s)


def _format_eta_segment(
    done_count: int,
    total_count: int,
    elapsed_sec: float,
    recent_durations: deque | None = None,
    active_file_elapsed_sec: float = 0.0,
    min_samples: int = 5,
) -> str:
    if total_count <= 0 or done_count >= total_count:
        return ""
    remain_files = total_count - done_count

    if recent_durations and len(recent_durations) >= min_samples:
        win_sec = sum(recent_durations)
        win_count = len(recent_durations)
        if win_sec > 0:
            avg_sec_per_file = win_sec / win_count
            extra_sec = max(0.0, active_file_elapsed_sec - avg_sec_per_file)
            eta_sec = avg_sec_per_file * remain_files + extra_sec
            finish_clock = (datetime.now() + timedelta(seconds=eta_sec)).strftime("%H:%M")
            return f" | 剩餘 {fmt_hms(eta_sec)} (約 {finish_clock} 完成)"

    if done_count >= min_samples and elapsed_sec >= 2.0:
        avg_sec_per_file = elapsed_sec / done_count
        extra_sec = max(0.0, active_file_elapsed_sec - avg_sec_per_file)
        eta_sec = avg_sec_per_file * remain_files + extra_sec
        finish_clock = (datetime.now() + timedelta(seconds=eta_sec)).strftime("%H:%M")
        return f" | 剩餘 {fmt_hms(eta_sec)} (約 {finish_clock} 完成)"

    return " | 剩餘 計算中..."


def _build_rg_status(
    state_label: str,
    detail: str,
    hit_count: int,
    query_elapsed_sec: float,
    copied_count: int,
    copy_meter: TransferMeter,
    copy_elapsed_sec: float,
    dest_folder: str,
    copy_done_idx: int = 0,
    copy_total: int = 0,
    recent_copy_durations: deque | None = None,
) -> str:
    q_hms = fmt_hms(query_elapsed_sec)
    c_hms = fmt_hms(copy_elapsed_sec)
    total_hms = fmt_hms(query_elapsed_sec + copy_elapsed_sec)

    eta_seg = ""
    if state_label == "RUNNING" and copy_total > 0:
        eta_seg = _format_eta_segment(
            copy_done_idx,
            copy_total,
            copy_elapsed_sec,
            recent_durations=recent_copy_durations,
            min_samples=3,
        )

    copy_label = f"已複製 {copied_count:,}" if dest_folder else f"命中 {hit_count:,} (僅搜尋)"
    stats = copy_meter.stats_mb_s() if copy_meter is not None else None
    if stats:
        if isinstance(stats, dict):
            avg_mb_s = float(stats.get("avg", 0.0))
            min_mb_s = float(stats.get("min", 0.0))
            max_mb_s = float(stats.get("max", 0.0))
        else:
            min_mb_s, max_mb_s, avg_mb_s = stats
        copy_seg = (
            f"{copy_label} | 均速 {avg_mb_s:.2f} MB/s "
            f"(速率 {min_mb_s:.2f}~{max_mb_s:.2f} MB/s) | 複製總耗時 {c_hms}"
        )
    else:
        copy_seg = f"{copy_label} | 複製總耗時 {c_hms}"

    return (
        f"{state_label} | {detail}{eta_seg} | 總耗時 {total_hms} | "
        f"命中 {hit_count:,} | 查詢總耗時 {q_hms} | {copy_seg}"
    )


def _build_stream_status(
    state_label: str,
    detail: str,
    scan_meter: TransferMeter,
    copy_meter: TransferMeter,
    copied_count: int,
    error_count: int,
    query_elapsed_sec: float,
    copy_elapsed_sec: float,
    wall_elapsed_sec: float,
    dest_folder: str,
    done_count: int = 0,
    total_count: int = 0,
    recent_durations: deque | None = None,
    active_file_elapsed_sec: float = 0.0,
    meta_elapsed_sec: float = 0.0,
) -> str:
    scan_bytes, _, _, scan_rate = _meter_snapshot(scan_meter)
    copy_bytes, _, _, copy_rate = _meter_snapshot(copy_meter)
    scan_total_mb = scan_bytes / (1024 * 1024)
    copy_total_mb = copy_bytes / (1024 * 1024)

    eff_wall = wall_elapsed_sec if wall_elapsed_sec > 0 else (query_elapsed_sec + copy_elapsed_sec)
    q_hms = fmt_hms(query_elapsed_sec)
    c_hms = fmt_hms(copy_elapsed_sec)
    total_hms = fmt_hms(eff_wall)
    copy_label = f"已複製 {copied_count:,}" if dest_folder else "未複製 (僅搜尋)"

    other_sec = max(0.0, eff_wall - query_elapsed_sec - copy_elapsed_sec - meta_elapsed_sec)
    other_hms = fmt_hms(other_sec)
    meta_hms = fmt_hms(meta_elapsed_sec)

    eta_seg = (
        _format_eta_segment(
            done_count,
            total_count,
            eff_wall,
            recent_durations=recent_durations,
            active_file_elapsed_sec=active_file_elapsed_sec,
            min_samples=5,
        )
        if state_label == "RUNNING"
        else ""
    )

    return (
        f"{state_label} | {detail}{eta_seg} | 總耗時 {total_hms} | "
        f"查速 {scan_rate:.2f} MB/s | 累計 {scan_total_mb:,.1f} MB | 查詢總耗時 {q_hms} | "
        f"其他/掛載 {other_hms} (meta {meta_hms}) | "
        f"{copy_label} | 複速 {copy_rate:.2f} MB/s | 累計 {copy_total_mb:,.1f} MB | "
        f"錯誤 {error_count} | 複製總耗時 {c_hms}"
    )


def _copy_file_with_meter(src: Path, dst: Path, meter: TransferMeter, on_progress=None):
    dst.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    last_tick = t0
    copied_bytes = 0
    chunk_size = int(getattr(cfg_mod, "READ_CHUNK_SIZE", 0) or getattr(cfg_mod, "COPY_CHUNK_BYTES", 1024 * 1024))
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        while True:
            buf = fsrc.read(chunk_size)
            if not buf:
                break
            fdst.write(buf)
            n = len(buf)
            copied_bytes += n
            if meter is not None:
                meter.add_bytes(n, count_file=False)
            if on_progress is not None:
                now = time.perf_counter()
                if now - last_tick >= 1.0:
                    last_tick = now
                    on_progress(now - t0)
    elapsed = time.perf_counter() - t0
    if meter is not None and copied_bytes > 0 and elapsed > 0:
        meter.record_sample(copied_bytes, elapsed)
        meter.add_bytes(0, count_file=True)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    return copied_bytes, elapsed


def _build_rg_command(rg_bin: str, source_folder: str, candidate_list: list[Path], match_any=None, match_all=None) -> list[str]:
    plain_all, line_regexes = _split_match_all_patterns(match_all)
    raw_any = match_any if match_any is not None else (getattr(cfg_mod, "match_any", []) or [])
    any_patterns = [str(p).strip() for p in raw_any if str(p).strip()]

    cmd = [rg_bin, "--files-with-matches", "--no-messages", "-i"]

    all_clauses: list[str] = []
    for p in plain_all:
        all_clauses.append(f"(?=.*{re.escape(p)})")
    for rx in line_regexes:
        all_clauses.append(f"(?=.*{rx.pattern})")

    if all_clauses and any_patterns:
        any_expr = "|".join(re.escape(p) for p in any_patterns)
        combined = f"^{''.join(all_clauses)}.*(?:{any_expr})"
        cmd.extend(["--pcre2", "-e", combined])
    elif all_clauses:
        combined = f"^{''.join(all_clauses)}.*"
        cmd.extend(["--pcre2", "-e", combined])
    elif any_patterns:
        for p in any_patterns:
            cmd.extend(["-F", "-e", p])
    else:
        prefix = (getattr(cfg_mod, "log_prefix", "") or "").strip()
        if prefix:
            cmd.extend(["-F", "-e", prefix])

    est_cmd_len = sum(len(str(p)) + 3 for p in candidate_list)
    if candidate_list and est_cmd_len < 28000:
        cmd.extend([str(p) for p in candidate_list])
    else:
        cmd.append(source_folder)
    return cmd


def run_rg_step(
    candidates,
    source_folder: str,
    dest_folder: str,
    match_any=None,
    match_all=None,
    log_file=None,
    rg_bin: str = "rg",
    panel=None,
):
    global _active_rg_proc
    candidate_list = [Path(p) for p in candidates]
    candidate_norm_set = {os.path.normpath(str(p)) for p in candidate_list}
    total_cand = len(candidate_list)
    rg_start = time.perf_counter()
    query_elapsed_sec = 0.0
    copy_elapsed_sec = 0.0
    copy_meter = TransferMeter()
    recent_copy_durations: deque[float] = deque(maxlen=200)
    hit_paths: list[Path] = []
    copied_count = 0

    if panel is not None:
        panel.update(
            rg_status=_build_rg_status(
                "RUNNING",
                f"正在呼叫 rg 掃描 ({total_cand:,} 候選，搜尋期間無單檔進度)",
                0,
                0.0,
                0,
                copy_meter,
                0.0,
                dest_folder,
            ),
            force=True,
        )

    cmd = _build_rg_command(rg_bin, source_folder, candidate_list, match_any=match_any, match_all=match_all)

    q_start = time.perf_counter()
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with _active_rg_lock:
            _active_rg_proc = proc
        try:
            stdout, _ = proc.communicate()
        finally:
            with _active_rg_lock:
                if _active_rg_proc is proc:
                    _active_rg_proc = None
        for line in stdout.splitlines():
            p = line.strip()
            if p:
                norm_hit = os.path.normpath(p)
                if not candidate_norm_set or norm_hit in candidate_norm_set:
                    hit_paths.append(Path(norm_hit))
    except (FileNotFoundError, OSError):
        hit_paths = []
    query_elapsed_sec = time.perf_counter() - q_start

    src_root = Path(source_folder)
    dst_root = Path(dest_folder) if dest_folder else None
    matched_norm = set()

    for idx, hit_path in enumerate(hit_paths, start=1):
        f_start = time.perf_counter()
        try:
            hit_stat = hit_path.stat()
        except OSError:
            continue
        size_bytes = hit_stat.st_size
        copied = False
        norm_p = os.path.normpath(str(hit_path))
        matched_norm.add(norm_p)
        if dst_root is not None:
            try:
                rel = hit_path.relative_to(src_root)
            except ValueError:
                rel = Path(hit_path.name)
            _, c_sec = _copy_file_with_meter(hit_path, dst_root / rel, copy_meter)
            copy_elapsed_sec += c_sec
            recent_copy_durations.append(c_sec)
            copied_count += 1
            copied = True

        f_elapsed = time.perf_counter() - f_start
        if panel is not None:
            if log_file is not None:
                panel.log_hit(f"[RG][HIT] {hit_path.name}", log_file=log_file, also_print=False)
            panel.log_panel_only(
                f"{'✅ [RG][COPY]' if copied else '⏭️ [RG][HIT]'} {hit_path.name}",
                size_bytes=size_bytes,
                elapsed_sec=f_elapsed,
            )
            if idx % 25 == 0 or idx == len(hit_paths):
                pct = (idx / max(1, len(hit_paths))) * 100.0
                panel.update(
                    rg_status=_build_rg_status(
                        "RUNNING",
                        f"已完成 ({idx:,} / {len(hit_paths):,}, {pct:.1f}%)",
                        len(hit_paths),
                        query_elapsed_sec,
                        copied_count,
                        copy_meter,
                        copy_elapsed_sec,
                        dest_folder,
                        copy_done_idx=idx,
                        copy_total=len(hit_paths),
                        recent_copy_durations=recent_copy_durations,
                    )
                )

    copy_meter.mark_done()
    final_status = _build_rg_status(
        "DONE",
        f"rg step done (已完成 {total_cand:,} 候選)",
        len(hit_paths),
        query_elapsed_sec,
        copied_count,
        copy_meter,
        copy_elapsed_sec,
        dest_folder,
    )
    if panel is not None:
        panel.update(rg_status=final_status, force=True)

    return {
        "matched": matched_norm,
        "hits_by_target": {dest_folder: matched_norm} if dest_folder else {},
        "elapsed": time.perf_counter() - rg_start,
        "copy_stats": copy_meter.stats_mb_s(),
        "query_stats": None,
        "timed_out": False,
    }


def _matches_rules(file_path: Path, match_any=None, match_all=None, on_line_tick=None) -> bool:
    name = file_path.name
    blacklist = getattr(cfg_mod, "filename_blacklist", []) or []
    if any(b in name for b in blacklist):
        return False
    must = getattr(cfg_mod, "filename_must", []) or []
    if must and not all(m in name for m in must):
        return False
    any_list = getattr(cfg_mod, "filename_any", []) or []
    if any_list and not any(a in name for a in any_list):
        return False

    plain_all, line_regexes = _split_match_all_patterns(match_all)
    raw_any = match_any if match_any is not None else (getattr(cfg_mod, "match_any", []) or [])
    any_pats = [str(p).strip() for p in raw_any if str(p).strip()]

    fallback_prefix = ""
    if not plain_all and not line_regexes and not any_pats:
        fallback_prefix = (getattr(cfg_mod, "log_prefix", "") or "").strip()

    if not plain_all and not line_regexes and not any_pats and not fallback_prefix:
        return True

    if not line_regexes:
        try:
            with open(file_path, "rb") as f:
                data = f.read()
        except OSError:
            return False

        data_low = data.lower()
        if fallback_prefix and fallback_prefix.lower().encode("utf-8", errors="ignore") not in data_low:
            return False
        if plain_all and not all(p.lower().encode("utf-8", errors="ignore") in data_low for p in plain_all):
            return False
        if any_pats and not any(p.lower().encode("utf-8", errors="ignore") in data_low for p in any_pats):
            return False
        return True

    plain_all_low = [p.lower() for p in plain_all]
    any_pats_low = [p.lower() for p in any_pats]
    prefix_low = fallback_prefix.lower()

    found_prefix = not bool(prefix_low)
    found_plain_all = {p: False for p in plain_all_low}
    found_line_regex = [False] * len(line_regexes)
    found_any = not bool(any_pats_low)

    last_tick = time.perf_counter()
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            for line_no, line in enumerate(f, start=1):
                line_low = line.lower()
                if not found_prefix and prefix_low in line_low:
                    found_prefix = True
                for p in plain_all_low:
                    if not found_plain_all[p] and p in line_low:
                        found_plain_all[p] = True
                for i, rx in enumerate(line_regexes):
                    if not found_line_regex[i] and rx.search(line):
                        found_line_regex[i] = True
                if not found_any and any(p in line_low for p in any_pats_low):
                    found_any = True

                if (
                    found_prefix
                    and all(found_plain_all.values())
                    and all(found_line_regex)
                    and found_any
                ):
                    return True

                if on_line_tick is not None and (line_no & 0x3FF) == 0:
                    now = time.perf_counter()
                    if now - last_tick >= 1.0:
                        last_tick = now
                        on_line_tick()
    except OSError:
        return False

    return (
        found_prefix
        and all(found_plain_all.values())
        and all(found_line_regex)
        and found_any
    )


def run_stream_fallback_step(
    candidates,
    source_folder: str,
    dest_folder: str,
    match_any=None,
    match_all=None,
    log_file=None,
    panel=None,
):
    candidate_list = list(candidates)
    total = len(candidate_list)
    wall_start = time.perf_counter()
    query_elapsed_sec = 0.0
    copy_elapsed_sec = 0.0
    meta_elapsed_sec = 0.0
    scan_meter = TransferMeter()
    copy_meter = TransferMeter()
    recent_durations: deque[float] = deque(maxlen=200)
    copied_count = 0
    error_count = 0
    errors = {}
    matched_norm = set()

    src_root = Path(source_folder)
    dst_root = Path(dest_folder) if dest_folder else None

    for idx, file_path in enumerate(candidate_list, start=1):
        p = Path(file_path)
        f_start = time.perf_counter()
        if panel is not None:
            panel.set_current_file_elapsed(0.0, force=False, active=True)

        size_bytes = 0
        file_exists = True
        m_start = time.perf_counter()
        try:
            st = p.stat()
            size_bytes = st.st_size
        except FileNotFoundError:
            file_exists = False
        except OSError as exc:
            error_count += 1
            errors[str(p)] = str(exc)
            file_exists = False
        finally:
            meta_elapsed_sec += time.perf_counter() - m_start

        def _push_running_status(cur_q_sec=0.0, cur_c_sec=0.0):
            if panel is None:
                return
            pct = ((idx - 1) / max(1, total)) * 100.0
            active_sec = time.perf_counter() - f_start
            panel.update(
                stream_status=_build_stream_status(
                    "RUNNING",
                    f"已完成 ({idx - 1:,} / {total:,}, {pct:.1f}%)",
                    scan_meter,
                    copy_meter,
                    copied_count,
                    error_count,
                    query_elapsed_sec + cur_q_sec,
                    copy_elapsed_sec + cur_c_sec,
                    time.perf_counter() - wall_start,
                    dest_folder,
                    done_count=idx - 1,
                    total_count=total,
                    recent_durations=recent_durations,
                    active_file_elapsed_sec=active_sec,
                    meta_elapsed_sec=meta_elapsed_sec,
                ),
                force=False,
            )

        q_start = time.perf_counter()
        matched = False
        try:
            if file_exists:
                scan_meter.add_bytes(size_bytes, count_file=True)
                matched = _matches_rules(
                    p,
                    match_any=match_any,
                    match_all=match_all,
                    on_line_tick=lambda: _push_running_status(cur_q_sec=time.perf_counter() - q_start),
                )
        except OSError as exc:
            error_count += 1
            errors[str(p)] = str(exc)
            matched = False
        q_sec = time.perf_counter() - q_start
        query_elapsed_sec += q_sec
        if size_bytes > 0 and q_sec > 0:
            scan_meter.record_sample(size_bytes, q_sec)

        copied = False
        if matched:
            norm_p = os.path.normpath(str(p))
            matched_norm.add(norm_p)
            if panel is not None and log_file is not None:
                panel.log_hit(f"[STREAM][HIT] {p.name}", log_file=log_file, also_print=False)
            if dst_root is not None:
                try:
                    rel = p.relative_to(src_root)
                except ValueError:
                    rel = Path(p.name)
                try:
                    _, c_sec = _copy_file_with_meter(
                        p,
                        dst_root / rel,
                        copy_meter,
                        on_progress=lambda d_sec: _push_running_status(cur_c_sec=d_sec),
                    )
                    copy_elapsed_sec += c_sec
                    copied_count += 1
                    copied = True
                except OSError as exc:
                    error_count += 1
                    errors[str(p)] = str(exc)

        f_elapsed = time.perf_counter() - f_start
        recent_durations.append(f_elapsed)
        if panel is not None:
            panel.set_current_file_elapsed(f_elapsed, force=False, active=False)
            if copied:
                panel.log_panel_only(
                    f"✅ [STREAM][COPY] {p.name}",
                    size_bytes=size_bytes,
                    elapsed_sec=f_elapsed,
                )
            else:
                panel.log_panel_only(
                    f"⏭️ [STREAM][SKIP] {p.name}",
                    size_bytes=size_bytes,
                    elapsed_sec=f_elapsed,
                )

            pct = (idx / max(1, total)) * 100.0
            panel.update(
                stream_status=_build_stream_status(
                    "RUNNING",
                    f"已完成 ({idx:,} / {total:,}, {pct:.1f}%)",
                    scan_meter,
                    copy_meter,
                    copied_count,
                    error_count,
                    query_elapsed_sec,
                    copy_elapsed_sec,
                    time.perf_counter() - wall_start,
                    dest_folder,
                    done_count=idx,
                    total_count=total,
                    recent_durations=recent_durations,
                    active_file_elapsed_sec=0.0,
                    meta_elapsed_sec=meta_elapsed_sec,
                )
            )

    if panel is not None:
        panel.set_current_file_elapsed(0.0, force=False, active=False)
    scan_meter.mark_done()
    copy_meter.mark_done()
    final_status = _build_stream_status(
        "DONE",
        f"已完成 ({total:,} / {total:,}, 100.0%)",
        scan_meter,
        copy_meter,
        copied_count,
        error_count,
        query_elapsed_sec,
        copy_elapsed_sec,
        time.perf_counter() - wall_start,
        dest_folder,
        done_count=total,
        total_count=total,
        meta_elapsed_sec=meta_elapsed_sec,
    )
    if panel is not None:
        panel.update(stream_status=final_status, force=True)

    return {
        "matched": matched_norm,
        "hits_by_target": {dest_folder: matched_norm} if dest_folder else {},
        "elapsed": time.perf_counter() - wall_start,
        "copy_stats": copy_meter.stats_mb_s(),
        "query_stats": scan_meter.stats_mb_s(),
        "errors": errors,
    }