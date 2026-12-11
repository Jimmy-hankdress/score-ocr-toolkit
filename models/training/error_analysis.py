# -*- coding: utf-8 -*-
"""逐類錯誤分析：以 results-final2 的 rec/gt 序列做編輯對齊，統計混淆/漏檢/誤檢。"""
import json
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
res = json.load(open(HERE.parent / "results-final2.json"))

def align(rec, gt):
    n, m = len(rec), len(gt)
    dp = [[0]*(m+1) for _ in range(n+1)]
    for i in range(n+1): dp[i][0] = i
    for j in range(m+1): dp[0][j] = j
    for i in range(1, n+1):
        for j in range(1, m+1):
            dp[i][j] = min(dp[i-1][j]+1, dp[i][j-1]+1, dp[i-1][j-1]+(0 if rec[i-1]==gt[j-1] else 1))
    ops = []
    i, j = n, m
    while i or j:
        if i and j and dp[i][j] == dp[i-1][j-1] + (0 if rec[i-1]==gt[j-1] else 1):
            ops.append(("match" if rec[i-1]==gt[j-1] else "sub", rec[i-1], gt[j-1])); i-=1; j-=1
        elif i and dp[i][j] == dp[i-1][j]+1:
            ops.append(("ins", rec[i-1], None)); i-=1
        else:
            ops.append(("del", None, gt[j-1])); j-=1
    return ops[::-1]

report = {}
for name, v in res["files"].items():
    rec, gt = v["rec_digit_sequence"], v["gt_digit_sequence"]
    ops = align(rec, gt)
    subs = Counter((g, r) for t, r, g in ops if t == "sub")
    ins = Counter(r for t, r, g in ops if t == "ins")
    dele = Counter(g for t, r, g in ops if t == "del")
    match = sum(1 for t, _, _ in ops if t == "match")
    report[name] = {"type": v["type"], "match": match, "sub_total": sum(subs.values()),
                    "ins_total": sum(ins.values()), "del_total": sum(dele.values()),
                    "subs": {f"{g}->{r}": c for (g, r), c in subs.most_common()},
                    "ins": dict(ins), "del": dict(dele)}
    print(f"== {name} ({v['type']}) match={match} sub={sum(subs.values())} ins={sum(ins.values())} del={sum(dele.values())}")
    print("  subs:", dict(subs.most_common(8)))
    print("  ins :", dict(ins), " del:", dict(dele))
json.dump(report, open(HERE / "error_analysis.json", "w"), ensure_ascii=False, indent=1)
