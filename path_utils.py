import json
import os
import re
from pathlib import Path


def parse_source_paths(raw: str | list | tuple | None) -> list[str]:
    """支援 JSON 陣列、\"A\",\"B\"、A, B、A; B 與多行輸入，並去重保序。"""
    if raw is None:
        return []

    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        text = str(raw).strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    items = [str(x) for x in parsed]
                else:
                    items = [text]
            except json.JSONDecodeError:
                inner = text[1:-1] if text.endswith("]") else text
                items = re.split(r'[;\r\n]+|,(?=(?:[^"]*"[^"]*")*[^"]*$)', inner)
        else:
            items = re.split(r'[;\r\n]+|,(?=(?:[^"]*"[^"]*")*[^"]*$)', text)

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = item.strip()
        if len(s) >= 2 and ((s[0] == s[-1] == '"') or (s[0] == s[-1] == "'")):
            s = s[1:-1].strip()
        if not s:
            continue
        norm = os.path.normcase(os.path.normpath(s))
        if norm not in seen:
            seen.add(norm)
            cleaned.append(os.path.normpath(s))
    return cleaned


def get_ini_option(cfg, section: str, key: str, default: str = "") -> str:
    """相容 configparser.ConfigParser 與一般 dict/物件。"""
    if cfg is None:
        return default
    if hasattr(cfg, "has_option"):
        if cfg.has_option(section, key):
            return (cfg.get(section, key) or "").strip()
        return default
    if isinstance(cfg, dict):
        sec = cfg.get(section)
        if isinstance(sec, dict) and key in sec:
            return str(sec[key] or "").strip()
    return default


def resolve_sources_interactive(cfg) -> list[str]:
    ini_sources = parse_source_paths(get_ini_option(cfg, "paths", "source_folders"))
    if ini_sources:
        print(f"📥 已從 INI 載入來源路徑 ({len(ini_sources)}): {ini_sources}")
        return ini_sources

    raw = input('📥 請輸入來源資料夾路徑（多筆可用 "A","B" 或 ; 分隔）: ').strip()
    sources = parse_source_paths(raw)
    return sources


def resolve_output_interactive(cfg) -> str:
    ini_dst = get_ini_option(cfg, "paths", "output_folder")
    if ini_dst:
        cleaned = ini_dst.strip().strip('"').strip("'")
        print(f"📤 已從 INI 載入目標路徑: {cleaned}")
        return os.path.normpath(cleaned)

    raw = input("📤 請輸入目標資料夾路徑（留空則只搜尋不複製）: ").strip()
    cleaned = raw.strip('"').strip("'")
    return os.path.normpath(cleaned) if cleaned else ""


def resolve_mode_interactive(cfg) -> str:
    valid_modes = ("rg+stream", "rg", "stream")
    mode_map = {"1": "rg+stream", "2": "rg", "3": "stream"}

    ini_mode = get_ini_option(cfg, "mode", "default_mode").lower()
    if ini_mode in valid_modes:
        print(f"⚙️ 已從 INI 載入執行模式: {ini_mode}")
        return ini_mode

    print("\n⚙️ 請選擇執行模式（可輸入數字或直接打字，直接按 Enter 走預設）：")
    print("  [1] rg+stream (預設) - 雙引擎對帳 + 寫入 Excel 統計")
    print("  [2] rg               - 只用 ripgrep 搜尋/複製")
    print("  [3] stream           - 只用串流搜尋/複製")
    choice = input("👉 請輸入選項: ").strip().lower()
    if choice in mode_map:
        return mode_map[choice]
    if choice in valid_modes:
        return choice
    return "rg+stream"


def build_source_dest_folder(base_dest: str, source_folder: str, src_index: int, total_sources: int) -> str:
    """多來源寫入同一目標資料夾時，避免同名檔互蓋；單來源維持原路徑。"""
    if not base_dest:
        return ""
    if total_sources <= 1:
        return base_dest
    src_name = Path(source_folder).name or f"src_{src_index}"
    safe_name = re.sub(r'[<>:"/\\|?*]+', "_", src_name)
    return str(Path(base_dest) / f"{src_index:02d}_{safe_name}")