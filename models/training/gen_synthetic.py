# -*- coding: utf-8 -*-
"""合成簡譜數字訓練資料：開源字型渲染 0-7 + 譜面干擾增廣。
字型授權：DejaVu（Bitstream Vera 授權，自由散布）、Liberation（SIL OFL 1.1）、
Noto Sans（SIL OFL 1.1）。僅使用系統已安裝的開源字型，零付費。
輸出與引擎 _normalize_glyph_mask 相同的 28x20 正規化格式（float32 0-1），
另含 reject 類（8）：隨機筆畫、譜線碎片、字母等非數字字形。
"""
import numpy as np
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
rng = np.random.default_rng(20261210)
W, H = 20, 28

FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Italic.ttf",
    "/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSerif-Bold.ttf",
]
FONTS = [f for f in FONTS if Path(f).exists()]

def strip_line_rows(mask):
    # 與引擎 _strip_line_rows 一致：頂部最多 2 列、底部最多 4 列高填充列
    m = mask.copy(); h = m.shape[0]
    if h < 6: return m
    fill = m.mean(axis=1)
    y = h - 1; s = 0
    while y > h // 2 and fill[y] > 0.6 and s < 4:
        m[y, :] = False; y -= 1; s += 1
    y = 0; s = 0
    while y < h // 2 and fill[y] > 0.6 and s < 2:
        m[y, :] = False; y += 1; s += 1
    return m

def normalize(mask):
    mask = strip_line_rows(mask)
    ys, xs = np.nonzero(mask)
    if len(ys) < 8: return None
    sub = mask[ys.min():ys.max()+1, xs.min():xs.max()+1].astype(np.float32)
    h, w = sub.shape
    scale = min(W/w, H/h)
    nw, nh = max(1, int(round(w*scale))), max(1, int(round(h*scale)))
    im = Image.fromarray((sub*255).astype(np.uint8)).resize((nw, nh), Image.BILINEAR)
    canvas = np.zeros((H, W), dtype=np.float32)
    canvas[(H-nh)//2:(H-nh)//2+nh, (W-nw)//2:(W-nw)//2+nw] = np.asarray(im, dtype=np.float32)/255.0
    return canvas

def render_digit(d):
    fp = FONTS[rng.integers(len(FONTS))]
    size = int(rng.integers(28, 64))
    font = ImageFont.truetype(fp, size)
    im = Image.new("L", (96, 96), 0)
    ImageDraw.Draw(im).text((16, 12), d, fill=255, font=font)
    a = np.asarray(im)
    # 斜體切變
    if rng.random() < 0.5:
        sh = rng.uniform(0.05, 0.3)
        im2 = Image.fromarray(a).transform((96, 96), Image.AFFINE, (1, sh, -sh*48, 0, 1, 0), fillcolor=0)
        a = np.asarray(im2)
    # 旋轉
    if rng.random() < 0.6:
        ang = rng.uniform(-6, 6)
        a = np.asarray(Image.fromarray(a).rotate(ang, resample=Image.BILINEAR, fillcolor=0))
    mask = a > 80
    # 譜面干擾：減時線（底部橫線）、高低音點、連音線弧
    ys, xs = np.nonzero(mask)
    if len(ys):
        y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
        if rng.random() < 0.45:  # 減時線 1-3 條
            for k in range(int(rng.integers(1, 4))):
                yy = min(95, y1 + 3 + k*5)
                mask[yy:yy+2, max(0, x0-4):x1+5] = True
        if rng.random() < 0.25:  # 高音點
            cy, cx = max(2, y0-6), (x0+x1)//2
            mask[cy-2:cy+2, cx-2:cx+2] = True
        if rng.random() < 0.2:  # 小節線碎片（側邊直線）
            xx = x1 + int(rng.integers(3, 9))
            if xx < 95: mask[max(0,y0-8):y1+8, xx:xx+2] = True
    # 雜訊與侵蝕/膨脹模擬拍照品質
    if rng.random() < 0.5:
        noise = rng.random(mask.shape) < rng.uniform(0.002, 0.02)
        mask = mask | noise
    if rng.random() < 0.4:  # 隨機擦除小塊（斷筆）
        for _ in range(int(rng.integers(1, 4))):
            yy, xx = rng.integers(0, 92), rng.integers(0, 92)
            mask[yy:yy+3, xx:xx+3] = False
    return normalize(mask)

def render_reject():
    kind = rng.integers(4)
    im = Image.new("L", (96, 96), 0)
    dr = ImageDraw.Draw(im)
    if kind == 0:  # 字母/符號
        fp = FONTS[rng.integers(len(FONTS))]
        font = ImageFont.truetype(fp, int(rng.integers(28, 60)))
        dr.text((16, 12), rng.choice(list("ABCDEFGHKMNPRSTX#%()[]")), fill=255, font=font)
    elif kind == 1:  # 譜線碎片
        for k in range(int(rng.integers(2, 6))):
            y = 20 + k*12
            dr.line([(8, y), (88, y)], fill=255, width=2)
        if rng.random() < 0.7:
            dr.ellipse([40, 30, 58, 48], outline=255, width=3)
    elif kind == 2:  # 隨機筆畫
        for _ in range(int(rng.integers(2, 6))):
            x, y = rng.integers(10, 80), rng.integers(10, 80)
            dr.line([(x, y), (x+rng.integers(-30, 30), y+rng.integers(-30, 30))], fill=255, width=int(rng.integers(2, 5)))
    else:  # TAB 數字（小字型、壓在線上）→ 仍是數字外形但屬誤檢來源，標 reject 以抑制
        fp = FONTS[rng.integers(len(FONTS))]
        font = ImageFont.truetype(fp, int(rng.integers(16, 24)))
        dr.line([(4, 48), (92, 48)], fill=255, width=2)
        dr.text((40, 34), str(rng.integers(0, 10)), fill=255, font=font)
    return normalize(np.asarray(im) > 80)

X, Y = [], []
# 乾淨字型範例：每字型 x 尺寸 x 數字多份（確保各字型基本字形被學會）
for fp in FONTS:
    for size in (32, 44, 56):
        try:
            font = ImageFont.truetype(fp, size)
        except Exception:
            continue
        for d in "01234567":
            for _ in range(6):
                im = Image.new("L", (96, 96), 0)
                ImageDraw.Draw(im).text((16, 12), d, fill=255, font=font)
                v = normalize(np.asarray(im) > 80)
                if v is not None: X.append(v); Y.append(int(d))
per_digit = 900
for d in "01234567":
    n = 0
    target = per_digit + (700 if d in "17" else 0)  # 1/7 易混淆，加量
    while n < target:
        v = render_digit(d)
        if v is not None: X.append(v); Y.append(int(d)); n += 1
n = 0
while n < 1400:
    v = render_reject()
    if v is not None: X.append(v); Y.append(8); n += 1
X = np.stack(X).astype(np.float32); Y = np.array(Y)
idx = rng.permutation(len(Y)); X, Y = X[idx], Y[idx]
np.savez(HERE / "synthetic.npz", X=X, Y=Y)
print("synthetic", X.shape, np.bincount(Y, minlength=9), "fonts", len(FONTS))
