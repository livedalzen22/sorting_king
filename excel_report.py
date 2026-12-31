import os
import sys
import time

import config_loader as cfg_mod
from meter import merge_min_max_avg


def resolve_excel_report_path(base_dir: str) -> str:
    target = (cfg_mod.EXCEL_REPORT_PATH or "").strip() or os.path.join(base_dir, cfg_mod.LOCKED_EXCEL_FILENAME)
    if not cfg_mod.ALLOW_EXCEL_PATH_OVERRIDE and os.path.basename(target) != cfg_mod.LOCKED_EXCEL_FILENAME:
        target = os.path.join(os.path.dirname(target), cfg_mod.LOCKED_EXCEL_FILENAME)
    return os.path.normpath(target)


def _acquire_excel_lock(lock_path, timeout_sec=60.0):
    t0 = time.perf_counter()
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.close(fd)
            return
        except FileExistsError:
            if time.perf_counter() - t0 >= timeout_sec:
                raise TimeoutError(f"等待 Excel 鎖逾時: {lock_path}")
            time.sleep(0.25)


def _release_excel_lock(lock_path):
    try:
        if os.path.exists(lock_path):
            os.remove(lock_path)
    except Exception:
        pass


def record_comparison_to_excel(
    excel_path, now_str, mode, source_folder, dest_folder,
    total_files, candidates_count, rg_res, stream_res,
    is_100_match, only_stream_list, only_rg_list,
):
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        return False, "未安裝 openpyxl（請執行: pip install openpyxl）"

    lock_path = excel_path + ".lock"
    _acquire_excel_lock(lock_path)
    try:
        os.makedirs(os.path.dirname(excel_path), exist_ok=True)
        wb = openpyxl.load_workbook(excel_path) if os.path.exists(excel_path) else openpyxl.Workbook()
        if "Sheet" in wb.sheetnames and len(wb.sheetnames) == 1:
            wb.remove(wb["Sheet"])

        ws_sum = wb["Summary_100pct"] if "Summary_100pct" in wb.sheetnames else wb.create_sheet("Summary_100pct", 0)
        header_fill = PatternFill("solid", fgColor="1F3A52")
        sub_fill = PatternFill("solid", fgColor="E9EEF5")
        ok_fill = PatternFill("solid", fgColor="E6F4EA")
        warn_fill = PatternFill("solid", fgColor="FCE8E6")
        bold_white = Font(name="Microsoft JhengHei", size=10, bold=True, color="FFFFFF")
        bold_dark = Font(name="Microsoft JhengHei", size=10, bold=True, color="111827")
        cell_font = Font(name="Microsoft JhengHei", size=10, color="111827")

        kpi_headers = [
            "總執行次數", "100%一致次數", "比對100%機率",
            "累計候選數", "累計RG命中", "累計STREAM命中",
            "累計only_stream", "累計only_rg", "累計STREAM錯誤", "RG逾時次數",
        ]
        for col_idx, h in enumerate(kpi_headers, 1):
            c = ws_sum.cell(row=1, column=col_idx, value=h)
            c.fill, c.font = header_fill, bold_white
            c.alignment = Alignment(horizontal="center", vertical="center")

        run_headers = [
            "執行時間戳", "腳本檔名", "log_prefix", "模式", "100%一致",
            "總檔案數", "候選數", "RG命中", "STREAM命中", "交集", "only_stream", "only_rg",
            "STREAM錯誤", "RG逾時", "RG總耗時(s)", "STREAM耗時(s)",
            "查MIN(MB/s)", "查MAX(MB/s)", "查AVG(MB/s)",
            "複MIN(MB/s)", "複MAX(MB/s)", "複AVG(MB/s)",
            "設定檔", "match_all", "match_any", "來源路徑", "輸出路徑",
        ]
        run_header_row = 4
        for col_idx, h in enumerate(run_headers, 1):
            c = ws_sum.cell(row=run_header_row, column=col_idx, value=h)
            c.fill, c.font = sub_fill, bold_dark
            c.alignment = Alignment(horizontal="center", vertical="center")

        entry_name = os.path.basename(sys.executable if getattr(sys, "frozen", False) else __file__)
        run_key = (now_str, entry_name, cfg_mod.log_prefix, os.path.normpath(source_folder), os.path.normpath(dest_folder) if dest_folder else "")
        existing_row, last_run_row = None, run_header_row
        for r in range(run_header_row + 1, ws_sum.max_row + 1):
            v_ts, v_entry, v_prefix = ws_sum.cell(r, 1).value, ws_sum.cell(r, 2).value, ws_sum.cell(r, 3).value
            v_src = os.path.normpath(str(ws_sum.cell(r, 26).value or ""))
            v_dst = os.path.normpath(str(ws_sum.cell(r, 27).value or ""))
            if v_ts is None and v_entry is None:
                continue
            last_run_row = r
            if (v_ts, v_entry, v_prefix, v_src, v_dst) == run_key:
                existing_row = r

        q_min, q_max, q_avg = merge_min_max_avg([rg_res.get("query_stats"), stream_res.get("query_stats")])
        c_min, c_max, c_avg = merge_min_max_avg([rg_res.get("copy_stats"), stream_res.get("copy_stats")])

        target_row = existing_row if existing_row is not None else (last_run_row + 1)
        row_values = [
            now_str, entry_name, cfg_mod.log_prefix, mode, "YES" if is_100_match else "NO",
            int(total_files), int(candidates_count), int(len(rg_res["matched"])),
            int(len(stream_res["matched"])), int(len(rg_res["matched"] & stream_res["matched"])),
            int(len(only_stream_list)), int(len(only_rg_list)),
            int(len(stream_res.get("errors", {}))), "YES" if rg_res.get("timed_out") else "NO",
            round(float(rg_res.get("elapsed", 0.0)), 2), round(float(stream_res.get("elapsed", 0.0)), 2),
            q_min, q_max, q_avg, c_min, c_max, c_avg,
            cfg_mod.ACTIVE_INI_NAME or "(內建)", str(cfg_mod.match_all), str(cfg_mod.match_any), source_folder, dest_folder or "(無)",
        ]
        for col_idx, val in enumerate(row_values, 1):
            cell = ws_sum.cell(row=target_row, column=col_idx, value=val)
            cell.font = cell_font
            if col_idx == 5:
                cell.fill = ok_fill if is_100_match else warn_fill
                cell.alignment = Alignment(horizontal="center")

        max_data_row = max(target_row, last_run_row)
        data_start = run_header_row + 1
        formulas = [
            f"=COUNTA(A{data_start}:A{max_data_row})", f'=COUNTIF(E{data_start}:E{max_data_row},"YES")',
            "=IF(A2=0,0,B2/A2)", f"=SUM(G{data_start}:G{max_data_row})", f"=SUM(H{data_start}:H{max_data_row})",
            f"=SUM(I{data_start}:I{max_data_row})", f"=SUM(K{data_start}:K{max_data_row})",
            f"=SUM(L{data_start}:L{max_data_row})", f"=SUM(M{data_start}:M{max_data_row})",
            f'=COUNTIF(N{data_start}:N{max_data_row},"YES")',
        ]
        for col_idx, f_str in enumerate(formulas, 1):
            c = ws_sum.cell(row=2, column=col_idx, value=f_str)
            c.font, c.alignment = bold_dark, Alignment(horizontal="center")
            c.number_format = "0.0%" if col_idx == 3 else "#,##0"
        ws_sum.freeze_panes = "A5"
        ws_sum.auto_filter.ref = f"A{run_header_row}:AA{max_data_row}"

        for col_idx in range(1, ws_sum.max_column + 1):
            col_letter = get_column_letter(col_idx)
            current_w = ws_sum.column_dimensions[col_letter].width or 14
            ws_sum.column_dimensions[col_letter].width = max(current_w, 16 if col_idx <= 23 else 34)

        wb.save(excel_path)
        return True, excel_path
    finally:
        _release_excel_lock(lock_path)