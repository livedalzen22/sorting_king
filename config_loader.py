import configparser
import json
import os
import re
import shutil
import sys
from datetime import datetime
from typing import Dict

from meter import parse_rules
from path_utils import parse_source_paths
from storage_map import DEFAULT_STORAGE_MAPPINGS, StorageMapping

LOCKED_EXCEL_FILENAME = "sorcer_rg_Reliability Statistics.xlsx"
ALLOW_EXCEL_PATH_OVERRIDE = False
EXCEL_REPORT_PATH = (
    r"C:\Users\zen.hsu\python ta\搜尋類\搜尋關鍵字然後搬移"
    r"\sorcer_rg_Reliability Statistics.xlsx"
)
LITE_MODE = False
CONFIG_INI_FILENAME = "config.ini"
LITE_CONFIG_INI_FILENAME = "lite_config.ini"

log_prefix = ""
match_any = []
match_all = []
start_time = ""
end_time = ""
filename_must = []
filename_any = []
filename_blacklist = []

source_folders: list[str] = []
output_folder = ""
default_mode = ""

READ_CHUNK_SIZE = 65536
RG_TIMEOUT_SEC = None
PANEL_MIN_REFRESH_SEC = 0.1
STREAM_UI_INTERVAL_SEC = 0.1
MAX_LIVE_LOG_LINES = 18
RG_CANDIDATES = [
    shutil.which("rg"),
    r"C:\tools\ripgrep\rg.exe",
    r"C:\tools\rg.exe",
]

ACTIVE_INI_NAME = ""
STORAGE_MAPPINGS: Dict[str, StorageMapping] = dict(DEFAULT_STORAGE_MAPPINGS)

MANUAL_START_MARKER = "# === INI MANUAL GUIDE START (AUTO-SYNCED) ==="
MANUAL_END_MARKER = "# === INI MANUAL GUIDE END ==="
MANUAL_VERSION = "v2"

REQUIRED_INI_DEFAULTS = {
    "paths": {
        "excel_report_path": EXCEL_REPORT_PATH,
        "allow_excel_path_override": "true" if ALLOW_EXCEL_PATH_OVERRIDE else "false",
        "source_folders": "[]",
        "output_folder": "",
    },
    "mode": {
        "lite_mode": "true" if LITE_MODE else "false",
        "default_mode": "",
    },
    "search": {
        "log_prefix": "",
        "match_any": "[]",
        "match_all": "[]",
        "start_time": "",
        "end_time": "",
        "filename_must": "[]",
        "filename_any": "[]",
        "filename_blacklist": "[]",
    },
    "runtime": {
        "read_chunk_size": str(READ_CHUNK_SIZE),
        "panel_min_refresh_sec": str(PANEL_MIN_REFRESH_SEC),
        "stream_ui_interval_sec": str(STREAM_UI_INTERVAL_SEC),
        "max_live_log_lines": str(MAX_LIVE_LOG_LINES),
        "rg_bin": "rg.exe",
    },
    "sftp_mounts": {
        "enable_native_sftp": "false",
        "z_mount": "10.58.148.96, 22, Zen, /",
    },
}


