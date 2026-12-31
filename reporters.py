import os
from collections import defaultdict
from datetime import datetime

from meter import fmt_pct


def write_diff_report(report_path, source_folder, dest_folder, candidates_count, rg_res, stream_res):
    rg_set, stream_set = rg_res["matched"], stream_res["matched"]
    only_stream, only_rg = sorted(stream_set - rg_set), sorted(rg_set - stream_set)
    same_count = len(rg_set & stream_set)
    is_100_match = (len(only_stream) == 0 and len(only_rg) == 0 and len(stream_res["errors"]) == 0 and not rg_res.get("timed_out"))
    rc = rg_res.get("copy_stats", (0.0, 0.0, 0.0))
    sc = stream_res.get("copy_stats", (0.0, 0.0, 0.0))

    lines = [
        "================ RG vs STREAM 比對報告 ================",
        f"產生時間           : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"來源資料夾         : {source_folder}",
        f"共用輸出資料夾     : {dest_folder or '(無 - 僅搜尋不複製)'}",
        f"候選檔案數         : {candidates_count}",
        f"是否完全一致(0差)   : {'YES (100%)' if is_100_match else 'NO (有差異、逾時或錯誤)'}",
        "----------------------------------------------------",
        f"RG     命中/複製   : {len(rg_set)} 筆 | 總耗時: {rg_res['elapsed']:.2f}s | 複製 均 {rc[2]:.2f} MB/s (最低 {rc[0]:.2f} / 最高 {rc[1]:.2f}) | 逾時: {rg_res.get('timed_out', False)}",
        f"STREAM 命中/複製   : {len(stream_set)} 筆 | 總耗時: {stream_res['elapsed']:.2f}s | 複製 均 {sc[2]:.2f} MB/s (最低 {sc[0]:.2f} / 最高 {sc[1]:.2f})",
        f"兩者交集           : {same_count} 筆",
        f"STREAM有但RG漏     : {len(only_stream)} 筆",
        f"RG有但STREAM無     : {len(only_rg)} 筆",
        f"STREAM 讀取/複製錯 : {len(stream_res['errors'])} 筆",
    ]
    with open(report_path, "w", encoding="utf-8") as rf:
        rf.write("\n".join(lines) + "\n")
    return is_100_match, len(only_stream), len(only_rg), len(stream_res["errors"]), only_stream, only_rg


def write_distribution_report(out_path, engine_tag, source_folder, candidates, hits_by_target):
    root = os.path.normpath(source_folder)
    targets = list(hits_by_target.keys())
    own_total = defaultdict(int)
    own_hits = defaultdict(lambda: defaultdict(int))
    all_dirs = {root}
    for p in candidates:
        np = os.path.normpath(p)
        parent = os.path.dirname(np)
        own_total[parent] += 1
        cur = parent
        while True:
            all_dirs.add(cur)
            if cur == root or os.path.dirname(cur) == cur:
                break
            cur = os.path.dirname(cur)
        for t in targets:
            if np in hits_by_target[t]:
                own_hits[parent][t] += 1
    children = defaultdict(set)
    for d in all_dirs:
        if d != root:
            children[os.path.dirname(d)].add(d)
    agg_total, agg_hits = {}, {}

    def dfs(d):
        tot = own_total[d]
        t_counts = {t: own_hits[d][t] for t in targets}
        for ch in sorted(children.get(d, ())):
            c_tot, c_hits = dfs(ch)
            tot += c_tot
            for t in targets:
                t_counts[t] += c_hits[t]
        agg_total[d], agg_hits[d] = tot, t_counts
        return tot, t_counts

    dfs(root)
    lines = [f"================ 階層分布率報告 ({engine_tag.upper()}) ================", f"來源根目錄 : {root}", "----------------------------------------------------"]

    def emit(d, depth):
        indent = "    " * depth
        tot = agg_total.get(d, 0)
        lines.append(f"{indent}{os.path.basename(d) or d} {tot}")
        for t in targets:
            h = agg_hits.get(d, {}).get(t, 0)
            lines.append(f"{indent}    命中目標 {t} {fmt_pct(h, tot)} ({h}/{tot})")
        for ch in sorted(children.get(d, ())):
            emit(ch, depth + 1)

    emit(root, 0)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")