import os
import threading
import time
from datetime import datetime

import config_loader as cfg_mod
from engines import (
    kill_active_rg_proc,
    run_rg_step,
    run_stream_fallback_step,
    scan_candidates,
)
from excel_report import record_comparison_to_excel, resolve_excel_report_path
from meter import create_log_writer, create_run_output_dir, fmt_duration
from path_utils import build_source_dest_folder, parse_source_paths
from reporters import write_diff_report, write_distribution_report
from storage_map import (
    classify_sftp_pair,
    map_local_mount_to_remote_path,
    resolve_storage_mapping,
)
from ui_panel import StatusPanel, state_lock


def prompt_mode_selection(lite_mode: bool):
    print("\n⚙️ 請選擇執行模式（可輸入數字或直接打字，直接按 Enter 走預設）：", flush=True)
    if lite_mode:
        print("  [1] rg      (預設) - 只用 ripgrep 搜尋/複製，不寫 Excel", flush=True)
        print("  [2] stream         - 只用串流搜尋/複製，不寫 Excel", flush=True)
        num_map, valid_modes, default_mode = {"1": "rg", "2": "stream"}, ("rg", "stream"), "rg"
    else:
        print("  [1] rg+stream (預設) - 雙引擎對帳 + 寫入 Excel 統計", flush=True)
        print("  [2] rg               - 只用 ripgrep 搜尋/複製", flush=True)
        print("  [3] stream           - 只用串流搜尋/複製", flush=True)
        num_map = {"1": "rg+stream", "2": "rg", "3": "stream"}
        valid_modes, default_mode = ("rg", "stream", "rg+stream"), "rg+stream"

    alias_map = {"rg+old": "rg+stream", "old": "stream"}
    raw = input("👉 請輸入選項: ").strip().lower()
    if not raw:
        return default_mode
    mode = num_map.get(raw, alias_map.get(raw, raw))
    if mode not in valid_modes:
        print(f"❌ 無效模式: {raw!r}", flush=True)
        return None
    return mode


def _normalize_mode_value(raw_mode: str, lite_mode: bool):
    v = (raw_mode or "").strip().lower()
    if not v:
        return None
    alias_map = {"rg+old": "rg+stream", "old": "stream", "1": "rg+stream", "2": "rg", "3": "stream"}
    if lite_mode:
        alias_map = {"rg+old": "rg+stream", "old": "stream", "1": "rg", "2": "stream"}
    mapped = alias_map.get(v, v)
    valid = ("rg", "stream") if lite_mode else ("rg", "stream", "rg+stream")
    return mapped if mapped in valid else None


def _normalize_scan_result(res):
    if not res:
        return 0, []
    all_found, candidates = res
    if isinstance(all_found, int):
        total_count = all_found
    else:
        all_found_list = list(all_found)
        total_count = len(all_found_list)
    cand_list = list(candidates or [])
    return total_count, cand_list


def _normalize_rg_result(res, dest_folder: str):
    if isinstance(res, dict):
        matched = set(res.get("matched") or set())
        return {
            "matched": matched,
            "hits_by_target": res.get("hits_by_target") or ({dest_folder: matched} if dest_folder else {}),
            "elapsed": float(res.get("elapsed", 0.0)),
            "copy_stats": res.get("copy_stats", (0.0, 0.0, 0.0)),
            "query_stats": res.get("query_stats"),
            "timed_out": bool(res.get("timed_out", False)),
        }
    hit_paths, elapsed = res
    matched = {os.path.normpath(str(p)) for p in (hit_paths or [])}
    return {
        "matched": matched,
        "hits_by_target": {dest_folder: matched} if dest_folder else {},
        "elapsed": float(elapsed or 0.0),
        "copy_stats": (0.0, 0.0, 0.0),
        "query_stats": None,
        "timed_out": False,
    }


def _normalize_stream_result(res, dest_folder: str):
    if isinstance(res, dict):
        matched = set(res.get("matched") or set())
        return {
            "matched": matched,
            "hits_by_target": res.get("hits_by_target") or ({dest_folder: matched} if dest_folder else {}),
            "elapsed": float(res.get("elapsed", 0.0)),
            "copy_stats": res.get("copy_stats", (0.0, 0.0, 0.0)),
            "query_stats": res.get("query_stats"),
            "errors": res.get("errors") or {},
        }
    hit_names = list(res or [])
    matched = set(hit_names)
    return {
        "matched": matched,
        "hits_by_target": {dest_folder: matched} if dest_folder else {},
        "elapsed": 0.0,
        "copy_stats": (0.0, 0.0, 0.0),
        "query_stats": None,
        "errors": {},
    }