def build_ini_manual_block() -> str:
    lines = [
        MANUAL_START_MARKER,
        f"# 說明手冊版本: {MANUAL_VERSION}（每次執行會自動檢查並同步此區塊，請勿手動改寫起訖標記）",
        "# 注意：陣列欄位一律用 JSON 雙引號格式（如 [\"A\", \"B\"]）；空條件填 []。",
        "#",
        "# [paths]",
        f"#   excel_report_path         : 跨腳本共用 Excel 路徑（預設鎖死 {LOCKED_EXCEL_FILENAME}）",
        "#   allow_excel_path_override : false=鎖死檔名；true=允許人工改檔名",
        "#   source_folders            : 多來源路徑陣列，例如 [\"Z:\\\\A\", \"Z:\\\\B\"]；[] 代表啟動時再問",
        "#   output_folder             : 目標資料夾路徑；留空代表啟動時再問（輸入時留空則僅搜尋不複製）",
        "#",
        "# [mode]",
        "#   lite_mode                 : false=完整統計與對帳；true=精簡模式（不寫 Excel）",
        "#   default_mode              : 預設模式（rg+stream / rg / stream）；留空代表啟動時再問",
        "#",
        "# [search]",
        "#   log_prefix                : 必填，報告/子資料夾/Excel 分類前綴，例如 BUS_ERROR",
        "#   match_any                 : 內容 OR（命中任一即可），[] 代表不啟用；範例: [\"ECC Error\", \"PCIe Fatal\", \"WHEA\"]",
        "#   match_all                 : 內容 AND（必須全中，可填複數），[] 代表不啟用；範例: [\"Undetermined system hardware failure\", \"CPU0\"]",
        "#                               ※ 若 match_all 與 match_any 同時有值，需兩邊條件都成立才算命中。",
        "#   start_time                : 檔名時間戳起點 (YYYY_MM_DD HH_MM_SS)，留空不限；範例: 2025_01_01 00_00_00",
        "#   end_time                  : 檔名時間戳終點 (YYYY_MM_DD HH_MM_SS)，留空不限；範例: 2026_12_31 23_59_59",
        "#   filename_must             : 檔名必須全含（可複數），[] 代表不限；範例: [\".log\", \"J2C\"]",
        "#   filename_any              : 檔名至少含其一（可複數），[] 代表不限；範例: [\"FAIL\", \"ERROR\", \"BFT\"]",
        "#   filename_blacklist        : 檔名黑名單（命中任一就排除），[] 代表不排除；範例: [\"Debug\", \"RMA\", \".tmp\"]",
        "#",
        "# [runtime]",
        "#   read_chunk_size           : 串流/複製區塊大小 (bytes)，例如 65536 或 131072",
        "#   panel_min_refresh_sec     : 面板最短重繪間隔（秒），例如 0.1",
        "#   stream_ui_interval_sec    : 串流階段面板更新間隔（秒），例如 0.1",
        "#   max_live_log_lines        : 面板下方顯示的最近 log 行數，例如 18",
        "#   rg_bin                    : ripgrep 執行檔路徑，例如 C:\\tools\\ripgrep\\rg.exe",
        "#",
        "# [sftp_mounts]",
        "#   enable_native_sftp        : true/false，僅在明確啟用時才套用原生 SFTP 映射（不自動盲猜降級）",
        "#   <drive>_mount             : host, port, user, remote_root，例如 z_mount = 10.58.148.96, 22, Zen, /",
        MANUAL_END_MARKER,
    ]
    return "\n".join(lines) + "\n"


def _strip_manual_block(raw_text: str) -> str:
    pattern = re.compile(
        rf"\n?{re.escape(MANUAL_START_MARKER)}.*?{re.escape(MANUAL_END_MARKER)}\n?",
        flags=re.DOTALL,
    )
    return pattern.sub("\n", raw_text).rstrip() + "\n"


def sync_ini_manual_footer(ini_path: str, backup_on_change: bool = True) -> bool:
    if not os.path.exists(ini_path):
        return False
    with open(ini_path, "r", encoding="utf-8") as f:
        current_text = f.read()

    expected_block = build_ini_manual_block()
    has_start = MANUAL_START_MARKER in current_text
    has_end = MANUAL_END_MARKER in current_text
    if has_start and has_end:
        start_idx = current_text.index(MANUAL_START_MARKER)
        end_idx = current_text.index(MANUAL_END_MARKER) + len(MANUAL_END_MARKER)
        trailing = current_text[end_idx:].strip()
        existing_block = current_text[start_idx:end_idx] + "\n"
        if existing_block == expected_block and not trailing:
            return False

    base_text = _strip_manual_block(current_text)
    new_text = f"{base_text}\n{expected_block}"

    if backup_on_change:
        try:
            shutil.copy2(ini_path, ini_path + ".bak")
        except OSError:
            pass
    with open(ini_path, "w", encoding="utf-8") as f:
        f.write(new_text)
    return True


