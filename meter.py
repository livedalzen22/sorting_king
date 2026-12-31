import os
import re
import threading
import time
from datetime import datetime

TS_RE = re.compile(r'\[(\d{4}_\d{2}_\d{2} \d{2}_\d{2}_\d{2})\]')
log_lock = threading.Lock()


class TransferMeter:
    """執行緒安全流量計數器：記錄即時速度與 MIN/MAX/AVG（MB/s）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.bytes_done = 0
        self.files_done = 0
        self.start_ts = time.perf_counter()
        self.end_ts = None
        self.samples_mb_s = []

    def reset(self):
        with self._lock:
            self.bytes_done = 0
            self.files_done = 0
            self.start_ts = time.perf_counter()
            self.end_ts = None
            self.samples_mb_s = []

    def add_bytes(self, n: int, count_file: bool = False):
        if n <= 0 and not count_file:
            return
        with self._lock:
            if n > 0:
                self.bytes_done += n
            if count_file:
                self.files_done += 1

    def record_sample(self, bytes_count: int, duration_sec: float):
        if bytes_count <= 0 or duration_sec <= 0:
            return
        mb_s = (bytes_count / (1024 * 1024)) / duration_sec
        with self._lock:
            self.samples_mb_s.append(mb_s)

    def mark_done(self):
        with self._lock:
            if self.end_ts is None:
                self.end_ts = time.perf_counter()

    def snapshot(self):
        with self._lock:
            ref_ts = self.end_ts if self.end_ts is not None else time.perf_counter()
            elapsed = max(ref_ts - self.start_ts, 1e-6)
            b = self.bytes_done
            f = self.files_done
        mb_s = (b / (1024 * 1024)) / elapsed
        return b, f, elapsed, mb_s

    def stats_mb_s(self, fallback_avg_mb_s: float = 0.0):
        with self._lock:
            samples = list(self.samples_mb_s)
        if not samples:
            val = round(float(fallback_avg_mb_s), 2)
            return val, val, val
        return (
            round(min(samples), 2),
            round(max(samples), 2),
            round(sum(samples) / len(samples), 2),
        )


def merge_min_max_avg(stats_list):
    valid = [s for s in stats_list if s is not None]
    if not valid:
        return (0.0, 0.0, 0.0)
    mins = [x[0] for x in valid]
    maxs = [x[1] for x in valid]
    avgs = [x[2] for x in valid]
    return (round(min(mins), 2), round(max(maxs), 2), round(sum(avgs) / len(avgs), 2))


def sum_file_sizes(paths) -> int:
    total = 0
    for p in paths:
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total


def fmt_rate_mb(mb_s: float) -> str:
    return f"{mb_s:.2f} MB/s"


def fmt_size_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def fmt_copy_summary(stats, elapsed: float) -> str:
    c_min, c_max, c_avg = stats
    return f"均 {c_avg:.2f} MB/s (最低 {c_min:.2f} / 最高 {c_max:.2f}, {elapsed:.2f}s)"


def fmt_duration(sec: float) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_hms(sec: float) -> str:
    total = max(0, int(float(sec)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def fmt_pct(num: int, den: int) -> str:
    if den <= 0:
        return "0%"
    return f"{(num / den) * 100:.1f}".rstrip("0").rstrip(".") + "%"


def parse_rules(rules):
    return [r for r in (rules or []) if r]


def extract_timestamp_from_filename(filename):
    match = TS_RE.findall(filename)
    if match:
        try:
            return datetime.strptime(match[0], "%Y_%m_%d %H_%M_%S")
        except ValueError:
            return None
    return None


def is_within_time_range(file_time, start, end):
    if file_time is None:
        return False
    if start and file_time < start:
        return False
    if end and file_time > end:
        return False
    return True


def passes_filename_rules(filename, must_list, any_list):
    must_clean, any_clean = parse_rules(must_list), parse_rules(any_list)
    if must_clean and not all(m in filename for m in must_clean):
        return False
    if any_clean and not any(a in filename for a in any_clean):
        return False
    return True


def passes_filename_blacklist(filename, blacklist):
    black_clean = parse_rules(blacklist)
    return any(tag in filename for tag in black_clean) if black_clean else False


def sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", (name or "").strip()).strip(". ")
    return cleaned or "run"


def create_run_output_dir(base_dir: str, prefix: str, tag: str, now_str: str) -> str:
    run_dir = os.path.join(base_dir, f"{sanitize_folder_name(prefix)}_{tag}_{now_str}")
    os.makedirs(run_dir, exist_ok=True)
    return run_dir


def create_log_writer(run_dir: str, prefix: str, tag: str, now_str: str):
    fullpath = os.path.join(run_dir, f"{prefix}_{tag}_{now_str}.log")
    return open(fullpath, "w", encoding="utf-8"), fullpath


def write_log(log_file, msg):
    with log_lock:
        log_file.write(msg + "\n")
        log_file.flush()