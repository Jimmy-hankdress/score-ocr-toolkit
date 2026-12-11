# -*- coding: utf-8 -*-
"""以 monkeypatch 記錄 analyze_page 過程中每個數字字形的元件框與辨識結果，
對齊 GT 標註，輸出真實字形資料集（npz）與字形層級錯誤統計。"""
import json, sys
from pathlib import Path
import numpy as np

HERE = Path(__file__).resolve().parent
TEST_ENV = HERE.parents[1]
REPO = TEST_ENV.parent / "score-ocr-toolkit"
sys.path.insert(0, str(REPO))
from app.omr import engine as engine_mod, jianpu
from app.omr.jianpu import load_ink, deskew_image, _strip_line_rows, _normalize_glyph_mask, components

gt = json.load(open(HERE.parent / "ground_truth.json"))["files"]
status = engine_mod.detect_engine()
samples = REPO / "samples"

def align(rec, gtseq):
    n, m = len(rec), len(gtseq)
    dp = [[0]*(m+1) for _ in range(n+1)]
    for i in range(n+1): dp[i][0] = i
    for j in range(m+1): dp[0][j] = j
    for i in range(1, n+1):
        for j in range(1, m+1):
            dp[i][j] = min(dp[i-1][j]+1, dp[i][j-1]+1, dp[i-1][j-1]+(0 if rec[i-1]==gtseq[j-1] else 1))
    ops = []; i, j = n, m
    while i or j:
        if i and j and dp[i][j] == dp[i-1][j-1] + (0 if rec[i-1]==gtseq[j-1] else 1):
            ops.append((i-1, j-1)); i-=1; j-=1
        elif i and dp[i][j] == dp[i-1][j]+1:
            ops.append((i-1, None)); i-=1
        else:
            ops.append((None, j-1)); j-=1
    return ops[::-1]

def glyph_norm(ink, comp):
    sub = ink[comp.y0:comp.y1+1, comp.x0:comp.x1+1]
    keep = np.zeros(sub.shape, dtype=bool)
    for c in components(sub, ox=comp.x0, oy=comp.y0):
        if c.x0 <= comp.x1 and c.x1 >= comp.x0 and c.y0 <= comp.y1 and c.y1 >= comp.y0:
            keep[c.y0-comp.y0:c.y1-comp.y0+1, c.x0-comp.x0:c.x1-comp.x0+1] |= sub[c.y0-comp.y0:c.y1-comp.y0+1, c.x0-comp.x0:c.x1-comp.x0+1]
    return _normalize_glyph_mask(_strip_line_rows(keep))

allX, allY, allPage, stats = [], [], [], {}
orig = jianpu.recognize_digit
for name, g in gt.items():
    path = samples / name
    if not path.exists():
        print("missing", name); continue
    records = []
    def spy(st, img, comp, work, tag, lang, ink=None, _r=records):
        ch, conf = orig(st, img, comp, work, tag, lang, ink=ink)
        _r.append((comp, ch, conf))
        return ch, conf
    jianpu.recognize_digit = spy
    try:
        lines = jianpu.analyze_page(path, status, HERE / "work_extract")
    finally:
        jianpu.recognize_digit = orig
    # 去重（雙路徑同元件）
    seen, uniq = set(), []
    for comp, ch, conf in records:
        k = (comp.x0, comp.y0, comp.x1, comp.y1)
        if k in seen: continue
        seen.add(k); uniq.append((comp, ch, conf))
    ink, img = load_ink(path); img, ink = deskew_image(img, ink)
    gtseq = [d for meas in g["measures"] for d in meas]
    recseq = [ch if ch else "?" for _, ch, _ in uniq]
    ops = align(recseq, gtseq)
    empty = sum(1 for _, ch, _ in uniq if not ch)
    labeled = 0
    for ri, gi in ops:
        if ri is None: continue
        comp, ch, conf = uniq[ri]
        norm = glyph_norm(ink, comp)
        if norm is None: continue
        if gi is not None:
            allX.append(norm); allY.append(int(gtseq[gi])); allPage.append(name); labeled += 1
        else:
            allX.append(norm); allY.append(8); allPage.append(name)  # 誤檢 → reject 類
    stats[name] = {"glyphs_unique": len(uniq), "empty_recognize": empty, "gt_digits": len(gtseq),
                   "labeled": labeled, "ins": sum(1 for r, gg in ops if gg is None),
                   "del": sum(1 for r, gg in ops if r is None)}
    print(name, stats[name])

X = np.stack(allX).astype(np.float32); Y = np.array(allY); P = np.array(allPage)
np.savez(HERE / "real_glyphs.npz", X=X, Y=Y, P=P)
json.dump(stats, open(HERE / "glyph_stats.json", "w"), ensure_ascii=False, indent=1)
print("total glyphs", len(Y), "class counts", np.bincount(Y, minlength=9))