def get_app_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def split_ini_list(raw_val: str):
    if raw_val is None:
        return []
    txt = raw_val.strip()
    if not txt:
        return []
    if txt.startswith("["):
        try:
            parsed = json.loads(txt)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    quoted = re.findall(r"""(['"])(.*?)\1""", txt)
    if quoted:
        return [val.strip() for _, val in quoted if val.strip()]
    return [p.strip().strip("'\"") for p in txt.split(",") if p.strip().strip("'\"")]


def parse_bool(raw_val: str, default: bool) -> bool:
    if raw_val is None:
        return default
    v = raw_val.strip().lower()
    if v in ("1", "true", "yes", "y", "on"):
        return True
    if v in ("0", "false", "no", "n", "off"):
        return False
    return default


def write_default_config_ini(ini_path: str, is_lite: bool):
    content = (
        f"[paths]\n"
        f"excel_report_path = {EXCEL_REPORT_PATH}\n"
        f"allow_excel_path_override = {'true' if ALLOW_EXCEL_PATH_OVERRIDE else 'false'}\n"
        f"source_folders = []\n"
        f"output_folder = \n\n"
        f"[mode]\n"
        f"lite_mode = {'true' if is_lite else 'false'}\n"
        f"default_mode = \n\n"
        f"[search]\n"
        f"log_prefix = BUS_ERROR\n"
        f"match_any = []\n"
        f"match_all = [\"Undetermined system hardware failure\", \"CPU0\"]\n"
        f"start_time = 2020_07_01 00_00_00\n"
        f"end_time = \n"
        f"filename_must = [\".log\"]\n"
        f"filename_any = []\n"
        f"filename_blacklist = []\n\n"
        f"[runtime]\n"
        f"read_chunk_size = {READ_CHUNK_SIZE}\n"
        f"panel_min_refresh_sec = {PANEL_MIN_REFRESH_SEC}\n"
        f"stream_ui_interval_sec = {STREAM_UI_INTERVAL_SEC}\n"
        f"max_live_log_lines = {MAX_LIVE_LOG_LINES}\n"
        f"rg_bin = rg.exe\n\n"
        f"[sftp_mounts]\n"
        f"enable_native_sftp = false\n"
        f"z_mount = 10.58.148.96, 22, Zen, /\n\n"
        f"{build_ini_manual_block()}"
    )
    parent = os.path.dirname(ini_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(ini_path, "w", encoding="utf-8") as f:
        f.write(content)


def repair_and_validate_config_ini(ini_path: str, is_lite_default: bool):
    cfg = configparser.ConfigParser()
    cfg.read(ini_path, encoding="utf-8")

    repaired_keys = []
    defaults = {k: dict(v) for k, v in REQUIRED_INI_DEFAULTS.items()}
    defaults["mode"]["lite_mode"] = "true" if is_lite_default else "false"

    for section, keys in defaults.items():
        if not cfg.has_section(section):
            cfg.add_section(section)
            repaired_keys.append(f"[{section}] (整個區段)")
        for key, default_val in keys.items():
            if not cfg.has_option(section, key):
                cfg.set(section, key, default_val)
                repaired_keys.append(f"[{section}] {key}")

    if repaired_keys:
        bak_path = ini_path + ".bak"
        try:
            shutil.copy2(ini_path, bak_path)
        except OSError:
            bak_path = None
        with open(ini_path, "w", encoding="utf-8") as f:
            cfg.write(f)
        print(f"⚠️ 偵測到設定檔缺少欄位，已自動補齊: {ini_path}", flush=True)
        if bak_path:
            print(f"   已備份原檔至: {bak_path}", flush=True)
        for item in repaired_keys:
            print(f"   + 補齊: {item}", flush=True)

    manual_synced = sync_ini_manual_footer(ini_path, backup_on_change=not repaired_keys)
    if manual_synced:
        print(f"📘 已檢查並同步設定檔底部說明手冊: {ini_path}", flush=True)

    errors = []
    log_prefix_val = cfg.get("search", "log_prefix", fallback="").strip()
    all_rules = split_ini_list(cfg.get("search", "match_all", fallback="[]"))
    any_rules = split_ini_list(cfg.get("search", "match_any", fallback="[]"))
    start_val = cfg.get("search", "start_time", fallback="").strip()
    end_val = cfg.get("search", "end_time", fallback="").strip()

    if not log_prefix_val:
        errors.append("[search] log_prefix 為空（需填寫報告/資料夾前綴）")
    if not parse_rules(all_rules) and not parse_rules(any_rules):
        errors.append("[search] match_all 與 match_any 不可同時為空")
    if start_val:
        try:
            datetime.strptime(start_val, "%Y_%m_%d %H_%M_%S")
        except ValueError:
            errors.append(f"[search] start_time 格式錯誤: {start_val!r}")
    if end_val:
        try:
            datetime.strptime(end_val, "%Y_%m_%d %H_%M_%S")
        except ValueError:
            errors.append(f"[search] end_time 格式錯誤: {end_val!r}")

    for int_key in ("read_chunk_size", "max_live_log_lines"):
        raw_v = cfg.get("runtime", int_key, fallback="").strip()
        try:
            if int(raw_v) <= 0:
                errors.append(f"[runtime] {int_key} 必須大於 0: {raw_v!r}")
        except ValueError:
            errors.append(f"[runtime] {int_key} 必須為整數: {raw_v!r}")

    for float_key in ("panel_min_refresh_sec", "stream_ui_interval_sec"):
        raw_v = cfg.get("runtime", float_key, fallback="").strip()
        try:
            if float(raw_v) <= 0:
                errors.append(f"[runtime] {float_key} 必須大於 0: {raw_v!r}")
        except ValueError:
            errors.append(f"[runtime] {float_key} 必須為數值: {raw_v!r}")

    return cfg, repaired_keys, errors


def _parse_sftp_mounts(section_proxy) -> Dict[str, StorageMapping]:
    enabled = parse_bool(section_proxy.get("enable_native_sftp"), False)
    mappings = dict(DEFAULT_STORAGE_MAPPINGS)
    for key, raw_val in section_proxy.items():
        if key == "enable_native_sftp":
            continue
        drive_key = (key[:-6] if key.endswith("_mount") else key).upper()
        if not drive_key.endswith(":"):
            drive_key = drive_key + ":"
        parts = [p.strip() for p in (raw_val or "").split(",")]
        if len(parts) < 4:
            continue
        host, port_s, user, remote_root = parts[0], parts[1], parts[2], parts[3]
        port = int(port_s) if port_s.isdigit() else 22
        mappings[drive_key] = StorageMapping(
            backend="sftp_native",
            drive_or_prefix=drive_key,
            host=host,
            port=port,
            user=user,
            remote_root=remote_root or "/",
            enabled=enabled,
            note="INI [sftp_mounts]",
        )
    return mappings


def prompt_and_load_config_ini(base_dir: str):
    global EXCEL_REPORT_PATH, ALLOW_EXCEL_PATH_OVERRIDE, LITE_MODE, ACTIVE_INI_NAME, STORAGE_MAPPINGS
    global source_folders, output_folder, default_mode
    global log_prefix, match_any, match_all, start_time, end_time
    global filename_must, filename_any, filename_blacklist
    global READ_CHUNK_SIZE, PANEL_MIN_REFRESH_SEC, STREAM_UI_INTERVAL_SEC, MAX_LIVE_LOG_LINES

    default_name = LITE_CONFIG_INI_FILENAME if LITE_MODE else CONFIG_INI_FILENAME
    raw_ini = input(
        f"📄 請輸入設定檔 (.ini) 路徑（直接 Enter 使用/建立 {default_name}）: "
    ).strip().strip('"').strip()

    if not raw_ini:
        ini_path = os.path.join(base_dir, default_name)
        is_lite_default = LITE_MODE
    else:
        ini_path = raw_ini if os.path.isabs(raw_ini) else os.path.join(base_dir, raw_ini)
        ini_path = os.path.normpath(ini_path)
        is_lite_default = ("lite" in os.path.basename(ini_path).lower()) or LITE_MODE

    created = False
    if not os.path.exists(ini_path):
        write_default_config_ini(ini_path, is_lite=is_lite_default)
        created = True

    cfg, repaired_keys, errors = repair_and_validate_config_ini(ini_path, is_lite_default)
    if repaired_keys or errors:
        print("❌ 設定檔不完整或有誤，已自動補齊缺漏欄位；請確認設定檔後重新執行！", flush=True)
        for e in errors:
            print(f"   - {e}", flush=True)
        return None, created

    if cfg.has_section("paths"):
        p = cfg["paths"]
        ALLOW_EXCEL_PATH_OVERRIDE = parse_bool(p.get("allow_excel_path_override"), ALLOW_EXCEL_PATH_OVERRIDE)
        raw_excel = p.get("excel_report_path", "").strip()
        if raw_excel:
            EXCEL_REPORT_PATH = raw_excel
        source_folders = parse_source_paths(p.get("source_folders", ""))
        raw_out = (p.get("output_folder", "") or "").strip().strip('"').strip("'")
        output_folder = os.path.normpath(raw_out) if raw_out else ""

    if cfg.has_section("mode"):
        LITE_MODE = parse_bool(cfg["mode"].get("lite_mode"), LITE_MODE)
        default_mode = (cfg["mode"].get("default_mode", "") or "").strip().lower()

    if cfg.has_section("search"):
        s = cfg["search"]
        log_prefix = s.get("log_prefix", "").strip()
        match_any = split_ini_list(s.get("match_any", "[]"))
        match_all = split_ini_list(s.get("match_all", "[]"))
        start_time = s.get("start_time", "").strip()
        end_time = s.get("end_time", "").strip()
        filename_must = split_ini_list(s.get("filename_must", "[]"))
        filename_any = split_ini_list(s.get("filename_any", "[]"))
        filename_blacklist = split_ini_list(s.get("filename_blacklist", "[]"))

    if cfg.has_section("runtime"):
        r = cfg["runtime"]
        READ_CHUNK_SIZE = r.getint("read_chunk_size", READ_CHUNK_SIZE)
        PANEL_MIN_REFRESH_SEC = r.getfloat("panel_min_refresh_sec", PANEL_MIN_REFRESH_SEC)
        STREAM_UI_INTERVAL_SEC = r.getfloat("stream_ui_interval_sec", STREAM_UI_INTERVAL_SEC)
        MAX_LIVE_LOG_LINES = r.getint("max_live_log_lines", MAX_LIVE_LOG_LINES)
        rg_bin = r.get("rg_bin", "").strip()
        if rg_bin:
            resolved = rg_bin if os.path.isabs(rg_bin) else os.path.join(base_dir, rg_bin)
            RG_CANDIDATES.insert(0, os.path.normpath(resolved))

    if cfg.has_section("sftp_mounts"):
        STORAGE_MAPPINGS = _parse_sftp_mounts(cfg["sftp_mounts"])

    ACTIVE_INI_NAME = os.path.basename(ini_path)
    return ini_path, created


def resolve_rg_bin():
    for p in RG_CANDIDATES:
        if p and os.path.exists(p):
            return p
    return None