def _statuses_for_mode(mode: str, active_msg: str) -> tuple[str, str]:
    rg_s = active_msg if mode in ("rg", "rg+stream") else "DISABLED (stream only)"
    st_s = active_msg if mode in ("stream", "rg+stream") else "DISABLED (rg only)"
    return rg_s, st_s


def _initial_diff_status(mode: str) -> str:
    if mode == "rg+stream":
        return "WAITING | 尚未對帳"
    return "SKIPPED (lite)" if cfg_mod.LITE_MODE else "N/A"


def scan_candidates_with_ticker(panel, mode, source_folder, start_dt, end_dt, must_list, any_list, blacklist):
    holder = {}
    done = threading.Event()
    t0 = time.perf_counter()
    progress = {"total": 0, "cand": 0}
    prog_lock = threading.Lock()

    def _on_tick(total_found, cand_found=None):
        with prog_lock:
            progress["total"] = int(total_found or 0)
            if cand_found is not None:
                progress["cand"] = int(cand_found)
        with state_lock:
            panel.state["total_files"] = progress["total"]
            panel.state["candidate_files"] = progress["cand"]

    def _worker():
        try:
            holder["res"] = scan_candidates(
                source_folder,
                start_ts=start_dt,
                end_ts=end_dt,
                filename_must=must_list,
                filename_any=any_list,
                filename_blacklist=blacklist,
                on_tick=_on_tick,
            )
        except TypeError:
            try:
                holder["res"] = scan_candidates(
                    source_folder,
                    start_ts=start_dt,
                    end_ts=end_dt,
                    filename_must=must_list,
                    filename_any=any_list,
                    filename_blacklist=blacklist,
                )
            except TypeError:
                try:
                    holder["res"] = scan_candidates(
                        source_folder, start_dt, end_dt, must_list, any_list, blacklist
                    )
                except Exception as exc:
                    holder["exc"] = exc
            except Exception as exc:
                holder["exc"] = exc
        except Exception as exc:
            holder["exc"] = exc
        finally:
            done.set()

    threading.Thread(target=_worker, daemon=True).start()
    poll_sec = max(0.2, min(float(cfg_mod.PANEL_MIN_REFRESH_SEC or 0.5), 1.0))
    while not done.wait(timeout=poll_sec):
        elapsed = time.perf_counter() - t0
        with prog_lock:
            tot_n = progress["total"]
            cand_n = progress["cand"]
        msg = f"RUNNING 掃描目錄 (候選 {cand_n:,} / 總計 {tot_n:,}，已過 {fmt_duration(elapsed)})"
        rg_s, st_s = _statuses_for_mode(mode, msg)
        panel.update(rg_status=rg_s, stream_status=st_s, force=False)

    if "exc" in holder:
        raise holder["exc"]
    return holder["res"]


def _call_rg_step(candidates, source_folder, destination_folder, log_file, rg_bin, panel):
    try:
        res = run_rg_step(
            candidates=candidates,
            source_folder=source_folder,
            dest_folder=destination_folder,
            match_any=cfg_mod.match_any,
            match_all=cfg_mod.match_all,
            log_file=log_file,
            rg_bin=rg_bin,
            panel=panel,
        )
    except TypeError:
        res = run_rg_step(
            source_folder=source_folder,
            dest_folder=destination_folder,
            candidates=candidates,
            panel=panel,
            log_file=log_file,
            rg_bin=rg_bin,
        )
    return _normalize_rg_result(res, destination_folder)


def _call_stream_step(candidates, source_folder, destination_folder, log_file, panel):
    try:
        res = run_stream_fallback_step(
            candidates=candidates,
            source_folder=source_folder,
            dest_folder=destination_folder,
            match_any=cfg_mod.match_any,
            match_all=cfg_mod.match_all,
            log_file=log_file,
            panel=panel,
        )
    except TypeError:
        res = run_stream_fallback_step(
            source_folder=source_folder,
            dest_folder=destination_folder,
            candidates=candidates,
            panel=panel,
            log_file=log_file,
        )
    return _normalize_stream_result(res, destination_folder)


def main():
    base_dir = cfg_mod.get_app_base_dir()
    loaded_ini, created_ini = cfg_mod.prompt_and_load_config_ini(base_dir)
    if not loaded_ini:
        return
    print(f"⚙️ {'已自動建立預設設定檔' if created_ini else '已載入設定檔'}: {loaded_ini}", flush=True)

    if cfg_mod.source_folders:
        source_folders = list(cfg_mod.source_folders)
        print(f"📥 已從 INI 載入來源路徑 ({len(source_folders)}): {source_folders}", flush=True)
    else:
        raw_src = input('📥 請輸入來源資料夾路徑（多筆可用 "A","B" 或 ; 分隔）: ').strip()
        source_folders = parse_source_paths(raw_src)
        if not source_folders:
            print("❌ 未提供任何有效來源路徑，結束執行。", flush=True)
            return

    if cfg_mod.output_folder:
        base_dest_folder = cfg_mod.output_folder
        print(f"📤 已從 INI 載入目標路徑: {base_dest_folder}", flush=True)
    else:
        raw_dest = input("📤 請輸入目標資料夾路徑（留空則只搜尋不複製）: ").strip().strip('"').strip("'")
        base_dest_folder = os.path.normpath(raw_dest) if raw_dest else ""

    ini_mode = _normalize_mode_value(cfg_mod.default_mode, cfg_mod.LITE_MODE)
    if ini_mode:
        mode = ini_mode
        print(f"⚙️ 已從 INI 載入執行模式: {mode}", flush=True)
    else:
        mode = prompt_mode_selection(cfg_mod.LITE_MODE)
        if mode is None:
            return

    start_dt = datetime.strptime(cfg_mod.start_time, "%Y_%m_%d %H_%M_%S") if cfg_mod.start_time else None
    end_dt = datetime.strptime(cfg_mod.end_time, "%Y_%m_%d %H_%M_%S") if cfg_mod.end_time else None

    now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    mode_tag = mode.replace("+", "_")
    run_dir = create_run_output_dir(base_dir, cfg_mod.log_prefix, mode_tag, now_str)
    log_file, log_path = create_log_writer(run_dir, cfg_mod.log_prefix, mode_tag, now_str)

    total_sources = len(source_folders)
    first_source = source_folders[0]
    first_dest = build_source_dest_folder(base_dest_folder, first_source, 1, total_sources)

    src_map = resolve_storage_mapping(first_source, cfg_mod.STORAGE_MAPPINGS)
    dst_map = resolve_storage_mapping(first_dest, cfg_mod.STORAGE_MAPPINGS) if first_dest else None
    route_kind, route_hint = classify_sftp_pair(src_map, dst_map)

    print(f"🧭 來源映射: {src_map.backend} ({src_map.note})", flush=True)
    if src_map.backend == "sftp_native":
        remote_src = map_local_mount_to_remote_path(first_source, src_map)
        print(f"   SFTP 來源: {src_map.user}@{src_map.host}:{src_map.port} -> {remote_src}", flush=True)
    if dst_map:
        print(f"🧭 目標映射: {dst_map.backend} ({dst_map.note})", flush=True)
        if dst_map.backend == "sftp_native":
            remote_dst = map_local_mount_to_remote_path(first_dest, dst_map)
            print(f"   SFTP 目標: {dst_map.user}@{dst_map.host}:{dst_map.port} -> {remote_dst}", flush=True)
    print(f"🛣️ 路由策略: {route_kind} | {route_hint}", flush=True)

    try:
        with StatusPanel(first_source, first_dest, mode, now_str, 0, 0) as panel:
            panel.log_hit(f"📂 本次輸出目錄: {run_dir}", log_file, also_print=True)
            panel.log_hit(f"📄 日誌檔: {log_path}", log_file, also_print=True)
            panel.log_hit(
                f"🧭 映射路由: {route_kind} | 來源={src_map.backend} ({src_map.host}:{src_map.port} {src_map.remote_root}) | "
                f"目標={dst_map.backend if dst_map else 'none'}",
                log_file,
                also_print=True,
            )

            for src_idx, source_folder in enumerate(source_folders, start=1):
                destination_folder = build_source_dest_folder(base_dest_folder, source_folder, src_idx, total_sources)
                with state_lock:
                    panel.state["source"] = source_folder
                    panel.state["dest"] = destination_folder
                    panel.state["total_files"] = 0
                    panel.state["candidate_files"] = 0

                if total_sources > 1:
                    panel.log_hit(f"📦 [{src_idx}/{total_sources}] 來源: {source_folder}", log_file, also_print=True)

                init_rg, init_st = _statuses_for_mode(mode, "RUNNING 掃描目錄 (準備中...)")
                panel.update(
                    rg_status=init_rg,
                    stream_status=init_st,
                    diff_status=_initial_diff_status(mode),
                    force=True,
                )

                scan_t0 = time.perf_counter()
                raw_scan = scan_candidates_with_ticker(
                    panel,
                    mode,
                    source_folder,
                    start_dt,
                    end_dt,
                    cfg_mod.filename_must,
                    cfg_mod.filename_any,
                    cfg_mod.filename_blacklist,
                )
                total_files_count, candidates = _normalize_scan_result(raw_scan)
                scan_elapsed = time.perf_counter() - scan_t0
                with state_lock:
                    panel.state["total_files"] = total_files_count
                    panel.state["candidate_files"] = len(candidates)

                scan_done_msg = (
                    f"🔍 總檔案: {total_files_count:,} | 候選檔案: {len(candidates):,} | "
                    f"掃描耗時: {scan_elapsed:.2f}s"
                )
                panel.log_hit(scan_done_msg, log_file, also_print=True)
                panel.update(
                    rg_status="WAITING | 掃描完成，等待 RG 啟動" if mode in ("rg", "rg+stream") else "DISABLED (stream only)",
                    stream_status="WAITING | 掃描完成，等待串流啟動" if mode in ("stream", "rg+stream") else "DISABLED (rg only)",
                    force=True,
                )

                run_tag = f"{now_str}_s{src_idx}" if total_sources > 1 else now_str

                if mode == "rg":
                    rg_bin = cfg_mod.resolve_rg_bin()
                    if not rg_bin:
                        panel.log_hit("❌ 找不到 rg.exe", log_file, also_print=True)
                        return
                    rg_res = _call_rg_step(candidates, source_folder, destination_folder, log_file, rg_bin, panel)
                    dist_rg_path = os.path.join(run_dir, f"{cfg_mod.log_prefix}_dist_rg_{run_tag}.txt")
                    write_distribution_report(
                        dist_rg_path, "rg", source_folder, candidates, rg_res["hits_by_target"],
                    )
                    panel.log_hit(f"📊 RG 分布報告已產出: {dist_rg_path}", log_file, also_print=True)
                elif mode == "stream":
                    stream_res = _call_stream_step(candidates, source_folder, destination_folder, log_file, panel)
                    dist_stream_path = os.path.join(run_dir, f"{cfg_mod.log_prefix}_dist_stream_{run_tag}.txt")
                    write_distribution_report(
                        dist_stream_path, "stream", source_folder, candidates, stream_res["hits_by_target"],
                    )
                    panel.log_hit(f"📊 STREAM 分布報告已產出: {dist_stream_path}", log_file, also_print=True)
                else:
                    rg_bin = cfg_mod.resolve_rg_bin()
                    if not rg_bin:
                        panel.log_hit("❌ 找不到 rg.exe，無法執行 rg+stream", log_file, also_print=True)
                        return
                    rg_res = _call_rg_step(candidates, source_folder, destination_folder, log_file, rg_bin, panel)
                    dist_rg_path = os.path.join(run_dir, f"{cfg_mod.log_prefix}_dist_rg_{run_tag}.txt")
                    write_distribution_report(
                        dist_rg_path, "rg", source_folder, candidates, rg_res["hits_by_target"],
                    )
                    timeout_note = "（注意：RG 發生逾時，此為部分結果）" if rg_res.get("timed_out") else ""
                    panel.log_hit(f"📊 RG 分布報告已提前產出: {dist_rg_path}{timeout_note}", log_file, also_print=True)

                    stream_res = _call_stream_step(candidates, source_folder, destination_folder, log_file, panel)
                    diff_path = os.path.join(run_dir, f"{cfg_mod.log_prefix}_diff_{run_tag}.txt")
                    is_100, only_stream_n, only_rg_n, err_n, only_stream_list, only_rg_list = write_diff_report(
                        diff_path, source_folder, destination_folder, len(candidates), rg_res, stream_res,
                    )
                    dist_stream_path = os.path.join(run_dir, f"{cfg_mod.log_prefix}_dist_stream_{run_tag}.txt")
                    write_distribution_report(
                        dist_stream_path, "stream", source_folder, candidates, stream_res["hits_by_target"],
                    )
                    panel.update(
                        diff_status=f"{'100% 一致' if is_100 else '有差異/逾時'} (only_stream={only_stream_n}, only_rg={only_rg_n}, err={err_n})",
                        force=True,
                    )
                    if not cfg_mod.LITE_MODE:
                        locked_excel_path = resolve_excel_report_path(base_dir)
                        ok_excel, excel_info = record_comparison_to_excel(
                            locked_excel_path, run_tag, mode, source_folder, destination_folder,
                            total_files_count, len(candidates), rg_res, stream_res, is_100, only_stream_list, only_rg_list,
                        )
                        panel.log_hit(
                            f"📗 Excel 累計報表: {excel_info}" if ok_excel else f"⚠️ Excel 寫入略過: {excel_info}",
                            log_file, also_print=True,
                        )

        print(f"📁 本次報告與日誌已存於: {run_dir} (時間戳: {now_str})", flush=True)
    except KeyboardInterrupt:
        killed = kill_active_rg_proc()
        rg_note = "，已終止殘留 rg.exe" if killed else ""
        print(f"\n⚠️ 收到中斷訊號 (Ctrl+C){rg_note}，並保留目前日誌。", flush=True)
    finally:
        log_file.close()


if __name__ == "__main__":
    main()