"""簡譜專用辨識（第二代）。


第一代為什麼不行
----------------
第一代是「整頁丟給 Tesseract 一次」，實測有三個致命問題：

1. 數字與中文歌詞共用同一個模型。中文模型會把 `1 5 1 5` 讀成 `SS SS SS`，
   英文模型又讀不出歌詞。
2. **高低音點**（數字上下的小圓點）與**減時線**（數字下方的橫線）
   Tesseract 根本不會回報 —— 它只認字元，不認附加符號。
   所以八分／十六分音符、高低八度整批丟失。
3. 附點（數字右側的點）被當成標點或雜訊丟掉。

第二代的做法
------------
**不要求 OCR 做它做不到的事。** 版面與符號自己量，只把單個數字交給 OCR：

1. 橫向投影切出「核心列」。
2. 每列做欄投影，切成一個個「字團」（cluster）。
3. 字團內做連通元件分析：面積最大的是主字形，其餘是附加符號。
4. 主字形依幾何形狀分類 —— 細長橫的是延音線 `-`，瘦高的是小節線 `|`，
   其餘是數字。**只有數字才送進 Tesseract**（`--psm 10` 單字元 +
   字元白名單），因此速度與準確度都遠優於整頁辨識。
5. 附加符號依相對位置判定：
     上方圓點 → 高八度 `'`      下方圓點 → 低八度 `,`
     下方細長橫線 → 減時線 `_`   右側圓點 → 附點 `.`
   減時線可以橫跨數個音符（連音線），會分配給所有水平重疊的數字。
6. 歌詞列另外用 `chi_tra` 單一中文模型辨識（不與 `chi_sim` 混用，
   混用會互相拉低準確度）。

輸出沿用 `OcrLine`，所以 `layout.py` 的小節切分與 `musicxml.py` 不需改動。
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import cv2
from PIL import Image

from .engine import CHORD_TOKEN, EngineStatus, OcrLine, ocr_languages

DIGITS = "01234567"
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

# 標頭列必須「像標頭」才算，否則 OCR 雜訊裡的 `3/642` 會被誤認成拍號，
# 導致整條音符列被當成標頭丟掉（這是第一代實測踩到的 bug）。
META_KEY = re.compile(r"1\s*=\s*[A-G][b#]?", re.I)
META_TIME = re.compile(r"\b[2-9]\s*/\s*(2|4|8|16)\b")
META_TEMPO = re.compile(r"[\u266a\u2669J]\s*=\s*\d{2,3}")
META_CAPO = re.compile(r"\bcapo\s*[:=]?\s*\d{1,2}\b", re.I)

# OCR 讀錯時的形近字對照（白名單失效或回傳非數字時使用）
CONFUSION = {
    "S": "5", "s": "5", "$": "5",
    "l": "1", "I": "1", "i": "1", "!": "1", "|": "1", "/": "1",
    "O": "0", "o": "0", "Q": "0", "D": "0",
    "Z": "2", "z": "2",
    "G": "6", "b": "6",
    "T": "7", "?": "7",
    "A": "4", "h": "4",
    "E": "3",
}

# --- 幾何門檻（皆以字高為單位，與掃描 DPI 無關）-----------------------------
MIN_GLYPH_AREA_REL = 0.010  # 主字形最小面積（相對於 列高² ）
DOT_MAX_REL = 0.42  # 圓點寬高上限（相對主字形高度）
DOT_MIN_AREA = 3  # 圓點最小像素面積，濾掉掃描雜點
DASH_MIN_ASPECT = 2.2  # 延音線 寬/高 下限
DASH_MAX_H_REL = 0.34  # 延音線高度上限（相對列高）
BAR_MIN_ASPECT = 1.6  # 小節線 高/寬 下限（放寬以偵測更多小節線）
UNDERLINE_MIN_ASPECT = 2.0  # 減時線 寬/高 下限
DIGIT_MIN_H_REL = 0.55  # 數字高度下限（相對字高）
MAX_STRIP_WIDTH = 12000  # 放大後的列寬上限，避免超寬圖讓 Tesseract 卡住
# --- 效能（階段六前補齊③：真實 TAB 照片 31–205 秒/頁 → 目標 ≤30 秒）---
# Profiling（2026-12-10，IMG_5699/5700/5701/5203）顯示單頁耗時 98% 在
# Tesseract 子程序呼叫（每次約 130–400ms，子程序啟動＋模型載入主導），
# 幾何/CNN/模板合計 <2%。優化手段皆不改變辨識邏輯的判定結果：
# 1. 逐字/整列/歌詞的獨立 Tesseract 呼叫以 ThreadPoolExecutor 平行執行
#    （子程序等待期間釋放 GIL），結果依原順序回收，輸出與串行相同。
# 2. 強音符幾何列（小節線 ≥2 且數字字形 ≥4）跳過歌詞/標頭 OCR：
#    原邏輯本就否決其歌詞判定、丟棄其標頭結果，跳過不改變輸出
#    （數字辨識失敗的 fallback 仍會補跑歌詞 OCR）。
# 3. 逐字 psm 10 已達信心 ≥85 時跳過 psm 8（實測 psm 8 僅在 psm 10
#    信心 0 時改變最佳數字；≥85 時數字相同、信心差 ≤4，不跨任何
#    下游門檻 60/75/85）。
# 4. 雙路徑：遮罩路已有強音符列覆蓋的原始路 band 跳過 OCR（合併時
#    遮罩路本就優先，原始路須明顯勝出才取代）；落在 TAB 遮罩區且
#    無遮罩列對應的原始路 band 亦跳過（合併時本就丟棄其假列）。
# 平行度可用環境變數 SCORE_OCR_WORKERS 覆寫（1 = 完全串行）。
def _ocr_workers() -> int:
    try:
        n = int(os.environ.get("SCORE_OCR_WORKERS", ""))
    except ValueError:
        n = min(4, os.cpu_count() or 1)
    return max(1, min(8, n))


NOTE_MAX_WIDTH_RATIO = 0.75  # 字團寬/字高 低於此值且元件單純 → 一定是音符列
NOTE_MAX_COMPS = 1.20  # 每字團主字形數低於此值 → 一定是音符列
LYRIC_MIN_CJK_RATIO = 0.60  # 判定為歌詞列所需的漢字占比
TEXT_WIDTH_RATIO = 0.80  # 字團寬/字高 超過此值視為漢字歌詞列（幾何備援）
TEXT_COMPS_PER_CLUSTER = 1.35  # 每字團主字形數超過此值視為漢字（幾何備援）


@dataclass
class Band:
    """一條核心列。

    `top`/`bottom` 是主字形（數字或漢字）本身的範圍，用來排序與量測門檻；
    `win_top`/`win_bottom` 額外包含上下的高低音點與減時線，是幾何分析視窗。
    兩者必須分開 —— 第一代把它們混為一談，圓點與減時線被切在視窗外，
    高低音與節拍因此完全讀不到。
    """

    top: int
    bottom: int
    win_top: int = -1
    win_bottom: int = -1

    def __post_init__(self) -> None:
        if self.win_top < 0:
            self.win_top = self.top
        if self.win_bottom < 0:
            self.win_bottom = self.bottom

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass
class Comp:
    """連通元件（座標為整頁絕對座標）。"""

    x0: int
    y0: int
    x1: int
    y1: int
    area: int

    @property
    def w(self) -> int:
        return self.x1 - self.x0 + 1

    @property
    def h(self) -> int:
        return self.y1 - self.y0 + 1

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0


@dataclass
class Glyph:
    """一個主字形加上它的附加符號。"""

    comp: Comp
    kind: str  # "digit" | "dash" | "bar"
    char: str = ""
    conf: float = 0.0
    high: int = 0
    low: int = 0
    unders: int = 0
    dotted: bool = False
    marks: list[Comp] = field(default_factory=list)
    # 幾何上像小節線（瘦高）但小節線專用偵測未確認的數字候選：
    # 先送數字辨識，辨識不出「1」或信心不足時再轉回小節線。
    bar_like: bool = False
    # TAB 欄補入的小節線（弱證據）：TAB 符桿欄可能誤入，切分時
    # 由拍數裁決（見 layout DP 弱小節線獎勵）。
    tab_inserted: bool = False

    def token(self) -> str:
        if self.kind == "dash":
            return "-"
        if self.kind == "bar":
            return "|"
        if self.kind == "chord":
            return ""
        return (
            (self.char or "?")
            + "'" * self.high
            + "," * self.low
            + "_" * self.unders
            + ("." if self.dotted else "")
        )


# ------------------------------------------------------------------ 影像前處理


TARGET_PAGE_WIDTH = 2300
UPSCALE_BELOW_WIDTH = 1000


def normalize_page_resolution(img: Image.Image) -> Image.Image:
    """解析度正規化：寬度 <1000px 的低解析頁面放大至約 2300px 寬。

    董事長樣本驗證（LAYOUT_SPIKE_REPORT）：764px 寬頁面的簡譜數字過小，
    行偵測幾何門檻大量漏檢；放大至約 2300px 後《十年》p1 雙門檻達標。
    放大倍率上限 3.2x，避免極小影像被過度插值。

    門檻刻意設在 1000px 而非 2000px：引擎幾何參數以 1080px 照片校準，
    實測把 1080px TAB 照片放大至 2300px 會使既有達標案全面退化
    （IMG_5699 0.844→0.116）；僅放大 <1000px 者可同時保住既有基準。
    """
    w, h = img.size
    if w >= UPSCALE_BELOW_WIDTH or w <= 0:
        return img
    # 放大上限 7x：364px 極低解析頁（moon-hard1）以 3.2x 上限僅達
    # 1165px，數字約 15px 仍低於幾何門檻校準區間；放大至 2300px
    # 目標寬後正確率 0.59→0.79（修復衝刺二實測）。764px 頁倍率
    # 3.0 不受上限影響。
    scale = min(7.0, TARGET_PAGE_WIDTH / w)
    if scale <= 1.05:
        return img
    return img.resize((round(w * scale), round(h * scale)), Image.BICUBIC)


def load_ink(image_path: Path) -> tuple[np.ndarray, Image.Image]:
    """回傳 (ink 布林陣列, 灰階影像)。ink=True 代表有墨。"""
    img = Image.open(image_path)
    if img.mode != "L":
        img = img.convert("L")
    img = normalize_page_resolution(img)
    gray = np.asarray(img, dtype=np.uint8)
    thr = _otsu(gray)
    ink = gray < max(1, int(thr * 0.95))
    return ink, img


def _estimate_skew_degrees(ink: np.ndarray) -> float:
    """以投影剖面變異數最大化估計頁面傾斜角（-4°..4°）。

    照片輕微傾斜會讓橫向投影黏連：不同 x 位置的譜行在同一投影列
    疊加，行間空白消失，整頁下半部被切成一塊（IMG_5203 實測
    出現 238px 高合併段）。糾偏後投影才分得出行。
    """
    small = ink[::3, ::3]
    if small.sum() < 200:
        return 0.0
    h, w = small.shape
    ys, xs = np.nonzero(small)
    cy, cx = h / 2.0, w / 2.0

    def _score(angle: float) -> float:
        rad = np.deg2rad(angle)
        ry = (ys - cy) * np.cos(rad) + (xs - cx) * np.sin(rad)
        bins = np.bincount(np.clip((ry + cy).astype(int), 0, h - 1), minlength=h)
        return float((bins.astype(np.float64) ** 2).sum())

    def _search(ys_: np.ndarray, xs_: np.ndarray) -> float:
        best_a, best_s = 0.0, -1.0
        for angle in np.arange(-4.0, 4.01, 0.5):
            rad = np.deg2rad(float(angle))
            ry = (ys_ - cy) * np.cos(rad) + (xs_ - cx) * np.sin(rad)
            bins = np.bincount(np.clip((ry + cy).astype(int), 0, h - 1), minlength=h)
            s = float((bins.astype(np.float64) ** 2).sum())
            if s > best_s:
                best_s, best_a = s, float(angle)
        return best_a

    best_angle = _search(ys, xs)
    # 透視變形防護：透視使左右半頁的表觀傾斜不同，全域旋轉反而
    # 破壞列幾何（moon-hard2 透視案全域估計 2.2°，糾偏後 0.90→
    # 0.70 實測）。左右半頁粗估計相差 >1.0° 判定為透視，不做
    # 全域糾偏（列偵測的谷底切分對透視已有容忍）。
    left = xs < cx
    if left.sum() >= 100 and (~left).sum() >= 100:
        a_left = _search(ys[left], xs[left])
        a_right = _search(ys[~left], xs[~left])
        if abs(a_left - a_right) > 1.0:
            return 0.0
    return best_angle


def _band_quality(ink: np.ndarray) -> float:
    """列偵測品質：形態合理的核心列越多越好，合併高列扣分。

    投影分數在透視頁面會峰值偏移（moon-hard2 投影峰值 2.2°，
    實際最佳 2.0°，差 0.2° 使正確率 0.90→0.70）；列形態品質
    對此敏感：正確糾偏時列數多且高度均勻，殘餘傾斜使列黏連
    成 200px+ 合併列。
    """
    bands = find_bands(ink)
    if not bands:
        return -1e9
    heights = [b.bottom - b.top for b in bands]
    med = sorted(heights)[len(heights) // 2] or 1
    good = sum(1 for hgt in heights if hgt <= med * 2.2)
    merged = sum(1 for hgt in heights if hgt > med * 2.2)
    return good - 2.0 * merged


def deskew_image(img: Image.Image, ink: np.ndarray) -> tuple[Image.Image, np.ndarray]:
    """傾斜 >=0.25° 時旋轉糾偏並重算 ink；否則原樣回傳。

    門檻 0.25°：精修估計使《月亮》由粗估計 0.5° 變為 0.3°，舊門檻
    0.5° 會跳過糾偏致整頁崩壞（0.87→0.33 實測）；0.3° 在 2300px
    寬頁面橫向位移約 12px，足以黏連列投影，必須糾偏。
    """
    angle = _estimate_skew_degrees(ink)
    if abs(angle) < 0.25:
        return img, ink
    # 估計值為內容本身的旋轉角（PIL rotate 正角），糾偏須反向旋轉；
    # 階段三合成旋轉案實測：同向旋轉會把傾斜加倍（bands 3→5）。
    # 候選角以列形態品質裁決（投影分數在透視/低解析頁面峰值偏移
    # 可達 0.5°）：粗估計 ±0.5° 內 0.25° 步距逐一旋轉試切列，
    # 取品質最高者；品質相同取較接近粗估計者。
    best: tuple[float, float, Image.Image, np.ndarray] | None = None
    for cand in np.arange(angle - 0.5, angle + 0.51, 0.25):
        cand = float(round(cand, 2))
        rotated = img.rotate(-cand, resample=Image.BILINEAR, fillcolor=255)
        gray = np.asarray(rotated, dtype=np.uint8)
        thr = _otsu(gray)
        ink_r = gray < max(1, int(thr * 0.95))
        q = _band_quality(ink_r)
        key = (q, -abs(cand - angle))
        if best is None or key > (best[0], -abs(best[1] - angle)):
            best = (q, cand, rotated, ink_r)
    assert best is not None
    return best[2], best[3]


def _otsu(gray: np.ndarray) -> int:
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    if total <= 0:
        return 128
    omega = np.cumsum(hist) / total
    mu = np.cumsum(hist * np.arange(256)) / total
    mu_t = mu[-1]
    denom = omega * (1.0 - omega)
    denom[denom <= 0] = 1e-9
    sigma_b = (mu_t * omega - mu) ** 2 / denom
    return int(np.argmax(sigma_b))


def find_bands(ink: np.ndarray) -> list[Band]:
    """橫向投影切出核心列，並把附屬的圓點／減時線列掛回最近的核心列。

    高低音點與減時線各自會形成很矮的獨立投影列。它們不是獨立內容，而是鄰近
    數字列的一部分，因此用「掛附」而非「合併」處理：核心範圍維持數字本身
    （幾何門檻才會準），只把分析視窗擴大到含符號。
    """
    # 頁面邊框/書脊陰影會形成貫穿全高的墨柱，讓每一投影列都有墨，
    # 行間空白消失、整頁黏成一塊（IMG_5203 實測最左欄墨量=全高）。
    # 投影前先遮掉墨占比 >85% 的欄（邊框）與列（橫向邊框）。
    ink = ink.copy()
    col_frac = ink.mean(axis=0)
    ink[:, col_frac > 0.85] = False
    row_frac = ink.mean(axis=1)
    ink[row_frac > 0.85, :] = False
    rows = ink.sum(axis=1)
    if rows.max() == 0:
        return []
    width = ink.shape[1]
    # 用「墨點數佔寬度比例」當 active 門檻；0.2% 太低（行間零星點也計入，
    # 導致整頁連成一段、分不出行）。提高到 1.2% 才濾得掉行間微量墨點。
    active = rows > max(1, width * 0.012)

    raw: list[list[int]] = []
    start = None
    for y, on in enumerate(active):
        if on and start is None:
            start = y
        elif not on and start is not None:
            raw.append([start, y])
            start = None
    if start is not None:
        raw.append([start, len(active)])
    if not raw:
        return []

    # 高段再切分：密集版面（手寫體印刷、小尺寸照片）中，相鄰譜行之間
    # 的墨點會讓整段連成一塊（實測 IMG_5203 出現 238px 高的合併段，
    # 內含多行數字+歌詞，導致整頁 0 小節）。對過高段以較低的投影
    # 門檻找谷底再切，谷底需連續至少 3 列低墨才切，避免切碎單行。
    split_raw: list[list[int]] = []
    for seg in raw:
        if seg[1] - seg[0] <= 70:
            split_raw.append(seg)
            continue
        valley = rows <= max(1, width * 0.004)
        cur = seg[0]
        y = seg[0]
        run = 0
        while y < seg[1]:
            if valley[y]:
                run += 1
                if run >= 3 and y - run + 1 > cur + 8:
                    split_raw.append([cur, y - run + 1])
                    cur = y + 1
                    run = 0
            else:
                run = 0
            y += 1
        if cur < seg[1]:
            split_raw.append([cur, seg[1]])
    raw = [s for s in split_raw if s[1] - s[0] >= 3]
    if not raw:
        return []

    # 基準高度必須用「墨水量加權」的中位數 —— 一行音符會產生 1～2 條高低音點列，
    # 點列數量常多於真正的內容列，取單純中位數會把基準拉到圓點的高度（約 5px），
    # 於是點列自己升格成核心列，高低音點就永遠接不回數字上。
    # 一列圓點的墨水量只有數字列的幾十分之一，加權後基準一定落在真正的內容列。
    weighted: list[int] = []
    weighted: list[int] = []
    for b in raw:
        h = b[1] - b[0]
        mass = int(rows[b[0] : b[1]].sum())
        weighted.extend([h] * max(1, mass // 50))
    weighted.sort()
    median_h = weighted[len(weighted) // 2] or 1

    # 核心列門檻：簡譜數字列通常 ≥19px，歌詞列 ≤10px。
    # 用 median_h * 0.55（約 11-12px）而非 0.15，把歌詞列降為衛星列，
    # 由後續邏輯掛附到鄰近的簡譜列。門檻上限 24px：基準列高被
    # 和弦圖高帶灌水時（《十年》p3 基準 69px），0.55 倍門檻 37px
    # 會把 33px 高的真數字列降為衛星列而整列遺失。
    core = [
        b
        for b in raw
        if (b[1] - b[0]) >= max(12, min(int(median_h * 0.55), 24))
    ]
    if not core:
        core = [max(raw, key=lambda b: b[1] - b[0])]

    # 合併帶再切分：和弦列＋數字列＋歌詞列在投影上無空白谷底時會黏成
    # 200px+ 的合併帶（《月亮代表我的心》圈號和弦版面實測），整帶被
    # 高列路由吞掉。對高度 >1.7×基準列高者，於投影最深谷底處切分
    # （谷底不必為零墨，列間的相對低墨處即可），遞迴至高度合理。
    def _split_tall(seg: list[int], depth: int = 0) -> list[list[int]]:
        h = seg[1] - seg[0]
        # 門檻 1.3×基準列高：基準列高被合併帶質量灌水時（《月亮》
        # 基準約 130px），1.7× 會讓 214px 合併帶漏切。基準列高
        # 上限 90px：灌水基準（160px）會讓 246px 末列合併帶的
        # 75px 子段被「子段太矮」守衛擋下、整列遺失（《月亮》
        # m29/m30 實測）。
        base_h = min(median_h, 90)
        if depth >= 3 or h <= max(100, int(base_h * 1.3)):
            return [seg]
        lo = seg[0] + int(h * 0.2)
        hi = seg[1] - int(h * 0.2)
        if hi <= lo:
            return [seg]
        smooth = np.convolve(rows.astype(np.float64), np.ones(3) / 3.0, mode="same")
        y = lo + int(np.argmin(smooth[lo:hi]))
        # 谷底判準用相對值：小節線貫穿和弦列/數字列/歌詞列，列間谷底
        # 仍有小節線墨量（絕對門檻永遠不成立，《月亮》實測）；谷底墨量
        # 低於段內峰值 40% 即視為列間分界。
        if smooth[y] > max(width * 0.02, 0.4 * float(smooth[seg[0] : seg[1]].max())):
            return [seg]
        if y - seg[0] < base_h * 0.5 or seg[1] - y < base_h * 0.5:
            return [seg]
        return _split_tall([seg[0], y], depth + 1) + _split_tall([y, seg[1]], depth + 1)

    core = [s for b in core for s in _split_tall(b)]
    # 合併間距 ≤12px 的相鄰核心列：數字本體列與減時線/圓點列之間常有
    # 空白列，兩列各自達核心門檻時會被切成兩列、產出重複音符列。
    # 僅當下方的列墨量明顯較少（衛星列特徵）才合併，避免密集版面中
    # 把真正的下一列（歌詞/下一譜行）併入（5203 實測誤併）。
    merged_core: list[list[int]] = []
    for b in sorted(core):
        if merged_core and b[0] - merged_core[-1][1] <= 12:
            up = merged_core[-1]
            up_mass = int(rows[up[0] : up[1]].sum())
            lo_mass = int(rows[b[0] : b[1]].sum())
            # 衛星列（圓點/減時線）高度遠小於內容列；_split_tall 切出
            # 的真內容列高度接近基準列高，不可被質量比誤併回去
            # （《月亮》和弦+數字+歌詞合併帶實測：切分後又被併回）。
            if lo_mass < up_mass * 0.45 and (b[1] - b[0]) < median_h * 0.6:
                up[1] = b[1]
                continue
        merged_core.append([b[0], b[1]])
    core = merged_core
    sats = [b for b in raw if b not in core]
    bands = [Band(top=b[0], bottom=b[1]) for b in core]

    for s in sats:
        best: Band | None = None
        best_dist: int | None = None
        for bd in bands:
            if s[1] <= bd.top:
                dist = bd.top - s[1]
            elif s[0] >= bd.bottom:
                dist = s[0] - bd.bottom
            else:
                dist = 0
            if best_dist is None or dist < best_dist:
                best, best_dist = bd, dist
        if best is None or best_dist is None or best_dist > best.height * 0.85:
            continue
        best.win_top = min(best.win_top, s[0])
        best.win_bottom = max(best.win_bottom, s[1])

    # 視窗不得侵入相鄰核心列
    for i, bd in enumerate(bands):
        if i > 0:
            bd.win_top = max(bd.win_top, bands[i - 1].bottom + 1)
        if i + 1 < len(bands):
            bd.win_bottom = min(bd.win_bottom, bands[i + 1].top - 1)
        bd.win_top = min(bd.win_top, bd.top)
        bd.win_bottom = max(bd.win_bottom, bd.bottom)

    return bands


def _looks_like_tab(ink: np.ndarray, band: Band) -> bool:
    """判斷是不是吉他六线谱(TAB)。

    TAB 特徵：列內有約 6 條等距、**幾乎貫穿整行寬度**的細橫線（墨水占比高）。
    六线谱水平線會誤導 find_bands 成內容列，這裡識別出來供 analyze_page 跳過。

    判準刻意設嚴，避免誤殺整頁的純簡譜：簡譜的數字／歌詞列墨點是「散佈」的，
    不會讓某一整行接近滿墨；只有真正的水平線才會讓那一行的墨水占比趨近 1。
    """
    h = band.height
    if h <= 0:
        return False
    win = ink[band.win_top : band.win_bottom, :]
    if win.size == 0:
        return False
    w = win.shape[1]
    # 每行墨水占比 → 水平線會讓某幾行接近滿墨（占比高）
    row_ratio = win.sum(axis=1) / float(max(1, w))
    if row_ratio.max() <= 0.3:
        # 沒有任一行接近滿墨 → 不可能是六线谱水平線群
        return False
    # 找「接近滿墨」的行（占比 ≥ 0.55）連續段
    high = row_ratio >= 0.55
    segs = 0
    prev = False
    seg_heights = []
    cur_h = 0
    for v in high:
        if v:
            cur_h += 1
            if not prev:
                segs += 1
        else:
            if cur_h:
                seg_heights.append(cur_h)
            cur_h = 0
        prev = v
    if cur_h:
        seg_heights.append(cur_h)
    # 六线谱：高度夠大、有 ≥5 條接近滿墨的水平線段，且這些線很細（單條 ≤6px）
    # 照片中 TAB 系統高約 55–65px，門檻 45 避免漏判（簡譜列的減時線列
    # 墨占比 <0.55，不會湊滿 5 段，誤殺風險低）。
    if h < 45 or segs < 5:
        return False
    # 線厚上限放寬至 12px：低解析頁放大 3x 後 TAB 線厚可達 9px。
    return all(sh <= 12 for sh in seg_heights[:segs])



def components(mask: np.ndarray, ox: int = 0, oy: int = 0, max_count: int = 600) -> list[Comp]:
    """回傳連通元件（8-鄰接）。只用在單一字團的小視窗，純 Python BFS 已足夠快。"""
    if mask.size == 0 or not mask.any():
        return []
    seen = np.zeros(mask.shape, dtype=bool)
    h, w = mask.shape
    out: list[Comp] = []
    for sy in range(h):
        row = mask[sy]
        if not row.any():
            continue
        for sx in range(w):
            if not row[sx] or seen[sy, sx]:
                continue
            stack = [(sy, sx)]
            seen[sy, sx] = True
            x0 = x1 = sx
            y0 = y1 = sy
            area = 0
            while stack:
                cy, cx = stack.pop()
                area += 1
                if cx < x0:
                    x0 = cx
                elif cx > x1:
                    x1 = cx
                if cy < y0:
                    y0 = cy
                elif cy > y1:
                    y1 = cy
                for ny in (cy - 1, cy, cy + 1):
                    if ny < 0 or ny >= h:
                        continue
                    mrow = mask[ny]
                    srow = seen[ny]
                    for nx in (cx - 1, cx, cx + 1):
                        if 0 <= nx < w and mrow[nx] and not srow[nx]:
                            srow[nx] = True
                            stack.append((ny, nx))
            out.append(Comp(x0 + ox, y0 + oy, x1 + ox, y1 + oy, area))
            if len(out) >= max_count:
                return out
    return out


def column_clusters(ink: np.ndarray, band: Band, min_gap: int) -> list[tuple[int, int]]:
    """在分析視窗內做欄投影，切出彼此分離的字團。"""
    win = ink[band.win_top : band.win_bottom, :]
    cols = win.any(axis=0)
    spans: list[list[int]] = []
    start = None
    gap = 0
    for x, on in enumerate(cols):
        if on:
            if start is None:
                start = x
            gap = 0
        elif start is not None:
            gap += 1
            if gap >= min_gap:
                spans.append([start, x - gap + 1])
                start = None
                gap = 0
    if start is not None:
        spans.append([start, len(cols)])
    return [(a, b) for a, b in spans if b - a >= 2]


# ---------------------------------------------------------------------- OCR


def _tess_env(status: EngineStatus) -> dict:
    env = dict(os.environ)
    # 平行執行多個 Tesseract 子程序時，限制其內部 OpenMP 執行緒，
    # 避免超額訂閱拖慢整體吞吐；不改變辨識輸出（LSTM 推論結果與
    # 執行緒數無關，基準序列驗證相同）。
    env.setdefault("OMP_THREAD_LIMIT", "1")
    if status.tessdata:
        td = Path(status.tessdata)
        env["TESSDATA_PREFIX"] = str(td.parent if td.name == "tessdata" else td)
    return env


def _run_tess(
    status: EngineStatus,
    image: Image.Image,
    png: Path,
    lang: str,
    psm: int,
    whitelist: str | None = None,
) -> tuple[str, float]:
    png.parent.mkdir(parents=True, exist_ok=True)
    image.save(png)
    cmd = [status.path, str(png), "stdout", "-l", lang, "--psm", str(psm)]
    if whitelist:
        cmd += ["-c", "tessedit_char_whitelist=" + whitelist]
    cmd += ["-c", "preserve_interword_spaces=1", "tsv"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, env=_tess_env(status)
        )
    except (OSError, subprocess.SubprocessError):
        return "", 0.0
    if proc.returncode != 0:
        return "", 0.0
    parts: list[str] = []
    confs: list[float] = []
    for row in (proc.stdout or "").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            continue
        text = cols[11].strip()
        if not text or conf < 0:
            continue
        parts.append(text)
        confs.append(conf)
    return " ".join(parts), (sum(confs) / len(confs) if confs else 0.0)


def _run_tess_batch(
    status: EngineStatus,
    images: list[Image.Image],
    tiff: Path,
    lang: str,
    psm: int,
    whitelist: str | None = None,
) -> list[tuple[str, float]]:
    """批次 Tesseract：多張影像存成多頁 TIFF，一次呼叫逐頁辨識。

    逐字子程序呼叫每次約 150–230ms，其中子程序啟動＋語言模型
    載入占大半；多頁 TIFF 只載入一次，逐頁推論約 15ms（60 張
    字形裁切實測：逐張呼叫 10.8 秒 → 批次 0.9 秒，數字與信心
    與逐張呼叫逐一相同——同一引擎對每頁獨立辨識）。回傳與
    images 等長的 [(文字, 信心)]，聚合方式與 _run_tess 相同。
    """
    if not images:
        return []
    tiff.parent.mkdir(parents=True, exist_ok=True)
    pages = [im.convert("L") for im in images]
    pages[0].save(tiff, save_all=True, append_images=pages[1:])
    cmd = [status.path, str(tiff), "stdout", "-l", lang, "--psm", str(psm)]
    if whitelist:
        cmd += ["-c", "tessedit_char_whitelist=" + whitelist]
    cmd += ["-c", "preserve_interword_spaces=1", "tsv"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=600, env=_tess_env(status)
        )
    except (OSError, subprocess.SubprocessError):
        return [("", 0.0)] * len(images)
    if proc.returncode != 0:
        return [("", 0.0)] * len(images)
    per_page: dict[int, tuple[list[str], list[float]]] = {}
    for row in (proc.stdout or "").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        try:
            page = int(cols[1])
            conf = float(cols[10])
        except ValueError:
            continue
        text = cols[11].strip()
        if not text or conf < 0:
            continue
        parts, confs = per_page.setdefault(page, ([], []))
        parts.append(text)
        confs.append(conf)
    out: list[tuple[str, float]] = []
    for page in range(1, len(images) + 1):
        parts, confs = per_page.get(page, ([], []))
        out.append((" ".join(parts), (sum(confs) / len(confs) if confs else 0.0)))
    return out


LYRIC_NOISE = set("“”‘’\"'`´~^*_|\\/<>[]{}()＂＇｀＊＿｜")


# 只放**真正的版權用語**。「分享」「收藏」「所有」「轉載」這類詞在歌詞裡很常見
# （「所有的星光都收藏起來」就會被誤判），誤刪使用者的歌詞比漏刪浮水印嚴重得多。
WATERMARK_HINTS = (
    "僅供", "仅供", "個人學習", "个人学习", "歡迎轉載", "欢迎转载",
    "篡改", "必究", "版權", "版权", "侵權", "侵权",
    "曲譜網", "曲谱网", "製譜", "制谱", "打譜", "打谱",
    "copyright", "all rights", "reserved",
)
WATERMARK_URL = re.compile(r"(https?://|www\.|\.com|\.cn|\.net|\.tw)", re.I)


def _is_watermark(text: str) -> bool:
    """判斷是不是頁面浮水印／版權聲明，而不是歌詞。

    曲譜網站下載的譜常有「僅供個人學習使用,歡迎轉載、分享、收藏,篡改必究!」
    這類頁尾文字。它會被當成歌詞列，再被切成一個字一個小節塞進譜裡。

    判準刻意設嚴：**要命中兩個以上關鍵詞，或含網址**。只中一個不算 ——
    「分享」「所有」「收藏」單獨出現在真正的歌詞裡完全正常，不能誤刪使用者的內容。
    """
    low = (text or "").lower()
    if WATERMARK_URL.search(low):
        return True
    return sum(1 for k in WATERMARK_HINTS if k in low) >= 2


def _clean_lyric(text: str) -> str:
    """濾掉字距造成的標點雜訊。

    簡譜歌詞每個字要對準一個音符，字距被拉得很寬，Tesseract 會在空隙裡
    憑空補出 `“` `\'` `~` 這類標點。歌詞列的內容幾乎都是漢字，
    因此把「不含漢字、只有一個字元、且是標點」的 token 直接丟掉。
    """
    keep = []
    for tok in (text or "").split():
        if CJK.search(tok):
            keep.append(tok)
            continue
        if len(tok) <= 1 and tok in LYRIC_NOISE:
            continue
        keep.append(tok)
    return " ".join(keep)


def _split_ink_rows(img: Image.Image) -> list[Image.Image]:
    """依水平墨投影把影像切成文字子列（多段歌詞逐段辨識用）。

    空列間距 ≥3px 且子列高 ≥8px 者成段；無墨或僅一段時回傳原圖。
    """
    arr = np.asarray(img.convert("L")) < 180
    if not arr.any():
        return [img]
    # 以列墨數谷底切分：殘餘傾斜使多段歌詞列在投影上重疊，
    # 無全空列；谷底（墨數 < 寬度 0.5%）仍可分段。
    counts = arr.sum(axis=1)
    valley = counts <= max(3, int(img.width * 0.01))
    spans: list[tuple[int, int]] = []
    start = None
    gap = 0
    for y, is_valley in enumerate(valley):
        if not is_valley:
            if start is None:
                start = y
            gap = 0
        elif start is not None:
            gap += 1
            if gap >= 2:
                spans.append((start, y - gap + 1))
                start = None
                gap = 0
    if start is not None:
        spans.append((start, len(valley)))
    spans = [(a, b) for a, b in spans if b - a >= 8]
    if len(spans) <= 1:
        return [img]
    return [img.crop((0, max(0, a - 2), img.width, min(img.height, b + 2))) for a, b in spans]


def _lyric_ocr(
    status: EngineStatus,
    img: Image.Image,
    band: Band,
    page_w: int,
    png: Path,
    lang: str,
    executor: ThreadPoolExecutor | None = None,
) -> tuple[str, float]:
    """歌詞列辨識：放大版與原尺寸各讀一次，取漢字較多者。

    放大到 48px 通常較準，但小字級掃描件放大後模糊，反而會漏字或吐雜訊；
    原尺寸有時又整列讀不到。實測沒有一種前處理穩定勝出（放大 92%／原尺寸
    58%，但原尺寸的輸出較乾淨），所以兩種都跑，用「漢字數優先、信心值次之」
    挑選。歌詞列數不多，多一次辨識的成本可以接受。

    注意：**不要對歌詞做二值化或更大倍率的放大**，實測會從 96% 掉到 62%。
    """
    pad = max(2, int(band.height * 0.12))
    core = img.crop(
        (0, max(0, band.top - pad), page_w, min(img.height, band.bottom + pad))
    )
    # 歌詞主路徑為 _attach_rapidocr_lyrics 的逐區逐段 RapidOCR
    # （在本函式之後覆蓋歌詞列）；此處維持 Tesseract 雙變體作為
    # RapidOCR 不可用時的備援，避免逐列重複 OCR 拖慢整頁。
    variants = (_crop_band(img, band, page_w), core)
    # 兩種前處理互相獨立，平行執行後依原順序取捨（同分保留先者，
    # 與串行版結果相同）。
    if executor is not None:
        futs = [
            executor.submit(
                _run_tess, status, im, png.with_name(png.stem + "-%d.png" % idx), lang, 7
            )
            for idx, im in enumerate(variants)
        ]
        raw_results = [f.result() for f in futs]
    else:
        raw_results = [
            _run_tess(status, im, png.with_name(png.stem + "-%d.png" % idx), lang, 7)
            for idx, im in enumerate(variants)
        ]
    best: tuple[int, float, str] = (-1, -1.0, "")
    for text, conf in raw_results:
        text = _clean_lyric(text)
        cjk = len(CJK.findall(text))
        if (cjk, conf) > (best[0], best[1]):
            best = (cjk, conf, text)
    return best[2], max(0.0, best[1])


def looks_like_lyrics(
    status: EngineStatus,
    img: Image.Image,
    band: Band,
    page_w: int,
    row: "RowGeom",
    png: Path,
    lyric_lang: str,
    executor: ThreadPoolExecutor | None = None,
) -> tuple[bool, str, float]:
    """判斷這一列是歌詞還是音符：中文模型的結果 + 幾何否決權。

    單靠幾何不可靠：漢字的筆畫可能是分離的，有些筆畫瘦高像小節線、有些細寬像
    減時線，實測會把「星光落在窗前」誤讀成一堆音符。

    但單靠中文模型也不可靠：對著一列數字，chi_tra 會硬湊出漢字。實測一列
    8 個數字被讀成「說 1 說 史 說 2 DD 6」，漢字占 44%，就通過了原本
    「≥40% 漢字」的門檻，整列音符因此被當成歌詞丟掉。

    所以兩者都要用：
    1. 幾何若**強烈**顯示是等寬的單字元（字團寬比 < 0.75 且每團元件 < 1.20），
       直接判定音符列，不理中文模型說什麼 —— 漢字不可能這麼窄又這麼單純。
    2. 否則才看中文模型，且漢字占比門檻提高到 60%。真正的歌詞列幾乎全是漢字
       （實測 100%），44% 這種比例只會出現在誤讀。

    未安裝中文語言包時回傳 `(False, "", 0.0)`，由呼叫方改用幾何備援規則。
    """
    if lyric_lang == "eng":
        return False, "", 0.0
    # 字團寬比 <0.75 是數字列的強特徵（漢字接近 1.0）；每團元件數
    # 門檻放寬到 2.6：簡譜列的連音線/減時線會併入字團拉高元件數，
    # 原 1.20 門檻會讓含連音線的真數字列失去幾何否決權。
    if row.text_score < NOTE_MAX_WIDTH_RATIO and row.comps_per_cluster < 2.6:
        return False, "", 0.0
    text, conf = _lyric_ocr(status, img, band, page_w, png, lyric_lang, executor)
    return _lyric_verdict(text, conf)


def _lyric_verdict(text: str, conf: float) -> tuple[bool, str, float]:
    """由歌詞 OCR 文字判定是否為歌詞列（漢字占比＋浮水印過濾）。"""
    letters = [c for c in text if not c.isspace()]
    if not letters:
        return False, text, conf
    if _is_watermark(text):
        return False, "", 0.0
    cjk = [c for c in letters if CJK.match(c)]
    return (len(cjk) >= 1 and len(cjk) >= len(letters) * LYRIC_MIN_CJK_RATIO), text, conf


def pick_lyric_lang(status: EngineStatus) -> str:
    """歌詞只用一種中文模型；chi_tra 與 chi_sim 併用會互相拉低準確度。"""
    for cand in ("chi_tra", "chi_sim"):
        if cand in status.languages:
            return cand
    return "eng"


def pick_digit_lang(status: EngineStatus) -> str:
    return "eng" if "eng" in status.languages else (status.languages[:1] or ["eng"])[0]


def _cnn_decision(norm: np.ndarray | None) -> tuple[str, tuple[str, float], bool]:
    """CNN 逐字裁決：回傳 (動作, (最佳數字, 機率), 是否可疑)。

    動作：accept=直接採用 CNN 數字；reject=非數字字形回空；
    tess=退回 Tesseract＋模板路徑。
    接受門檻機率 ≥0.50（原 0.60）：TAB 基準實測機率 0.50–0.60 的
    字形與完整路徑結果一致率 94%，且接受信心 50–60 低於整列對齊
    的覆寫門檻 75，整列證據不同時仍可糾正；機率 0.40–0.50 一致率
    90% 但樣本外風險較高，不放寬。可疑（reject 0.65–0.88）不接受。
    """
    if norm is None:
        return "tess", ("", 0.0), False
    try:
        from app.omr.digit_cnn import cnn_digit_from_norm

        got = cnn_digit_from_norm(norm)
    except Exception:
        got = None
    if got is None:
        return "tess", ("", 0.0), False
    d, prob, reject = got
    # reject 僅在極高信心時直接回空；中度 reject 標記可疑，
    # 退回 Tesseract 路徑但要求更強證據才接受（實測直接回空
    # 誤殺真數字造成漏檢；完全放行則 TAB 殘片誤檢上升）。
    if reject >= 0.88 and reject > prob:
        return "reject", (d, prob), False
    suspect = reject >= 0.65 and reject > prob
    if prob >= 0.50 and prob > reject:
        return "accept", (d, prob), suspect
    return "tess", (d, prob), suspect


def _glyph_crop_bin(img: Image.Image, comp: Comp, ink: np.ndarray | None) -> Image.Image:
    """逐字辨識裁切：只保留數字本體筆畫（白底黑字），放大至高 ≥64。

    灰階裁切會把減時線、連音線、高低音點一起送進 Tesseract，
    是逐字辨識大量失敗（?）的主因。改以 ink 遮罩只留數字元件
    本身的像素。批次辨識與逐字辨識共用同一裁切。
    """
    pad = max(4, int(comp.h * 0.30))
    pad_y = max(pad, int(comp.h * 0.70))  # 元件可能被遮罩切半，垂直多留
    x0 = max(0, comp.x0 - pad)
    y0 = max(0, comp.y0 - pad_y)
    x1 = min(img.width, comp.x1 + 1 + pad)
    y1 = min(img.height, comp.y1 + 1 + pad_y)
    if ink is not None:
        sub = ink[y0:y1, x0:x1]
        # 只保留與目標元件重疊的連通元件，去除減時線/連音線/圓點
        keep = np.zeros(sub.shape, dtype=bool)
        for c in components(sub, ox=x0, oy=y0):
            if c.x0 <= comp.x1 and c.x1 >= comp.x0 and c.y0 <= comp.y1 and c.y1 >= comp.y0:
                keep[c.y0 - y0 : c.y1 - y0 + 1, c.x0 - x0 : c.x1 - x0 + 1] |= sub[
                    c.y0 - y0 : c.y1 - y0 + 1, c.x0 - x0 : c.x1 - x0 + 1
                ]
        if keep.any():
            arr = np.where(_strip_line_rows(keep), 0, 255).astype(np.uint8)
            crop_bin = Image.fromarray(arr, mode="L")
        else:
            crop_bin = img.crop((x0, y0, x1, y1)).convert("L")
    else:
        crop = img.crop((x0, y0, x1, y1))
        import PIL.ImageOps as _ImageOps

        try:
            crop_bin = _ImageOps.autocontrast(crop.convert("L"), cutoff=2)
            crop_bin = crop_bin.point(lambda px: 0 if px > 128 else 255, mode="1")
        except Exception:
            crop_bin = crop
    if crop_bin.height < 64:
        scale = max(1, int(round(64.0 / max(1, crop_bin.height))))
        crop_bin = crop_bin.resize(
            (crop_bin.width * scale, crop_bin.height * scale), Image.LANCZOS
        )
    return crop_bin


def _align_sequences(
    glyph_seq: list[str], strip_digits: list[str]
) -> tuple[dict[int, str], dict[int, list[str]]]:
    """把整列 OCR 數字序列對齊到字形位置。

    回傳 (mapping, insertions)：mapping 為字形索引→整列數字；
    insertions 為字形索引→應插入其前的整列數字（字形黏連漏檢）。
    對齊成本：相同=0、字形未辨識（空）=0.3、衝突=1、插入/刪除=1。
    """
    n, m = len(glyph_seq), len(strip_digits)
    INF = float("inf")
    dp = [[INF] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for i in range(1, n + 1):
        dp[i][0] = dp[i - 1][0] + 1
    for j in range(1, m + 1):
        dp[0][j] = dp[0][j - 1] + 1
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            gch = glyph_seq[i - 1]
            sub_cost = 0.0 if gch == strip_digits[j - 1] else (0.3 if not gch else 1.0)
            dp[i][j] = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + sub_cost)
    i, j = n, m
    mapping: dict[int, str] = {}
    insertions: dict[int, list[str]] = {}
    while i > 0 and j > 0:
        gch = glyph_seq[i - 1]
        sub_cost = 0.0 if gch == strip_digits[j - 1] else (0.3 if not gch else 1.0)
        if abs(dp[i][j] - (dp[i - 1][j - 1] + sub_cost)) < 1e-9:
            mapping[i - 1] = strip_digits[j - 1]
            i -= 1
            j -= 1
        elif abs(dp[i][j] - (dp[i - 1][j] + 1)) < 1e-9:
            i -= 1
        else:
            insertions.setdefault(i, []).insert(0, strip_digits[j - 1])
            j -= 1
    while j > 0:
        insertions.setdefault(0, []).insert(0, strip_digits[j - 1])
        j -= 1
    return mapping, insertions


def _best_from_tess(
    psm10: tuple[str, float], psm8: tuple[str, float] | None
) -> tuple[str, float]:
    """由 psm 10/8 結果取最佳數字候選（信心高者）。"""
    best: tuple[str, float] = ("", 0.0)
    for item in (psm10, psm8):
        if item is None:
            continue
        text, conf = item
        ch = _first_digit(text)
        if ch and conf > best[1]:
            best = (ch, conf)
    return best


def _psm8_needed(
    best: tuple[str, float],
    td: str,
    ts: float,
    strip_hint: str | None,
) -> bool:
    """是否需要 psm 8 補辨識（短路條件見 _finalize_digit 說明）。"""
    if best[0] and best[1] >= 85.0:
        return False
    strip_agree = (
        strip_hint is not None
        and best[0] == strip_hint
        and best[1] >= 50.0
        and (ts < 0.55 or td == best[0])
    )
    return not strip_agree


def _template_outcome(
    best: tuple[str, float], td: str, ts: float, cnn_suspect: bool
) -> tuple[str, float] | None:
    """模板補強裁決：回傳最終結果或 None（不採用模板）。"""
    if td and ts >= 0.55 and (not best[0] or best[1] < 75.0 or ts >= 0.80):
        if cnn_suspect and ts < 0.80 and best[1] < 85.0:
            return "", 0.0
        return td, max(best[1], ts * 100.0)
    return None


def _rescue_outcome(
    best: tuple[str, float],
    ts: float,
    cnn_suspect: bool,
    nowl: tuple[str, float] | None,
    cnn_best: tuple[str, float],
) -> tuple[str, float]:
    """模板未裁決時：最佳候選守衛 → 放寬救援 → CNN 救援。"""
    if best[0]:
        if cnn_suspect and best[1] < 85.0 and ts < 0.80:
            return "", 0.0
        return best
    if nowl is not None:
        text2, conf2 = nowl
        ch = _first_digit(text2)
        if ch:
            return ch, conf2 * 0.8
        for raw in (text2 or "").strip():
            if raw in CONFUSION:
                return CONFUSION[raw], conf2 * 0.5
    # CNN 救援：Tesseract 與模板皆無結果時，採 CNN 機率 >= 0.4 的最佳數字
    if cnn_best[0] and cnn_best[1] >= 0.40:
        return cnn_best[0], cnn_best[1] * 100.0
    return "", 0.0


def _finalize_digit(
    status: EngineStatus,
    img: Image.Image,
    comp: Comp,
    work: Path,
    tag: str,
    lang: str,
    ink: np.ndarray | None,
    norm: np.ndarray | None,
    cnn_best: tuple[str, float],
    cnn_suspect: bool,
    strip_hint: str | None = None,
) -> tuple[str, float]:
    """CNN 未直接裁決的字形：逐字 Tesseract＋模板＋救援。

    strip_hint 為整列 OCR 對齊到此字形的數字（無對齊時 None）。
    psm 8 短路（兩種情形，皆不改變最終數字）：
    1. psm 10 已高信心（≥85）：TAB 基準實測 psm 8 僅在 psm 10
       信心 0 時改變最佳數字；≥85 時數字相同、信心差 ≤4，
       不跨下游門檻（60/75/85）。
    2. psm 10 數字與整列對齊數字一致且信心 ≥50，且模板不反對
       （ts<0.55 或模板數字相同）：psm 8 至多提高信心，數字不變；
       整列映射本就以整列數字為準，可疑字形被守衛回空後映射
       亦補回同一數字。
    """
    crop_bin = _glyph_crop_bin(img, comp, ink)
    png = work / ("g-%s.png" % tag)
    # 模板先算（便宜），供 psm 8 短路判定與後段補強共用
    td, ts = "", 0.0
    if ink is not None:
        td, ts = _template_from_norm(norm)
    psm10 = _run_tess(status, crop_bin, png, lang, 10, DIGITS)
    best = _best_from_tess(psm10, None)
    psm8 = None
    if _psm8_needed(best, td, ts, strip_hint):
        psm8 = _run_tess(status, crop_bin, png, lang, 8, DIGITS)
        best = _best_from_tess(psm10, psm8)
    # 模板比對補強：Tesseract 低信心或與模板高分結果衝突時採模板
    if ink is not None:
        outcome = _template_outcome(best, td, ts, cnn_suspect)
        if outcome is not None:
            return outcome
    nowl = None
    if not best[0]:
        nowl = _run_tess(status, crop_bin, png, lang, 10, None)
    return _rescue_outcome(best, ts, cnn_suspect, nowl, cnn_best)


def recognize_digit(
    status: EngineStatus,
    img: Image.Image,
    comp: Comp,
    work: Path,
    tag: str,
    lang: str,
    ink: np.ndarray | None = None,
) -> tuple[str, float]:
    """單一數字辨識：CNN 優先裁決，其餘走 Tesseract＋模板路徑。

    CNN 分類器（models/jianpu_digit_cnn.onnx）高信心直接採用
    （同時短路 Tesseract 逐字呼叫）；reject 高信心視為非數字
    字形回傳空；其餘情況退回 Tesseract＋模板路徑，最後再以
    CNN 結果救援空結果。裁切只保留數字本體筆畫（見
    _glyph_crop_bin），避免減時線/連音線干擾逐字辨識。
    """
    # 正規化遮罩只算一次，CNN 與模板共用（原各算一次連通元件）。
    norm = _glyph_norm(ink, comp) if ink is not None else None
    action, cnn_best, cnn_suspect = _cnn_decision(norm)
    if action == "reject":
        return "", 0.0
    if action == "accept":
        return cnn_best[0], cnn_best[1] * 100.0
    return _finalize_digit(
        status, img, comp, work, tag, lang, ink, norm, cnn_best, cnn_suspect
    )


def _first_digit(text: str) -> str:
    for ch in (text or "").strip():
        if ch in DIGITS:
            return ch
    return ""


# ------------------------------------------------------- 模板數字分類器
# Tesseract psm 10 對 16–20px 斜體數字失敗率高；印刷簡譜數字字形
# 高度一致，以多字型模板比對（正規化互相關）補強低信心逐字結果。

_TEMPLATE_CACHE: dict[str, list[np.ndarray]] | None = None
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_W, _TEMPLATE_H = 20, 28


def _glyph_norm(ink: np.ndarray, comp: Comp) -> np.ndarray | None:
    """字形正規化遮罩（28x20）：只保留目標元件、去上下橫線。

    CNN（digit_cnn.glyph_norm）與模板比對共用同一正規化；
    recognize_digit 算一次後兩路重用，避免重複連通元件分析。
    """
    sub = ink[comp.y0 : comp.y1 + 1, comp.x0 : comp.x1 + 1]
    keep = np.zeros(sub.shape, dtype=bool)
    for c in components(sub, ox=comp.x0, oy=comp.y0):
        if c.x0 <= comp.x1 and c.x1 >= comp.x0 and c.y0 <= comp.y1 and c.y1 >= comp.y0:
            keep[c.y0 - comp.y0 : c.y1 - comp.y0 + 1, c.x0 - comp.x0 : c.x1 - comp.x0 + 1] |= sub[
                c.y0 - comp.y0 : c.y1 - comp.y0 + 1, c.x0 - comp.x0 : c.x1 - comp.x0 + 1
            ]
    return _normalize_glyph_mask(_strip_line_rows(keep))


def _strip_line_rows(mask: np.ndarray) -> np.ndarray:
    """移除字形遮罩上下緣的橫線列（減時線/連音線與數字相連時）。

    減時線與數字底部相連會併入同一連通元件，模板比對與 Tesseract
    都會被橫線干擾。底部/頂部連續高填充列（>60%）視為橫線移除。
    """
    m = mask.copy()
    h = m.shape[0]
    if h < 6:
        return m
    fill = m.mean(axis=1)
    # 頂部最多移除 2 列：連音線是細線（1–2 列），數字 7 的頂橫是字形本體
    # （約 4–5 列），無上限移除會把 7 的頂橫整段切掉而誤判為 1。
    y = h - 1
    stripped = 0
    while y > h // 2 and fill[y] > 0.6 and stripped < 4:
        m[y, :] = False
        y -= 1
        stripped += 1
    y = 0
    stripped = 0
    while y < h // 2 and fill[y] > 0.6 and stripped < 2:
        m[y, :] = False
        y += 1
        stripped += 1
    return m


def _normalize_glyph_mask(mask: np.ndarray) -> np.ndarray | None:
    ys, xs = np.nonzero(mask)
    if len(ys) < 8:
        return None
    sub = mask[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1].astype(np.float32)
    h, w = sub.shape
    scale = min(_TEMPLATE_W / w, _TEMPLATE_H / h)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    im = Image.fromarray((sub * 255).astype(np.uint8)).resize((nw, nh), Image.BILINEAR)
    canvas = np.zeros((_TEMPLATE_H, _TEMPLATE_W), dtype=np.float32)
    y0 = (_TEMPLATE_H - nh) // 2
    x0 = (_TEMPLATE_W - nw) // 2
    canvas[y0 : y0 + nh, x0 : x0 + nw] = np.asarray(im, dtype=np.float32) / 255.0
    return canvas


def _digit_templates() -> dict[str, list[np.ndarray]]:
    global _TEMPLATE_CACHE
    if _TEMPLATE_CACHE is not None:
        return _TEMPLATE_CACHE
    with _TEMPLATE_LOCK:
        if _TEMPLATE_CACHE is not None:
            return _TEMPLATE_CACHE
        return _build_digit_templates()


def _build_digit_templates() -> dict[str, list[np.ndarray]]:
    global _TEMPLATE_CACHE
    from PIL import ImageDraw, ImageFont

    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf",
    ]
    templates: dict[str, list[np.ndarray]] = {d: [] for d in DIGITS}
    for path in font_paths:
        if not Path(path).exists():
            continue
        try:
            font = ImageFont.truetype(path, 48)
        except Exception:
            continue
        for d in DIGITS:
            im = Image.new("L", (48, 64), 0)
            ImageDraw.Draw(im).text((8, 4), d, fill=255, font=font)
            norm = _normalize_glyph_mask(np.asarray(im) > 80)
            if norm is not None:
                templates[d].append(norm)
            # 斜體切變變體（簡譜常用斜體數字）
            shear = im.transform(im.size, Image.AFFINE, (1, 0.22, -6, 0, 1, 0), fillcolor=0)
            norm2 = _normalize_glyph_mask(np.asarray(shear) > 80)
            if norm2 is not None:
                templates[d].append(norm2)
    _TEMPLATE_CACHE = templates
    return templates


def _template_from_norm(norm: np.ndarray | None) -> tuple[str, float]:
    """以已正規化的字形遮罩做模板比對，回傳 (數字, 分數 0–1)。"""
    if norm is None:
        return "", 0.0
    best_d, best_s = "", 0.0
    for d, tpls in _digit_templates().items():
        for tpl in tpls:
            inter = float(np.minimum(norm, tpl).sum())
            union = float(np.maximum(norm, tpl).sum())
            score = inter / union if union > 0 else 0.0
            if score > best_s:
                best_d, best_s = d, score
    return best_d, best_s


def template_digit(ink: np.ndarray, comp: Comp) -> tuple[str, float]:
    """以模板比對辨識單一數字字形，回傳 (數字, 分數 0–1)。"""
    return _template_from_norm(_glyph_norm(ink, comp))


# ------------------------------------------------------- 字團 → 音符 token


@dataclass
class Metrics:
    """以數字本身推算的列尺寸。

    **不能用投影列的下緣當數字基線**：小節線很高，會把整條列的下緣
    撐到減時線下面，於是減時線反而落在「列中段」被誤讀成延音線。
    改用數字字形的中位下緣作為基線後，兩者就能穩定區分。
    """

    base: float  # 數字基線（中位 y1）
    dh: float  # 數字高度（中位）


def _metrics(comps: list[Comp], band: Band) -> Metrics:
    # 基線/字高只取與 band 核心列重疊的元件：擴展窗常涵蓋相鄰
    # 音符列（照片列距約 30px），若以全窗元件算基線，基線會落在
    # 相鄰列，本列數字全被垂直位置排除誤殺（IMG_5699 實測）。
    core = [c for c in comps if c.y1 >= band.top and c.y0 <= band.bottom]
    cand = [
        c
        for c in (core or comps)
        if c.h >= band.height * 0.25 and 0.25 <= c.w / float(max(1, c.h)) <= 1.6
    ]
    if not cand:
        return Metrics(base=float(band.bottom), dh=float(max(1, band.height)))
    # 同理，cand 裡混著數字與圓點時中位數會被圓點拉低，導致圓點通過
    # 「主字形」門檻被當成數字送去 OCR。先用上四分位高度定出數字的尺度，
    # 再只用接近該尺度的元件算中位數。
    desc = sorted((c.h for c in cand), reverse=True)
    ref = desc[len(desc) // 4] or 1
    solid = [c for c in cand if c.h >= ref * 0.6] or cand
    hs = sorted(c.h for c in solid)
    ys = sorted(c.y1 for c in solid)
    return Metrics(base=float(ys[len(ys) // 2]), dh=float(hs[len(hs) // 2] or 1))


@dataclass
class RowGeom:
    """一條列的幾何分析結果。"""

    glyphs: list[Glyph]
    met: Metrics
    cluster_w: list[int]
    bar_candidates: list[tuple[int, int]] = field(default_factory=list)
    tab_cols: list[float] = field(default_factory=list)
    tab_main_cols: list[float] = field(default_factory=list)

    @property
    def text_score(self) -> float:
        """字團寬度 / 字高。漢字接近 1.0，阿拉伯數字約 0.6。

        不能拿單一連通元件的寬高比來判斷漢字 —— 很多漢字的筆畫本身
        就是分離的（例如「水」「小」），每個筆畫都細長，會被誤判成數字。
        改看「字團」的寬度就穩定了。
        """
        if not self.cluster_w or self.met.dh <= 0:
            return 0.0
        ws = sorted(self.cluster_w)
        return ws[len(ws) // 2] / self.met.dh

    @property
    def comps_per_cluster(self) -> float:
        """每個字團的主字形數。漢字筆畫多（≥ 1.8），簡譜數字接近 1.0。"""
        if not self.cluster_w:
            return 0.0
        return len(self.glyphs) / float(len(self.cluster_w))


def _barline_candidates(ink: np.ndarray, band: Band, met: Metrics) -> list[tuple[int, int]]:
    """小節線專用偵測：垂直投影＋延伸區連續性。

    簡譜小節線的特徵：窄、垂直貫穿數字區、且向上延伸到數字頂端之上
    （進入連音線區）。數字「1」只佔數字區；連音線雖在數字上方，但與
    數字頂端之間有空白列，不連續。故候選欄須同時滿足：
    (a) 數字區欄墨覆蓋率 ≥0.85；(b) 數字頂端正上方 4 列內有墨（連續）；
    (c) 頂端上方 0.25*dh 以外仍有 ≥2 列墨（延伸夠高）。
    候選寬度上限 0.38*dh；候選間距 <2.2*dh 者視為 TAB 譜線莖等
    密集垂直結構，整批放棄（回傳空，退回舊幾何規則）。
    """
    dh = met.dh
    if dh < 6:
        return []
    digit_top = int(round(met.base - dh))
    base = int(round(met.base))
    ext = int(round(dh * 0.95))
    y0 = max(0, digit_top - ext)
    # 延伸判準：小節線上下皆延伸出數字區（上方 ≥3px、下方至基線
    # 下 ≥3 列）；數字「1」旗標僅高出約 6px 且底部止於基線，只看
    # 上方延伸會把「1」誤判小節線（《十年》p3 實測），只看寬延伸
    # 區又會被和弦圈弧段污染（《月亮》實測），故上下延伸並用。
    up_rows = ink[max(0, digit_top - max(8, int(dh * 0.25))) : max(0, digit_top - 3)]
    up_strong_rows = ink[
        max(0, digit_top - max(12, int(dh * 0.4))) : max(0, digit_top - 5)
    ]
    adj_rows = ink[max(0, digit_top - 4) : digit_top]
    zone = ink[digit_top : base + 1]
    # 下方延伸區自基線下 6px 起算：小節線延伸至基線下 8px 以上，
    # 數字「1」莖底止於基線；減時線（基線下 4–13px）以窄欄判準
    # 排除（見 below_ok）。
    below_rows = ink[base + 6 : base + 6 + max(7, int(dh * 0.3))]
    if up_rows.shape[0] < 1 or adj_rows.shape[0] < 1 or zone.shape[0] < 3:
        return []
    up_cnt = up_rows.sum(axis=0)
    up_strong = (
        up_strong_rows.sum(axis=0)
        if up_strong_rows.shape[0]
        else np.zeros_like(up_cnt)
    )
    adj = adj_rows.any(axis=0)
    cov = zone.mean(axis=0)
    below_cnt = below_rows.sum(axis=0) if below_rows.shape[0] else np.zeros_like(up_cnt)
    # 下方延伸須為窄欄（小節線本體）：減時線在下方區形成寬墨帶，
    # 「1」莖欄會借減時線墨通過下方延伸判準（《十年》p3 實測），
    # 故下方墨欄寬 >12px 者不計延伸。
    below_ok = np.zeros_like(below_cnt, dtype=bool)
    bx = 0
    while bx < len(below_cnt):
        if below_cnt[bx] >= 3:
            bx0 = bx
            while bx < len(below_cnt) and below_cnt[bx] >= 3:
                bx += 1
            if bx - bx0 <= 12:
                below_ok[bx0:bx] = True
        else:
            bx += 1
    # 上方強延伸同理須為窄欄：高音點在延伸區形成寬墨團（約 10px），
    # 小節線本體僅 3–5px（《十年》p3 高音「1」實測）。
    up_strong_ok = np.zeros_like(up_strong, dtype=bool)
    bx = 0
    while bx < len(up_strong):
        if up_strong[bx] >= 2:
            bx0 = bx
            while bx < len(up_strong) and up_strong[bx] >= 2:
                bx += 1
            if bx - bx0 <= 8:
                up_strong_ok[bx0:bx] = True
        else:
            bx += 1
    # 下方連續性：小節線墨連續貫穿基線下 1–6 列；數字「1」莖底
    # 止於基線、與減時線之間有空白列，連續性不成立。
    below_cont = (
        ink[base + 1 : base + 7].all(axis=0)
        if ink.shape[0] >= base + 7
        else np.zeros_like(adj)
    )
    # 頂部窄欄：無延伸的短小節線在數字區頂部 8 列僅 3–5px 寬；
    # 數字「1」旗標在莖左側有三角墨（頂部列莖左 8px 內有墨），
    # 「7」橫筆在頂部形成寬墨帶，皆可排除。
    top_cnt = ink[digit_top : digit_top + 8].sum(axis=0)
    top_narrow = np.zeros_like(adj)
    bx = 0
    while bx < len(top_cnt):
        if top_cnt[bx] >= 6:
            bx0 = bx
            while bx < len(top_cnt) and top_cnt[bx] >= 6:
                bx += 1
            if bx - bx0 <= 6:
                top_narrow[bx0:bx] = True
        else:
            bx += 1
    cand = (cov >= 0.85) & (
        below_cont | ((up_cnt >= 2) & adj & (below_ok | up_strong_ok))
    )
    out: list[tuple[int, int]] = []
    x = 0
    width = len(cand)
    while x < width:
        if cand[x]:
            x0 = x
            while x < width and (cand[x] or (x + 1 < width and cand[x + 1])):
                x += 1
            x1 = x - 1
            if x1 - x0 + 1 <= max(5, int(dh * 0.38)):
                # 旗標排除：數字「1」旗標三角墨位於莖左上方延伸區；
                # 真小節線左側延伸區無墨（鄰近數字頂端在數字區內）。
                # 高「1」旗標與莖欄黏連時幾何判準會誤放行（《十年》
                # p3 實測 x641/815/1225 假小節線）。
                flag_ink = 0
                if x0 >= 3:
                    flag_ink = int(
                        ink[
                            max(0, digit_top - 14) : max(0, digit_top - 2),
                            max(0, x0 - 10) : x0 - 1,
                        ].sum()
                    )
                if flag_ink < 6:
                    out.append((x0, x1))
        x += 1
    # 間距守衛：真小節線間距至少約 2 個數字寬；密集候選多為 TAB 莖
    if len(out) >= 3:
        gaps = [out[i + 1][0] - out[i][1] for i in range(len(out) - 1)]
        if sorted(gaps)[len(gaps) // 2] < dh * 2.2:
            return []
    return out


def _split_wide_comp(ink: np.ndarray, comp: Comp, met: Metrics) -> list[Comp] | None:
    """拆分被減時線黏連的數字對元件。

    密集八分音符列中，減時線與數字底部相連，兩個數字＋減時線成為
    單一元件（寬約 2 倍數字寬），逐字辨識必然失敗。拆法：只看元件
    上部 72% 列（數字本體區，避開底部減時線）的欄投影，在谷底欄
    切開；切開後重新計算連通元件，減時線自然成為獨立元件供
    _assign_marks 指派。找不到可信谷底時回傳 None（不拆）。
    """
    dh = met.dh
    if comp.w < max(12, int(dh * 0.78)) or comp.h < dh * 0.7:
        return None
    sub = ink[comp.y0 : comp.y1 + 1, comp.x0 : comp.x1 + 1]
    body_rows = max(3, int(comp.h * 0.72))
    proj = sub[:body_rows].sum(axis=0)
    valley_max = max(1, int(body_rows * 0.18))
    peak_min = body_rows * 0.4
    min_part = max(4, int(dh * 0.26))
    splits: list[int] = []
    x = 0
    while x < comp.w:
        if proj[x] <= valley_max:
            x0 = x
            while x < comp.w and proj[x] <= valley_max:
                x += 1
            x1 = x - 1
            # 真數字間隙在本體列有全空欄；數字內部谷底（如「3」中段）
            # 仍有筆畫墨點。要求谷底含全空欄且寬 ≥2，避免誤拆單一數字。
            true_gap = x1 - x0 + 1 >= 2 and int(proj[x0 : x1 + 1].min()) == 0
            left_ok = x0 >= min_part and proj[:x0].max(initial=0) >= peak_min
            right_ok = comp.w - x1 - 1 >= min_part and proj[x1 + 1 :].max(initial=0) >= peak_min
            if true_gap and left_ok and right_ok:
                splits.append((x0 + x1) // 2)
        else:
            x += 1
    if not splits:
        return None
    # 每段寬度仍須合理（避免把單一寬數字如「4」誤拆成碎片）
    bounds = [-1] + splits + [comp.w]
    if any(bounds[i + 1] - bounds[i] - 1 < min_part for i in range(len(bounds) - 1)):
        return None
    local = sub.copy()
    for sx in splits:
        local[:, sx] = False
    parts = components(local, ox=comp.x0, oy=comp.y0)
    parts = [c for c in parts if c.area >= 3]
    if len(parts) < 2:
        return None
    return parts


def _peel_attachments(ink: np.ndarray, comp: Comp, met: Metrics) -> tuple[Comp, list[Comp]]:
    """把數字元件的減時線/低音點附件剝離，留下數字本體供辨識。

    密集八分音符列中減時線與數字底部相連、低音點又黏在減時線下，
    整個元件送 CNN 會被附件污染誤判。剝離後本體只取基線以上部分，
    基線以下元件（減時線、圓點）回傳為 marks 供 _assign_marks 指派，
    拍數與高低音資訊不遺失。
    """
    base = int(round(met.base))
    if comp.y1 <= base + 1:
        return comp, []
    body_ink = ink[comp.y0 : base + 2, comp.x0 : comp.x1 + 1]
    body_comps = [c for c in components(body_ink, ox=comp.x0, oy=comp.y0) if c.area >= 3]
    if not body_comps:
        return comp, []
    body = max(body_comps, key=lambda c: c.area)
    if body.h < met.dh * 0.45:
        return comp, []
    below_ink = ink[base + 2 : comp.y1 + 1, comp.x0 : comp.x1 + 1]
    marks = [c for c in components(below_ink, ox=comp.x0, oy=base + 2) if c.area >= DOT_MIN_AREA]
    # 本體以外、基線以上的殘片（被剝離的筆畫碎片）也交給 marks 判斷
    for c in body_comps:
        if c is not body and c.area >= DOT_MIN_AREA:
            marks.append(c)
    return body, marks


def _bar_comp_from_columns(ink: np.ndarray, x0: int, x1: int, band: Band, met: Metrics) -> Comp:
    """以候選欄的實際墨範圍建立小節線元件（供插入碎裂小節線）。"""
    digit_top = int(round(met.base - met.dh))
    y_lo = max(0, digit_top - int(round(met.dh * 0.95)))
    y_hi = min(ink.shape[0], int(round(met.base)) + 1)
    sub = ink[y_lo:y_hi, x0 : x1 + 1]
    ys, xs = np.nonzero(sub)
    if len(ys) == 0:
        return Comp(x0, digit_top, x1, int(round(met.base)), 1)
    return Comp(
        x0 + int(xs.min()),
        y_lo + int(ys.min()),
        x0 + int(xs.max()),
        y_lo + int(ys.max()),
        int(len(ys)),
    )


def build_glyphs(
    ink: np.ndarray,
    band: Band,
    tab_bar_cols: list[float] | None = None,
    tab_main_cols: list[float] | None = None,
) -> RowGeom:
    """把一條核心列切成主字形 + 附加符號。"""
    bh = max(1, band.height)
    min_gap = max(2, int(bh * 0.12))
    clusters = column_clusters(ink, band, min_gap)

    groups: list[list[Comp]] = []
    widths: list[int] = []
    for x0, x1 in clusters:
        comps = components(ink[band.win_top : band.win_bottom, x0:x1], ox=x0, oy=band.win_top)
        if comps:
            groups.append(comps)
            widths.append(x1 - x0)
    if not groups:
        return RowGeom([], Metrics(float(band.bottom), float(max(1, band.height))), [])

    met = _metrics([c for g in groups for c in g], band)
    min_area = max(4, int(met.dh * met.dh * MIN_GLYPH_AREA_REL))

    # 拆分被減時線黏連的寬元件（數字對），拆後重新歸入字團
    split_groups: list[list[Comp]] = []
    for comps in groups:
        expanded: list[Comp] = []
        for c in comps:
            parts = _split_wide_comp(ink, c, met) if _is_main(c, met, min_area) else None
            expanded.extend(parts if parts else [c])
        split_groups.append(expanded)
    groups = split_groups

    # 小節線專用偵測（垂直投影＋延伸連續性）；偵測到 ≥2 條才啟用，
    # 否則退回舊幾何規則（小節線只與數字等高的字型，如乾淨範例）。
    bar_cands = _barline_candidates(ink, band, met)
    bar_detector_on = len(bar_cands) >= 2
    used_cands: set[int] = set()

    def _cand_for(c: Comp) -> int:
        for i, (bx0, bx1) in enumerate(bar_cands):
            overlap = min(c.x1, bx1) - max(c.x0, bx0) + 1
            if overlap >= max(1, (bx1 - bx0 + 1) // 2) or (c.x0 - 1 <= (bx0 + bx1) // 2 <= c.x1 + 1):
                return i
        return -1

    glyphs: list[Glyph] = []
    orphan_dots: list[Comp] = []
    for comps in groups:
        mains = [c for c in comps if _is_main(c, met, min_area)]
        marks = [c for c in comps if c not in mains and c.area >= DOT_MIN_AREA]
        if not mains:
            # 整個字團都是小東西 → 可能是被切開的附點或雜訊
            orphan_dots.extend(marks)
            continue
        # 垂直堆疊合併：數字被減時線空白列切成「本體＋下半碎片」兩個
        # 元件時，下半碎片會被誤讀成額外數字（5700 第 2/4 譜行主因）。
        # 同欄位、x 重疊、間距 ≤0.9*dh 的同類主元件只保留最上方者，
        # 下方者降為 marks（供減時線/圓點指派）。
        # 以 y0 排序確保「本體在上、碎片在下」的處理順序（碎片常比
        # 本體寬、x0 更小，以 x0 排序會讓碎片先被保留而漏合併）。
        mains.sort(key=lambda c: (c.y0, c.x0))
        merged_mains: list[Comp] = []
        for c in mains:
            kind_c = _main_kind(c, met)
            stacked = False
            if kind_c in ("digit", "bar"):
                for m in merged_mains:
                    if _main_kind(m, met) != kind_c:
                        continue
                    overlap = min(c.x1, m.x1) - max(c.x0, m.x0) + 1
                    gap = c.y0 - m.y1 - 1
                    if overlap >= 0.4 * min(c.w, m.w) and 0 <= gap <= max(6.0, met.dh * 0.9):
                        marks.append(c)
                        stacked = True
                        break
            if not stacked:
                merged_mains.append(c)
        mains = merged_mains
        # 位於數字本體下方的寬橫線是減時線而非延音線：降為 marks，
        # 否則每個減時線都變成「-」token 污染拍數。
        digit_mains = [c for c in mains if _main_kind(c, met) == "digit"]
        kept_mains: list[Comp] = []
        for c in mains:
            if _main_kind(c, met) == "dash" and any(
                c.y0 > d.y1 - 2 and c.w >= d.w * 1.5 and c.x1 >= d.x0 - 2 and c.x0 <= d.x1 + 2
                for d in digit_mains
            ):
                marks.append(c)
                continue
            kept_mains.append(c)
        mains = kept_mains
        made: list[Glyph] = []
        for c in mains:
            kind = _main_kind(c, met)
            bar_like = False
            # 數字區上方的細橫線是連音線/圓滑線，不是延音線：丟棄，
            # 否則每個連音線弧段都變成「-」token 污染拍數。
            if kind == "dash" and c.cy < (met.base - met.dh) - met.dh * 0.15:
                continue
            if kind == "digit":
                c, peel_marks = _peel_attachments(ink, c, met)
                marks.extend(peel_marks)
                kind = _main_kind(c, met)
                if kind == "bar":
                    kind = "digit"
                    bar_like = True
                # 圈號和弦排除：近方形（寬高比 ≥0.88）、寬高皆 ≥0.85*dh
                # 的元件是和弦圈（圈內數字/字母），不是簡譜數字（數字
                # 寬高比約 0.55–0.85）。標為 chord 不產 token，避免圈內
                # 數字被誤讀成假音符（《月亮》實測）。
                if (
                    kind == "digit"
                    and c.w >= met.dh * 0.85
                    and c.h >= met.dh * 0.85
                    and c.w / float(max(1, c.h)) >= 0.88
                ):
                    kind = "chord"
                # 和弦圈與小節線黏連的複合元件（圈在上、小節線貫穿）：
                # 高 ≥1.45*dh 且上部寬 ≥0.75*dh 者整體視為和弦圈，
                # 小節線由專用偵測補回。
                if kind == "digit" and c.h >= met.dh * 1.45 and c.w >= met.dh * 0.8:
                    sub = ink[c.y0 : c.y0 + max(3, int(c.h * 0.45)), c.x0 : c.x1 + 1]
                    cols = np.where(sub.any(axis=0))[0]
                    if len(cols) and (cols.max() - cols.min() + 1) >= met.dh * 0.75:
                        kind = "chord"
                        # 複合元件下半部若含完整數字（和弦字與數字
                        # 墨橋黏連，《十年》p3「4」實測），切出數字
                        # 保留，上半部仍為和弦；下半部僅小節線莖
                        # （寬 <0.3*dh）時不切（《月亮》圈+線黏連）。
                        lower_top = max(c.y0, int(round(met.base - met.dh)) - 2)
                        lower = ink[lower_top : c.y1 + 1, c.x0 : c.x1 + 1]
                        digit_part = None
                        for p in components(lower, ox=c.x0, oy=lower_top):
                            if (
                                p.h >= met.dh * 0.7
                                and p.w >= met.dh * 0.3
                                and p.area >= min_area
                                and (digit_part is None or p.area > digit_part.area)
                            ):
                                digit_part = p
                        if digit_part is not None:
                            made.append(Glyph(comp=digit_part, kind="digit"))
                            made.append(Glyph(comp=c, kind="chord"))
                            continue
                # 垂直位置排除：完全位於數字區之外（上方和弦圈內數字
                # 殘片、下方歌詞字殘片）的元件不是本列數字。真數字
                # 本體 y1 貼近基線、y0 在基線-dh 附近。
                if kind == "digit" and (
                    c.y1 < met.base - met.dh * 1.15 or c.y0 > met.base + met.dh * 0.3
                ):
                    kind = "chord"
            # 數字與無延伸短小節線黏連：元件右緣有貫穿全高的窄莖
            # （小節線），且莖左側是完整數字本體（高 ≥0.8*dh）時，
            # 切出小節線。數字「1」旗標僅在頂部、左側本體高度不足，
            # 不會誤切（《十年》p2 m1/m2 邊界實測）。元件寬門檻
            # 0.55*dh：單一窄數字（寬約 0.47–0.53*dh）右緣弧欄
            # 覆蓋率亦可達 0.93，寬度不足者不切（《十年》p3
            # 「2/3/6」誤切實測）；黏連元件寬 ≥0.58*dh。
            if kind == "digit" and c.w >= met.dh * 0.55:
                sub = ink[c.y0 : c.y1 + 1, c.x0 : c.x1 + 1]
                colcov = sub.mean(axis=0)
                stem = None
                # 找右半部貫穿全高的窄莖欄（小節線）：覆蓋率 ≥0.9
                # 的欄位段，寬 2–6px，且位於元件右半部。
                # 莖欄須近全高連續（覆蓋率 ≥0.93）：數字「3」弧緣欄
                # 覆蓋率約 0.71–0.94，單靠覆蓋率無法與真小節線莖
                # （0.94–0.97）區分；切分另須 TAB 小節線欄佐證，
                # TAB 符桿欄已由上下延伸判準排除，不會佐證誤切。
                runs: list[tuple[int, int]] = []
                sx = 0
                while sx < c.w:
                    if colcov[sx] >= 0.93:
                        s0 = sx
                        while sx < c.w and colcov[sx] >= 0.93:
                            sx += 1
                        runs.append((s0, sx - 1))
                    else:
                        sx += 1
                for s0, s1 in reversed(runs):
                    if not (2 <= s1 - s0 + 1 <= 6 and s0 >= met.dh * 0.3):
                        continue
                    # 僅當 TAB 小節線欄佐證時才切分：數字「4」「9」
                    # 本身的右莖與黏連小節線幾何相同，無 TAB 佐證
                    # 不切，避免誤切真數字。佐證欄須為孤立主層欄
                    # （與其他主層欄距 ≥60px）：TAB 符桿欄以音符
                    # 間距（約 36px）週期出現，小節線欄孤立（《十
                    # 年》p3 符桿欄 458/532/758 誤佐證切分實測）；
                    # 孤立判準以主層欄計，淡欄層符桿欄不使真小節
                    # 線欄（p2 欄 698）看似不孤立。
                    stem_center = (c.x0 + s0 + c.x0 + s1) / 2
                    iso_cols = tab_main_cols if tab_main_cols else tab_bar_cols
                    if not iso_cols or not any(
                        abs(stem_center - col) <= 8
                        and all(
                            abs(col - other) >= 60
                            for other in iso_cols
                            if other != col
                        )
                        for col in iso_cols
                    ):
                        continue
                    left = sub[:, :s0]
                    left_rows = np.where(left.any(axis=1))[0]
                    if len(left_rows) and (left_rows.max() - left_rows.min() + 1) >= met.dh * 0.8:
                        stem = (c.x0 + s0, c.x0 + s1)
                    break
                if stem is not None:
                    local = sub.copy()
                    local[:, stem[0] - c.x0 :] = False
                    rest = [
                        p
                        for p in components(local, ox=c.x0, oy=c.y0)
                        if p.area >= 3
                    ]
                    # 左半部碎成小元件時以整體外框合成數字字形，避免
                    # 切分後數字遺失。切分佐證來自 TAB 小節線欄（欄寬
                    # ≥4px，TAB 符桿欄寬 2–3px 已排除），數字「4」
                    # 右莖無 TAB 小節線欄對齊，不會誤切。
                    if not any(_is_main(p, met, min_area) for p in rest):
                        # 左半部碎成小元件時以整體外框合成數字字形，
                        # 避免切分後數字遺失。
                        rows_i, cols_i = np.where(local)
                        if len(rows_i):
                            synth = Comp(
                                x0=c.x0 + int(cols_i.min()),
                                y0=c.y0 + int(rows_i.min()),
                                x1=c.x0 + int(cols_i.max()),
                                y1=c.y0 + int(rows_i.max()),
                                area=int(local.sum()),
                            )
                            rest = [synth]
                if stem is not None:
                    for p in rest:
                        if _is_main(p, met, min_area):
                            pk = _main_kind(p, met)
                            made.append(
                                Glyph(
                                    comp=p,
                                    kind="digit" if pk == "bar" else pk,
                                    bar_like=(pk == "bar"),
                                )
                            )
                        elif p.area >= DOT_MIN_AREA:
                            marks.append(p)
                    made.append(
                        Glyph(
                            comp=_bar_comp_from_columns(
                                ink, stem[0], stem[1], band, met
                            ),
                            kind="bar",
                        )
                    )
                    continue
            if bar_detector_on and kind != "dash":
                ci = _cand_for(c)
                if ci >= 0:
                    bx0, bx1 = bar_cands[ci]
                    # 數字「1」旗標守衛：候選欄左側頂部有旗標墨且元件
                    # 窄（<0.55*dh）者是數字「1」而非小節線，候選作廢
                    # （寬元件則走下方黏連切分）。
                    flag_ink = (
                        ink[c.y0 : c.y0 + max(3, int(c.h * 0.35)), c.x0:bx0].sum()
                        if bx0 > c.x0
                        else 0
                    )
                    if flag_ink > 0 and c.w < met.dh * 0.55:
                        ci = -1
                    elif c.w <= (bx1 - bx0 + 1) + met.dh * 0.35:
                        kind = "bar"
                        used_cands.add(ci)
                    else:
                        # 數字與小節線黏連：切出小節線欄，其餘重新分類
                        local = ink[c.y0 : c.y1 + 1, c.x0 : c.x1 + 1].copy()
                        local[:, bx0 - c.x0 : bx1 - c.x0 + 1] = False
                        rest = [p for p in components(local, ox=c.x0, oy=c.y0) if p.area >= 3]
                        made.append(Glyph(comp=_bar_comp_from_columns(ink, bx0, bx1, band, met), kind="bar"))
                        used_cands.add(ci)
                        for p in rest:
                            if _is_main(p, met, min_area):
                                pk = _main_kind(p, met)
                                made.append(Glyph(comp=p, kind="digit" if pk == "bar" else pk, bar_like=(pk == "bar")))
                            elif p.area >= DOT_MIN_AREA:
                                marks.append(p)
                        continue
                elif kind == "bar":
                    # 專用偵測未確認的瘦高元件：高度明顯超過數字區者
                    # 仍是小節線；與數字等高者多為「1」，先送辨識裁決。
                    if c.h < met.dh * 1.28:
                        kind = "digit"
                        bar_like = True
            made.append(Glyph(comp=c, kind=kind, bar_like=bar_like))
        _assign_marks(made, marks, met)
        glyphs.extend(made)

    # 插入被遮罩切碎、沒有主元件的小節線
    if bar_detector_on:
        digit_n = len([g for g in glyphs if g.kind == "digit"])
        if digit_n >= 8 and len(bar_cands) <= digit_n * 0.5 + 3:
            for i, (bx0, bx1) in enumerate(bar_cands):
                if i in used_cands:
                    continue
                # 與候選欄重疊的延音線字形不代表小節線已被表示
                # （延音線與小節線黏連成同一元件時小節線會遺失，
                # 《十年》p1 m7/m8 邊界實測）；僅數字/小節線字形
                # 重疊時才跳過插入。
                if any(
                    g.kind in ("digit", "bar")
                    and g.comp.x0 - 2 <= bx1
                    and g.comp.x1 + 2 >= bx0
                    for g in glyphs
                ):
                    continue
                glyphs.append(Glyph(comp=_bar_comp_from_columns(ink, bx0, bx1, band, met), kind="bar"))

    # 去除重複元件（拆分路徑可能產生同座標字形）
    seen: set[tuple[int, int, int, int]] = set()
    unique: list[Glyph] = []
    for g in glyphs:
        key = (g.comp.x0, g.comp.y0, g.comp.x1, g.comp.y1)
        if key in seen:
            continue
        seen.add(key)
        unique.append(g)
    glyphs = unique

    glyphs.sort(key=lambda g: g.comp.x0)
    # 數字碎片合併：數字筆畫在印刷/二值化下可能斷成主體＋右莖兩
    # 元件（間隙 ≤4px），莖元件被判 bar_like 後會被轉成假小節線
    # 切碎真小節（《十年》p3「2/3/6」實測）。與相鄰數字字形間隙
    # ≤4px 且 y 重疊 ≥70% 的 bar_like 莖元件併回數字本體；真小節
    # 線與數字間隙遠大於此（實測 ≥40px）。
    merged_glyphs: list[Glyph] = []
    for g in glyphs:
        if (
            g.kind == "digit"
            and g.bar_like
            and merged_glyphs
            and merged_glyphs[-1].kind == "digit"
            and g.comp.x0 - merged_glyphs[-1].comp.x1 <= 4
        ):
            prev = merged_glyphs[-1]
            y_ov = min(prev.comp.y1, g.comp.y1) - max(prev.comp.y0, g.comp.y0)
            if y_ov >= 0.7 * min(prev.comp.h, g.comp.h):
                prev.comp = Comp(
                    x0=prev.comp.x0,
                    y0=min(prev.comp.y0, g.comp.y0),
                    x1=g.comp.x1,
                    y1=max(prev.comp.y1, g.comp.y1),
                    area=prev.comp.area + g.comp.area,
                )
                prev.bar_like = False
                prev.marks.extend(g.marks)
                continue
        merged_glyphs.append(g)
    glyphs = merged_glyphs
    # 升降記號排除：♭/♯ 是緊貼後方數字的窄元件（中心距 <0.85*dh，
    # 真數字間距 ≥1.4*dh），寬 <0.55*dh 者標為 chord 不產 token，
    # 避免被誤讀成假數字（《十年》p3 ♭3/♭5 實測，♭ 被讀成 5/6）。
    digit_gs = [g for g in glyphs if g.kind == "digit"]
    for a, b in zip(digit_gs, digit_gs[1:]):
        if (
            b.comp.cx - a.comp.cx < met.dh * 0.85
            and a.comp.w < met.dh * 0.55
            and b.comp.w >= a.comp.w
        ):
            a.kind = "chord"
    _assign_orphans(glyphs, orphan_dots, met)
    return RowGeom(glyphs, met, widths, bar_candidates=bar_cands)


def _is_line(c: Comp, dh: float) -> bool:
    return (
        c.w / float(max(1, c.h)) >= UNDERLINE_MIN_ASPECT
        and c.h <= max(2, int(dh * 0.26))
    )


def _is_main(c: Comp, met: Metrics, min_area: int) -> bool:
    """區分主字形與附加符號。

    延音線 `-` 與減時線寬高幾乎一樣，**只能用垂直位置區分**：
    延音線落在數字高度的中段，減時線落在數字基線之下。
    第一代只看寬高比，所以把每根減時線都誤讀成延音線。
    """
    if c.area < min_area:
        return False
    if _is_line(c, met.dh):
        return c.cy <= met.base - met.dh * 0.10
    return c.h >= met.dh * DIGIT_MIN_H_REL


def _main_kind(c: Comp, met: Metrics) -> str:
    aspect = c.w / float(max(1, c.h))
    if aspect >= DASH_MIN_ASPECT and c.h <= met.dh * DASH_MAX_H_REL:
        return "dash"
    if (c.h / float(max(1, c.w))) >= BAR_MIN_ASPECT and c.w <= max(4, int(met.dh * 0.40)):
        return "bar"
    return "digit"


def _assign_marks(glyphs: list[Glyph], marks: list[Comp], met: Metrics) -> None:
    """把附加符號依相對位置指派給數字。"""
    digits = [g for g in glyphs if g.kind == "digit"]
    if not digits:
        return
    for m in marks:
        aspect = m.w / float(max(1, m.h))
        is_line = _is_line(m, met.dh)

        if is_line:
            # 減時線可橫跨多個音符（連音線）→ 給所有水平重疊的數字
            hit = False
            for g in digits:
                if m.x1 >= g.comp.x0 - 2 and m.x0 <= g.comp.x1 + 2 and m.cy > g.comp.cy:
                    g.unders += 1
                    g.marks.append(m)
                    hit = True
            if hit:
                continue

        target = min(digits, key=lambda g: abs(g.comp.cx - m.cx))
        d = target.comp
        limit = max(2.5, d.h * DOT_MAX_REL)
        round_ish = m.w <= limit and m.h <= limit and 0.35 <= aspect <= 2.8

        if not round_ish:
            continue
        # 距離守衛：高/低音點距數字本體不超過約 0.85 個字高；
        # 更遠的小元件是和弦圈弧段/歌詞標點，不可指派成音高點
        # （《月亮》實測單一數字被指派 10 個假高音點）。
        if m.cy < d.y0 - d.h * 0.85 or m.cy > d.y1 + d.h * 0.85:
            continue
        if m.cy < d.y0:
            target.high += 1
        elif m.cy > d.y1:
            target.low += 1
        elif m.cx > d.x1:
            target.dotted = True
        target.marks.append(m)


def _assign_orphans(glyphs: list[Glyph], dots: list[Comp], met: Metrics) -> None:
    """處理被欄投影切開的附點：指派給左側最近的數字。"""
    digits = [g for g in glyphs if g.kind == "digit"]
    if not digits:
        return
    for m in dots:
        aspect = m.w / float(max(1, m.h))
        if not (0.35 <= aspect <= 2.8):
            continue
        left = [g for g in digits if g.comp.x1 <= m.x0]
        if not left:
            continue
        target = left[-1]
        d = target.comp
        if m.x0 - d.x1 > d.w * 1.1:
            continue
        if m.w > d.h * DOT_MAX_REL or m.h > d.h * DOT_MAX_REL:
            continue
        if m.cy < d.y0:
            target.high += 1
        elif m.cy > d.y1:
            target.low += 1
        else:
            target.dotted = True


# ------------------------------------------------------------------ 主流程


def _staff_line_groups(segs: list[tuple[int, int, int, int]], ink: np.ndarray) -> list[list[tuple[int, int, int, int]]]:
    """從水平線段中挑出真正的譜線群（TAB/五線譜）。

    譜線特徵：≥5 條、等距（間距比 ≤1.7）、每條墨連續度 ≥0.55。
    簡譜數字橫筆畫雖共線成段，但 y 層級間距不規則（數字頂/中/減時線
    間距 8/10/24…），且連續度低，不會通過。舊版只數線段數，會把
    密集八分音符列誤判為 TAB 整帶遮罩（5700 第 2/4 譜行根因）。
    """
    h = ink.shape[0]

    def _coverage(s) -> float:
        x1, y1, x2, y2 = s
        ya, yb = min(y1, y2), max(y1, y2)
        strip = ink[max(0, ya - 1) : min(h, yb + 2), min(x1, x2) : max(x1, x2) + 1]
        return float(strip.any(axis=0).mean()) if strip.size else 0.0

    solid = [s for s in segs if _coverage(s) >= 0.45]
    if len(solid) < 5:
        return []
    # 依 y 中心聚類：粗譜線的上下緣會被 Hough 各檢出一段，相距
    # 約 4px，須合併為同一層級，否則等距比被 4px 小間距破壞、
    # 譜線群整組漏檢（《十年》p1/p2 實測）。合併半徑 6px 遠小於
    # 譜線間距（≥18px），安全。
    levels: list[tuple[float, list]] = []
    for s in sorted(solid, key=lambda s: (s[1] + s[3]) / 2):
        y = (s[1] + s[3]) / 2
        if levels and y - levels[-1][0] <= 6:
            levels[-1][1].append(s)
            levels[-1] = (
                sum((t[1] + t[3]) / 2 for t in levels[-1][1]) / len(levels[-1][1]),
                levels[-1][1],
            )
        else:
            levels.append((y, [s]))
    groups: list[list] = []
    run: list[tuple[float, list]] = []
    for lv in levels:
        if run:
            gap = lv[0] - run[-1][0]
            # 間距上限放寬至 40px：低解析頁面放大 3x 後 TAB 線距約 18px，
            # 舊上限 16px 會使譜線群被切斷、TAB 漏網（《十年》實測）。
            # 真正的判別是下方等距比 ≤1.7，數字筆畫層級間距比 >1.7 仍被排除。
            if gap < 4 or gap > 40:
                if len(run) >= 5:
                    groups.append([s for _, ss in run for s in ss])
                run = []
        run.append(lv)
        if len(run) >= 3:
            gaps = [run[i + 1][0] - run[i][0] for i in range(len(run) - 1)]
            if max(gaps) / max(1.0, min(gaps)) > 1.7:
                if len(run) - 1 >= 5:
                    groups.append([s for _, ss in run[:-1] for s in ss])
                run = run[-2:]
    if len(run) >= 5:
        groups.append([s for _, ss in run for s in ss])
    return groups


def _tab_system_ranges(ink: np.ndarray, gray_img: np.ndarray) -> list[tuple[int, int]]:
    """偵測 TAB 譜線系統的 y 範圍（譜線群上下緣）。

    供遮罩與列過濾共用：落在系統範圍內的品格數字列不是簡譜列。
    """
    h, w = ink.shape
    edges = cv2.Canny(gray_img, 30, 100)
    lines = cv2.HoughLinesP(edges, 1, np.pi/180, threshold=25,
                             minLineLength=max(80, int(w*0.25)), maxLineGap=20)
    if lines is None:
        return []
    segs = []
    for ln in lines:
        x1, y1, x2, y2 = ln
        if abs(x2-x1) > abs(y2-y1)*3 and abs(x2-x1) > w*0.25:
            segs.append((int(x1), int(y1), int(x2), int(y2)))
    # 譜線群驗證（等距＋連續度）：見 _staff_line_groups 說明。
    groups = _staff_line_groups(segs, ink)
    ranges: list[tuple[int, int]] = []
    for g in groups:
        ys_g = [(s[1] + s[3]) / 2 for s in g]
        y0 = max(0, int(min(ys_g) - 4))
        y1 = min(h, int(max(ys_g) + 5))
        ranges.append((y0, y1))
    return ranges


def mask_tab_regions(ink: np.ndarray, gray_img: np.ndarray) -> np.ndarray:
    """全頁掃描吉他六線譜(TAB)區域並遮罩。

    TAB 特徵：約 6 條等距、近滿寬的細橫線，會在水平投影中形成多個
    高墨水密度的薄列。在 find_bands 前遮罩可防止它們被切成獨立列。
    """
    # TAB 群整帶遮罩（上下僅延伸 4px）：只擦譜線會留下箭頭/連桿殘片，
    # 被誤讀成大量假音符列；延伸縮小避免掃到下方數字列筆畫。
    for y0, y1 in _tab_system_ranges(ink, gray_img):
        ink[y0:y1, :] = False
    return ink


def detect_and_mask_staff_systems(ink, gray_img):
    """檢測水平譜線群組（>=3條平行線），遮罩整個譜表區域。"""
    # 先遮罩 TAB 區域
    ink = mask_tab_regions(ink, gray_img)
    h, w = ink.shape
    edges = cv2.Canny(gray_img, 50, 150)
    lines = cv2.HoughLinesP(edges, 1, np.pi/180, threshold=40,
                             minLineLength=max(50, w*0.3), maxLineGap=15)
    if lines is None:
        return ink
    segs = []
    for ln in lines:
        x1, y1, x2, y2 = ln
        if abs(x2-x1) > abs(y2-y1)*3 and abs(x2-x1) > w*0.25:
            segs.append((int(x1), int(y1), int(x2), int(y2)))
    # 同 mask_tab_regions：只接受等距譜線群，避免擦除數字筆畫列
    groups = _staff_line_groups(segs, ink)
    if not groups:
        return ink
    # 只擦除譜線本體（±1px），保留數字筆畫（見 mask_tab_regions 說明）
    for g in groups:
        for x1, y1, x2, y2 in g:
            ya, yb = min(y1, y2), max(y1, y2)
            ink[max(0, ya - 1) : min(h, yb + 2), min(x1, x2) : max(x1, x2) + 1] = False
    return ink


def _strong_note_geom(glyphs: list[Glyph]) -> bool:
    """強音符幾何證據：小節線字形 ≥2 且數字字形 ≥4。

    此條件成立的列，歌詞判定必被否決、標頭結果必被丟棄（見
    _analyze_with_ink 原邏輯），故可跳過歌詞/標頭 OCR 不改變輸出。
    """
    bars = sum(1 for g in glyphs if g.kind == "bar")
    digits = sum(1 for g in glyphs if g.kind == "digit")
    return bars >= 2 and digits >= 4


def _masked_strong_spans(lines: list[OcrLine]) -> list[tuple[int, int, int]]:
    """遮罩路已接受的強音符列區間 (top, bottom, 數字數)。

    接受門檻與 _analyze_with_ink 的音符列接受邏輯對齊：數字 ≥6
    且含小節線的列，結構證據強，原始路同位置列在合併時幾乎
    不可能勝出（遮罩路另有 +6 分加成）。
    """
    spans: list[tuple[int, int, int]] = []
    for line in lines:
        digits = len(re.findall(r"[0-7]", line.text or ""))
        if digits >= 6 and "|" in (line.text or ""):
            spans.append((line.top, line.top + max(1, line.height), digits))
    return spans


def _raw_band_covered(
    band: Band,
    digit_n: int,
    strong_spans: list[tuple[int, int, int]],
    masked_spans: list[tuple[int, int, int]],
    masked_rows: set[int],
) -> bool:
    """原始路 band 是否可跳過 OCR（雙路徑短路）。

    兩種可跳過情形，皆對應合併（_merge_line_sets）時原始路列
    的既定命運：
    1. 遮罩路強音符列已覆蓋同位置，且原始路數字字形數未明顯
       多於遮罩路數字數（+2 容差）→ 合併取遮罩路。
    2. band 核心過半落在 TAB 遮罩區，且附近無任何遮罩列 →
       原始路在此產出的列會被合併丟棄（TAB 假列）。
    """
    for top, bottom, digits in strong_spans:
        # 與合併聚類相同半徑：原始列 top 落在遮罩強音符列聚類
        # 半徑內才會同群競爭；半徑外的相鄰列（如音符列下方的
        # 歌詞列）合併時各自成群，不可跳過。
        radius = max(36.0, (bottom - top) * 1.6)
        if abs(band.top - top) <= radius and digit_n <= digits + 2:
            return True
    if masked_rows:
        core = range(band.top, band.bottom)
        if core:
            overlap = sum(1 for y in core if y in masked_rows) / len(core)
            if overlap >= 0.5:
                near = any(
                    band.top <= bottom + 40 and band.bottom >= top - 40
                    for top, bottom, _ in masked_spans
                )
                if not near:
                    return True
    return False


@dataclass
class _PendingGlyph:
    """待批次辨識的數字字形（CNN 未定案者）。"""

    glyph: Glyph
    cnn_best: tuple[str, float]
    suspect: bool
    strip_hint: str | None
    td: str
    ts: float
    crop: Image.Image
    result: tuple[str, float] | None = None
    # CNN 直接定案（未經 Tesseract 驗證）：CNN 在未見字型上可能
    # 高信心誤判（《十年》p3「3」→「5」機率 0.98），整列對齊
    # 衝突時此類字形不享有高信心保護。
    cnn_accepted: bool = False


def _prepare_glyphs(
    img: Image.Image,
    digit_glyphs: list[Glyph],
    ink: np.ndarray,
    strip_digits: list[str],
) -> list[_PendingGlyph]:
    """CNN 裁決＋整列共識短路，回傳逐字待辨識清單（順序同字形序）。

    整列共識短路：整列 OCR 對齊數字與 CNN 最佳數字一致、CNN
    機率 ≥0.30、非可疑、非小節線疑似字形時，直接採用該數字
    （信心取 CNN 機率，低於整列覆寫門檻 75，後段整列映射仍可
    糾正）。兩個獨立辨識器（CNN＋整列 Tesseract）一致是強證據；
    TAB 基準離線模擬此規則不改變任何字形最終數字。整列證據
    不足（數字數 < 字形數 60%）時不啟用短路。
    已定案字形（CNN accept/reject、共識短路）result 直接填入；
    其餘由 _batch_finalize_glyphs 以多頁 TIFF 批次辨識。
    """
    norms = [_glyph_norm(ink, g.comp) for g in digit_glyphs]
    decisions = [_cnn_decision(n) for n in norms]
    strip_mapping: dict[int, str] = {}
    if len(strip_digits) >= max(4, len(digit_glyphs) * 0.6):
        anchors = [
            decisions[i][1][0] if decisions[i][1][1] >= 0.30 else ""
            for i in range(len(digit_glyphs))
        ]
        strip_mapping, _insertions = _align_sequences(anchors, strip_digits)
    pending: list[_PendingGlyph] = []
    for i, g in enumerate(digit_glyphs):
        action, cnn_best, suspect = decisions[i]
        td, ts = _template_from_norm(norms[i])
        item = _PendingGlyph(
            glyph=g,
            cnn_best=cnn_best,
            suspect=suspect,
            strip_hint=strip_mapping.get(i),
            td=td,
            ts=ts,
            crop=_glyph_crop_bin(img, g.comp, ink),
        )
        if action == "reject":
            item.result = ("", 0.0)
        elif action == "accept" and not (g.bar_like and cnn_best[1] < 0.60):
            # 小節線疑似字形（bar_like）接受門檻維持 0.60：其「1」
            # 裁決以信心 60 為界（<60 轉小節線），CNN 以 0.50–0.60
            # 接受會把本應保留的「1」誤轉小節線；此類字形改走
            # Tesseract 裁決（與放寬門檻前相同）。
            item.result = (cnn_best[0], cnn_best[1] * 100.0)
            item.cnn_accepted = True
        elif (
            item.strip_hint is not None
            and item.strip_hint == cnn_best[0]
            and cnn_best[1] >= 0.30
            and not suspect
            and not g.bar_like
        ):
            item.result = (item.strip_hint, cnn_best[1] * 100.0)
        pending.append(item)
    return pending


def _tess_batch_chunked(
    status: EngineStatus,
    images: list[Image.Image],
    work_dir: Path,
    name: str,
    lang: str,
    psm: int,
    whitelist: str | None,
    executor: ThreadPoolExecutor | None,
) -> list[tuple[str, float]]:
    """分塊批次辨識（每塊 ≤256 頁），塊間平行、結果依序回收。"""
    if not images:
        return []
    chunks = [images[i : i + 256] for i in range(0, len(images), 256)]

    def run_chunk(idx_chunk: tuple[int, list[Image.Image]]) -> list[tuple[str, float]]:
        idx, chunk = idx_chunk
        return _run_tess_batch(
            status, chunk, work_dir / ("batch-%s-%d.tiff" % (name, idx)), lang, psm, whitelist
        )

    items = list(enumerate(chunks))
    if executor is not None and len(items) > 1:
        parts = list(executor.map(run_chunk, items))
    else:
        parts = [run_chunk(item) for item in items]
    return [r for part in parts for r in part]


def _batch_finalize_glyphs(
    status: EngineStatus,
    pending: list[_PendingGlyph],
    work_dir: Path,
    digit_lang: str,
    executor: ThreadPoolExecutor | None,
) -> None:
    """以多頁 TIFF 批次完成待辨識字形的 psm 10/8 與放寬救援。

    裁決邏輯與逐字路徑 _finalize_digit 完全相同（共用
    _best_from_tess/_psm8_needed/_template_outcome/_rescue_outcome），
    僅 Tesseract 呼叫改為批次（每頁結果與逐張呼叫相同）。
    """
    need = [p for p in pending if p.result is None]
    if not need:
        return
    psm10 = _tess_batch_chunked(
        status, [p.crop for p in need], work_dir, "g10", digit_lang, 10, DIGITS, executor
    )
    psm10_by_id = {id(p): res for p, res in zip(need, psm10)}
    bests: dict[int, tuple[str, float]] = {}
    for p, res in zip(need, psm10):
        bests[id(p)] = _best_from_tess(res, None)
    psm8_need = [
        p for p in need if _psm8_needed(bests[id(p)], p.td, p.ts, p.strip_hint)
    ]
    if psm8_need:
        psm8 = _tess_batch_chunked(
            status, [p.crop for p in psm8_need], work_dir, "g8", digit_lang, 8, DIGITS, executor
        )
        for p, res8 in zip(psm8_need, psm8):
            bests[id(p)] = _best_from_tess(psm10_by_id[id(p)], res8)
    nowl_need: list[_PendingGlyph] = []
    for p in need:
        best = bests[id(p)]
        outcome = _template_outcome(best, p.td, p.ts, p.suspect)
        if outcome is not None:
            p.result = outcome
        elif best[0]:
            p.result = _rescue_outcome(best, p.ts, p.suspect, None, p.cnn_best)
        else:
            nowl_need.append(p)
    if nowl_need:
        nowl = _tess_batch_chunked(
            status, [p.crop for p in nowl_need], work_dir, "g10n", digit_lang, 10, None, executor
        )
        for p, res in zip(nowl_need, nowl):
            p.result = _rescue_outcome(bests[id(p)], p.ts, p.suspect, res, p.cnn_best)


def analyze_page(
    image_path: Path,
    status: EngineStatus,
    work_dir: Path,
    page_no: int = 1,
) -> list[OcrLine]:
    """辨識單一頁面，回傳與第一代相同型別的 OcrLine 清單。

    雙路徑合併：TAB 遮罩會切碎部分數字列（遮罩帶 ±10px 掃到數字
    筆畫），未遮罩路徑則可能漏掉被 TAB 干擾的列。兩路各跑一次，
    以垂直位置對齊合併，同一列取數字較多（平手取信心較高）者。
    """
    if not status.available:
        raise RuntimeError(status.note or "OMR 引擎不可用。")

    # 平行辨識前在主執行緒完成模板/CNN 惰性初始化，避免競態。
    _digit_templates()
    try:
        from app.omr.digit_cnn import warmup as _cnn_warmup

        _cnn_warmup()
    except Exception:
        pass

    ink, img = load_ink(image_path)
    img, ink = deskew_image(img, ink)
    img_arr = np.asarray(img)
    # TAB/譜線系統遮罩必須在邊框遮罩之前：TAB 譜線列本身就是全寬墨列，
    # 先做邊框列遮罩會把譜線擦掉，譜線群偵測隨之失效、品格數字整批
    # 漏網（放大頁面實測 TAB 遮罩 424 列→0 列）。
    tab_ranges = _tab_system_ranges(ink, img_arr)
    # TAB 小節線欄須以邊框遮罩前的墨計算：邊框遮罩會擦掉 TAB 譜線
    # 列，遮罩後覆蓋率不足、欄位漏檢（《十年》p2 實測）。
    tab_systems = _tab_bar_columns_by_system(ink, tab_ranges)
    tab_bar_cols = [c for _a, _b, cs, _s, _m in tab_systems for c in cs]
    tab_bar_strong = [c for _a, _b, _cs, ss, _m in tab_systems for c in ss]
    masked_ink = detect_and_mask_staff_systems(ink.copy(), img_arr)
    # 遮掉頁面邊框墨柱（貫穿全高/全寬），避免污染字形與投影
    ink = ink.copy()
    ink[:, ink.mean(axis=0) > 0.85] = False
    ink[ink.mean(axis=1) > 0.85, :] = False
    masked_ink[:, masked_ink.mean(axis=0) > 0.85] = False
    masked_ink[masked_ink.mean(axis=1) > 0.85, :] = False
    work_dir.mkdir(parents=True, exist_ok=True)
    # 遮罩路只用遮罩墨做版面幾何；數字 OCR 改用未遮罩墨裁切，
    # 避免譜線擦除切碎數字筆畫（遮罩墨的數字元件常只剩半截）。
    masked_lines = _analyze_with_ink(masked_ink, img, status, work_dir / "masked", page_no, ocr_ink=ink, tab_ranges=tab_ranges, tab_bar_cols=tab_bar_cols, tab_bar_strong=tab_bar_strong, tab_systems=tab_systems)
    if np.array_equal(masked_ink, ink):
        return _attach_rapidocr_lyrics(masked_lines, img)
    masked_rows = np.nonzero((masked_ink != ink).any(axis=1))[0]
    # 雙路徑短路：遮罩路已覆蓋的位置，原始路跳過 OCR（見
    # _raw_band_covered）；未覆蓋處原始路照常全跑，合併邏輯不變。
    cover = (
        _masked_strong_spans(masked_lines),
        [
            (
                line.top,
                line.top + max(1, line.height),
                len(re.findall(r"[0-7]", line.text or "")),
            )
            for line in masked_lines
        ],
        set(int(y) for y in masked_rows),
    )
    raw_lines = _analyze_with_ink(ink, img, status, work_dir / "raw", page_no, cover=cover, tab_ranges=tab_ranges, tab_bar_cols=tab_bar_cols, tab_bar_strong=tab_bar_strong, tab_systems=tab_systems)
    merged = _merge_line_sets(masked_lines, raw_lines, masked_rows)
    return _attach_rapidocr_lyrics(merged, img)


def _attach_rapidocr_lyrics(lines: list[OcrLine], img: Image.Image) -> list[OcrLine]:
    """RapidOCR 全頁歌詞擷取：CJK 文字項依位置指派至音符列下方。

    歌詞列在列偵測中多為衛星列，逐列 OCR 易漏；全頁 RapidOCR
    （評估實測字元相似度 0.80–0.88）偵測完整。指派規則：文字項
    中心落在某音符列下緣與次一音符列上緣之間者，歸該音符列的
    歌詞；同列多項依 x 排序串接（多段歌詞以空白分隔保留段落）。
    既有歌詞列（Tesseract 路徑）漢字較多時保留既有者。
    RapidOCR 不可用時原樣回傳（Tesseract 備援）。
    """
    try:
        from . import rapidocr_text

        if not rapidocr_text.detect_rapidocr().available:
            return lines
    except Exception:
        return lines
    note_lines = [
        l for l in lines if len(re.findall(r"[0-7]", l.text or "")) >= 3
    ]
    if not note_lines:
        return lines
    note_lines.sort(key=lambda l: l.top)
    # 每個音符列的歌詞區：(列下緣, 次列上緣)。逐區裁切→墨列
    # 子列切分→逐段 RapidOCR：全頁偵測框會把多段歌詞同欄字
    # 併框讀成三重字，逐段辨識才正確（《月亮》實測）。
    out = list(lines)
    replaced_tops: set[int] = set()
    for i, nl in enumerate(note_lines):
        lo = int(nl.top + nl.height)
        hi = int(note_lines[i + 1].top) if i + 1 < len(note_lines) else img.height
        if hi - lo < 16:
            continue
        zone_img = img.crop((0, lo, img.width, hi))
        row_texts: list[str] = []
        confs: list[float] = []

        def _ocr_sub(sub: Image.Image) -> list:
            if sub.width > 1400:
                sub = sub.resize(
                    (1400, max(8, int(sub.height * 1400 / sub.width))), Image.LANCZOS
                )
            return rapidocr_text.ocr_items(sub) or []

        # 先整區 OCR 一次（速度）；偵測到多段併框（三重字）才
        # 退回逐子列 OCR（《月亮》三段歌詞）。
        zone_items = _ocr_sub(zone_img)
        tripled = any(re.search(r"(.)\1\1", it.text) for it in zone_items)
        if tripled:
            row_items = [_ocr_sub(sub) for sub in _split_ink_rows(zone_img)]
        else:
            # 依 cy 聚類分列
            zone_items.sort(key=lambda it: it.cy)
            rows: list[list] = []
            for it in zone_items:
                if rows:
                    mean_cy = sum(x.cy for x in rows[-1]) / len(rows[-1])
                    med_h = sorted(x.y1 - x.y0 for x in rows[-1])[len(rows[-1]) // 2]
                    if it.cy - mean_cy <= max(10.0, med_h * 0.55):
                        rows[-1].append(it)
                        continue
                rows.append([it])
            row_items = rows
        for items in row_items:
            if not items:
                continue
            items.sort(key=lambda it: it.cx)
            row_text = "".join(it.text for it in items)
            # 歌詞子列過濾：TAB 譜行/和弦列會產出拉丁與問號雜訊列，
            # 僅保留漢字為主（漢字≥2 且佔比≥0.5）的子列。
            cjk_n = len(CJK.findall(row_text))
            total_n = len(re.sub(r"\s", "", row_text))
            if cjk_n < 2 or (total_n and cjk_n / total_n < 0.5):
                continue
            row_texts.append(row_text)
            confs.extend(it.conf for it in items)
        text = _clean_lyric(" ".join(row_texts))
        if len(CJK.findall(text)) < 3 or not confs:
            continue
        # 移除區內既有歌詞列（逐列路徑的片段），以逐段結果取代
        for l in out:
            if lo - 4 <= l.top < hi and len(CJK.findall(l.text or "")) >= 1:
                replaced_tops.add(l.top)
        conf = sum(confs) / len(confs) * 100.0
        band = Band(top=lo + 2, bottom=lo + 2 + max(16, nl.height // 2))
        out.append(_line(text, conf, band))
    if replaced_tops:
        out = [l for l in out if l.top not in replaced_tops or l.top < 0]
    out.sort(key=lambda l: l.top)
    return out


def _merge_line_sets(
    a: list[OcrLine], b: list[OcrLine], masked_rows: np.ndarray | None = None
) -> list[OcrLine]:
    """合併遮罩路（a）與原始路（b）。

    原始路的 TAB 殘片會產出大量假數字列，因此：
    - 落在遮罩區（TAB 區域）且無遮罩路對應列的原始路列直接丟棄；
    - 同群取捨以分數計：數字數 + 小節線加分 + 遮罩路加分，
      原始路必須明顯勝出才取代遮罩路。
    """
    def digit_count(line: OcrLine) -> int:
        return len(re.findall(r"[0-7]", line.text or ""))

    def score(line: OcrLine, from_masked: bool) -> float:
        # 以「數字數 × 信心」計分並懲罰未辨識字形：數字下半碎片列
        # 數字數雖多但信心低、? 多，不應勝過乾淨的數字本體列。
        # 小節線以數量計分（上限 6 條）：遮罩路小節線偵測較完整，
        # 僅「有無小節線」計分會使原始路以信心噪聲勝出、丟失
        # 遮罩路的真小節線（《十年》p3 小節線 898 實測）。
        s = digit_count(line) * (0.5 + line.confidence)
        s += 2 * min((line.text or "").count("|"), 6)
        s -= 1.5 * (line.text or "").count("?")
        if from_masked:
            s += 12
        return s

    tagged = [(l, True) for l in a] + [(l, False) for l in b]
    clusters: list[list[tuple[OcrLine, bool]]] = []
    for line, from_masked in sorted(tagged, key=lambda t: t[0].top):
        placed = False
        for cluster in clusters:
            ref = cluster[0][0]
            if abs(line.top - ref.top) <= max(36, ref.height * 1.6):
                cluster.append((line, from_masked))
                placed = True
                break
        if not placed:
            clusters.append([(line, from_masked)])
    merged: list[OcrLine] = []
    for cluster in clusters:
        # 落在 TAB 遮罩區（譜線系統範圍）的原始路列是品格數字假列：
        # 即使同群有遮罩路對應列，原始路品格列數字數多、易以分數勝出
        # （《十年》實測整頁假小節來源）。遮罩路已用未遮罩墨回收數字
        # 幾何，故遮罩區內一律取遮罩路列；無遮罩路列時整群丟棄。
        if masked_rows is not None and len(masked_rows):
            kept_cluster = []
            for line, fm in cluster:
                if fm:
                    kept_cluster.append((line, fm))
                    continue
                top, bottom = line.top, line.top + max(1, line.height)
                overlap = int(((masked_rows >= top) & (masked_rows < bottom)).sum())
                if overlap <= (bottom - top) * 0.5:
                    kept_cluster.append((line, fm))
            cluster = kept_cluster
            if not cluster:
                continue
        best_line, best_fm = max(cluster, key=lambda t: score(t[0], t[1]))
        merged.append(best_line)
    # 內容去重：同一譜行在兩路徑/兩 band 下 top 相差可達 30px 以上，
    # 位置聚類漏網時以數字序列相似度兜底（距離守衛 90px 保護
    # 合法重複譜行，如主歌兩段相同旋律相距 >200px）。
    def _digits(line: OcrLine) -> list[str]:
        return re.findall(r"[0-7]", line.text or "")

    def _sim(x: list[str], y: list[str]) -> float:
        if not x or not y:
            return 0.0
        prev = list(range(len(y) + 1))
        for i, cx in enumerate(x, 1):
            cur = [i]
            for j, cy in enumerate(y, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if cx == cy else 1)))
            prev = cur
        return 1.0 - prev[-1] / max(len(x), len(y))

    kept: list[OcrLine] = []
    for line in sorted(merged, key=lambda l: -score(l, l in a)):
        dl = _digits(line)
        if len(dl) >= 6 and any(
            abs(line.top - k.top) <= 90 and _sim(dl, _digits(k)) >= 0.7 for k in kept
        ):
            continue
        kept.append(line)
    return sorted(kept, key=lambda l: l.top)


def _tab_bar_columns_by_system(
    ink: np.ndarray, tab_ranges: list[tuple[int, int]] | None
) -> list[tuple[int, int, list[float], list[float]]]:
    """逐 TAB 系統的全高直線欄：[(ty0, ty1, 全部欄, 強小節線欄)]。

    小節線貫穿整個譜線系統：系統內段覆蓋率 ≥0.8、上下緣皆有墨、
    欄寬 ≥4px。TAB 符桿同樣全高連續（符頭在低弦時），但符桿
    向上延伸至譜線上方的連桿區；小節線止於最上譜線。以系統
    上方墨跡排除符桿欄（《十年》實測符桿欄會被誤補成小節線）。
    強小節線欄另要求內段覆蓋率 ≥0.9。
    """
    systems: list[tuple[int, int, list[float], list[float], list[float]]] = []
    if not tab_ranges:
        return systems
    for ty0, ty1 in tab_ranges:
        cols: list[float] = []
        strong: list[float] = []
        main_cols: list[float] = []
        if ty1 - ty0 >= 20:
            cov = ink[ty0 + 10 : ty1 - 10].mean(axis=0)
            top_ink = ink[ty0 : ty0 + 16].any(axis=0)
            bot_ink = ink[ty1 - 16 : ty1].any(axis=0)
            # 上行符桿與最上譜線連續，緊鄰列必有墨（和弦字母列與
            # 譜線間有空白列，寬窗會誤判，col698 實測）。下行符桿
            # 與小節線在譜線下方墨跡不可分（小節線越線墨與符桿
            # 同欄，col862 實測），下方不設判準：TAB 欄補入的小節
            # 線一律視為弱證據，由小節切分 DP 以拍數裁決。
            above = ink[max(0, ty0 - 6) : max(0, ty0 - 1)]
            above_cov = (
                above.mean(axis=0) if above.shape[0] >= 3 else np.zeros_like(cov)
            )
            below_cov = np.zeros_like(cov)
            # 兩層欄偵測：主層覆蓋率 ≥0.8 欄寬 4–10px；淡小節線
            # 層覆蓋率 ≥0.45 欄寬 3–6px 且上下延伸判準更嚴
            # （《十年》p2 m3|m4 TAB 小節線內段覆蓋率僅 0.66；
            # p3 m18|m19 邊界欄 892 覆蓋率僅 0.48）。
            # 符桿延伸至譜線外連桿區（上行在上方、下行在下方），
            # 小節線止於譜線邊緣，以上下墨跡排除符桿欄。
            def _scan(thr: float, wmin: int, wmax: int, ext_max: float) -> None:
                x = 0
                while x < len(cov):
                    if cov[x] >= thr and top_ink[x] and bot_ink[x]:
                        x0 = x
                        while (
                            x < len(cov)
                            and cov[x] >= thr
                            and top_ink[x]
                            and bot_ink[x]
                        ):
                            x += 1
                        if (
                            wmin <= x - x0 <= wmax
                            and above_cov[x0:x].max() < ext_max
                            and below_cov[x0:x].max() < ext_max
                        ):
                            center = (x0 + x - 1) / 2.0
                            if not any(abs(center - c) <= 4 for c in cols):
                                cols.append(center)
                                if thr >= 0.8:
                                    main_cols.append(center)
                                if cov[x0:x].min() >= 0.9:
                                    strong.append(center)
                    else:
                        x += 1

            _scan(0.8, 4, 10, 0.5)
            _scan(0.45, 3, 6, 0.3)
        systems.append((ty0, ty1, cols, strong, main_cols))
    return systems


def _tab_bar_columns(
    ink: np.ndarray, tab_ranges: list[tuple[int, int]] | None
) -> tuple[list[float], list[float]]:
    """TAB 系統全高直線欄 x 中心清單（全頁彙總）：(全部欄, 強欄)。"""
    cols: list[float] = []
    strong: list[float] = []
    for _ty0, _ty1, c, s, _m in _tab_bar_columns_by_system(ink, tab_ranges):
        cols.extend(c)
        strong.extend(s)
    return cols, strong


def _tab_cols_for_band(
    tab_systems: list[tuple[int, int, list[float], list[float], list[float]]],
    band_top: int,
) -> tuple[list[float], list[float]]:
    """取 band 上方最近 TAB 系統的小節線欄（同譜行對齊）：(全部欄, 主層欄)。

    各譜行小節寬度不同，別系統的欄位 x 位置套用到本列會落在
    小節中段（《十年》p2 實測跨系統欄位切碎真小節）。主層欄
    （覆蓋率 ≥0.8）供黏連切分的孤立判準使用：淡欄層的符桿欄
    會使真小節線欄（如 p2 欄 698）看似不孤立。
    """
    above = [s for s in tab_systems if s[1] <= band_top + 30]
    if above:
        chosen = max(above, key=lambda s: s[1])
        return chosen[2], chosen[4]
    if tab_systems:
        chosen = min(tab_systems, key=lambda s: abs(s[0] - band_top))
        return chosen[2], chosen[4]
    return [], []


def _analyze_with_ink(
    ink: np.ndarray,
    img: Image.Image,
    status: EngineStatus,
    work_dir: Path,
    page_no: int = 1,
    ocr_ink: np.ndarray | None = None,
    cover: tuple[list[tuple[int, int, int]], list[tuple[int, int, int]], set[int]] | None = None,
    tab_ranges: list[tuple[int, int]] | None = None,
    tab_bar_cols: list[float] | None = None,
    tab_bar_strong: list[float] | None = None,
    tab_systems: list[tuple[int, int, list[float], list[float]]] | None = None,
) -> list[OcrLine]:
    bands = find_bands(ink)
    if not bands:
        return []
    # 獨立的 Tesseract 呼叫（逐字/整列/歌詞雙變體）平行執行；
    # workers=1 時 executor 為 None，全程串行（行為與優化前相同）。
    workers = _ocr_workers()
    executor = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        return _analyze_bands(
            ink, img, status, work_dir, page_no, ocr_ink, cover, bands, executor,
            tab_ranges=tab_ranges, tab_bar_cols=tab_bar_cols,
            tab_bar_strong=tab_bar_strong, tab_systems=tab_systems,
        )
    finally:
        if executor is not None:
            executor.shutdown(wait=True)


def _analyze_bands(
    ink: np.ndarray,
    img: Image.Image,
    status: EngineStatus,
    work_dir: Path,
    page_no: int,
    ocr_ink: np.ndarray | None,
    cover: tuple[list[tuple[int, int, int]], list[tuple[int, int, int]], set[int]] | None,
    bands: list[Band],
    executor: ThreadPoolExecutor | None,
    tab_ranges: list[tuple[int, int]] | None = None,
    tab_bar_cols: list[float] | None = None,
    tab_bar_strong: list[float] | None = None,
    tab_systems: list[tuple[int, int, list[float], list[float]]] | None = None,
) -> list[OcrLine]:
    """單路徑頁面分析（遮罩路或原始路）。

    執行順序（結果與逐列串行版相同，僅呼叫時機重排）：
    1. 字形幾何預建＋跨列小節線投票。
    2. 各列獨立的 Tesseract 任務（標頭/整列/歌詞/和弦）預先平行送出。
    3. 逐列路由判定（標頭/高列/歌詞/音符），音符列做接受預篩與
       CNN 裁決，收集待批次辨識字形。
    4. 待辨識字形以多頁 TIFF 批次完成 psm 10/8 與放寬救援。
    5. 逐列完成小節線裁決、整列對齊映射與接受門檻判定。
    """
    from concurrent.futures import Future

    digit_lang = pick_digit_lang(status)
    lyric_lang = pick_lyric_lang(status)
    page_w = ink.shape[1]
    work_dir.mkdir(parents=True, exist_ok=True)
    head_results: list[OcrLine] = []
    band_lines: dict[int, list[OcrLine]] = {}

    def submit(fn, *args, **kwargs):
        if executor is not None:
            return executor.submit(fn, *args, **kwargs)
        fut: Future = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001
            fut.set_exception(exc)
        return fut

    # 頁首標頭補讀：稀疏標頭（如「1=F 2/4」）每列墨量低於分帶門檻，
    # 不會形成 band，調號/拍號因而遺失（拍號遺失會使小節切分退回
    # 4/4 假設）。第一個 band 上方若有墨，整段裁切以 psm 6 補讀，
    # 命中調號/拍號才加入 meta 列。
    first_top = bands[0].win_top
    if first_top > 40 and float(ink[:first_top].mean()) > 0.0005:
        head_strip = img.crop((0, 0, page_w, first_top))
        head_text, head_conf = _run_tess(
            status, head_strip, work_dir / ("ph-%d.png" % page_no),
            ocr_languages(status, "chi_tra+eng"), 6,
        )
        compact = re.sub(r"\s+", "", head_text or "")
        if _is_meta(head_text) or "1=" in compact or re.search(r"\d\s*/\s*\d", head_text or ""):
            head_results.append(
                _line(" ".join((head_text or "").split()), head_conf, Band(top=0, bottom=first_top))
            )

    # 第一遍：建置各列字形幾何，供跨列小節線投票與 TAB 內部列判定。
    # 同一頁各譜行的小節線 x 座標大致對齊；≥2 列共同支持的欄位視為
    # 確認小節線，可裁決單列偵測未確認的瘦高字形（「1」vs 小節線）。
    if tab_systems is None:
        tab_systems = _tab_bar_columns_by_system(
            ocr_ink if ocr_ink is not None else ink, tab_ranges
        )
    if tab_bar_cols is None:
        tab_bar_cols = [c for _a, _b, cs, _s, _m in tab_systems for c in cs]
    if tab_bar_strong is None:
        tab_bar_strong = [c for _a, _b, _cs, ss, _m in tab_systems for c in ss]

    prebuilt: dict[int, RowGeom] = {}
    expanded_bands: dict[int, Band] = {}
    tab_bands: set[int] = set()
    for bi, band in enumerate(bands):
        if _looks_like_tab(ink, band):
            tab_bands.add(bi)
            continue
        eband = band
        if ocr_ink is not None:
            # 視窗向外擴展至墨跡空白列為止（上限 36px）：遮罩若誤擦
            # 數字本體，band.top 會落在數字下半部，固定擴展量不足以
            # 找回本體；沿未遮罩墨的連續墨列擴展可完整回收。
            win_top = max(0, band.win_top - 8)
            limit_top = max(0, band.top - 36)
            while win_top > limit_top and float(ocr_ink[win_top - 1].mean()) > 0.003:
                win_top -= 1
            win_bottom = min(ink.shape[0], band.win_bottom + 14)
            limit_bottom = min(ink.shape[0], band.bottom + 36)
            while win_bottom < limit_bottom and float(ocr_ink[win_bottom].mean()) > 0.003:
                win_bottom += 1
            eband = Band(top=band.top, bottom=band.bottom, win_top=win_top, win_bottom=win_bottom)
        expanded_bands[bi] = eband
        band_tab_cols, band_tab_main = _tab_cols_for_band(tab_systems, band.top)
        prebuilt[bi] = build_glyphs(
            ocr_ink if ocr_ink is not None else ink,
            eband,
            band_tab_cols,
            band_tab_main,
        )
        prebuilt[bi].tab_cols = band_tab_cols
        prebuilt[bi].tab_main_cols = band_tab_main

    # 主導字高取「簡譜樣」列的 75 分位：TAB 品格列小節線候選多、
    # 字高小，若以 bar_candidates 篩選會讓主導字高被品格字高污染，
    # TAB 列過濾隨之失效（《十年》實測）。歌詞列漢字字高大於數字
    # （《月亮》歌詞 68px vs 數字 52px），以數字字形寬高比中位數
    # ≤0.88 排除歌詞列（漢字寬高比約 1.0，數字約 0.6–0.8）。
    def _digit_aspect_median(r: RowGeom) -> float:
        aspects = sorted(
            g.comp.w / float(max(1, g.comp.h))
            for g in r.glyphs
            if g.kind == "digit"
        )
        return aspects[len(aspects) // 2] if aspects else 1.0

    # 主導字高以「數字字形數加權中位數」估計：歌詞列/和弦列的
    # 數字字形數少，真數字列權重占絕對多數，加權中位數穩定落在
    # 真數字字高（單純分位數會被少數大字高列拉偏，實測主導字高
    # 在 26–69 之間漂移、連帶小字列與 TAB 過濾失效）。
    def _weighted_dominant(cands: list[tuple[float, int]]) -> float:
        if not cands:
            return 0.0
        cands = sorted(cands)
        total = sum(w for _, w in cands)
        acc = 0
        for dh, w in cands:
            acc += w
            if acc >= total / 2:
                return dh
        return cands[-1][0]

    note_dhs = [
        (r.met.dh, len([g for g in r.glyphs if g.kind == "digit"]))
        for r in prebuilt.values()
        if len([g for g in r.glyphs if g.kind == "digit"]) >= 8
        and r.text_score <= 3.0
        and _digit_aspect_median(r) <= 0.88
    ]
    if not note_dhs:
        note_dhs = [
            (r.met.dh, len([g for g in r.glyphs if g.kind == "digit"]))
            for r in prebuilt.values()
            if len([g for g in r.glyphs if g.kind == "digit"]) >= 8
            and r.text_score <= 3.0
        ]
    if not note_dhs:
        note_dhs = [
            (r.met.dh, len([g for g in r.glyphs if g.kind == "digit"]))
            for r in prebuilt.values()
            if len([g for g in r.glyphs if g.kind == "digit"]) >= 8
        ]
    dominant_dh = _weighted_dominant(note_dhs)

    # 小節線投票只採信簡譜數字列的候選：TAB 列的小節線 x 位置與
    # 簡譜小節邊界未必一致（TAB 專屬小節線會在簡譜列中段插入假
    # 小節線、切碎真小節，《十年》實測覆蓋率損失主因）。
    cand_centers: list[tuple[float, int]] = []
    for bi, r in prebuilt.items():
        if dominant_dh and r.met.dh < dominant_dh * 0.75:
            continue
        for bx0, bx1 in r.bar_candidates:
            cand_centers.append(((bx0 + bx1) / 2.0, bi))
    cand_centers.sort()
    confirmed_cols: list[float] = []
    cluster: list[tuple[float, int]] = []
    for center, bi in cand_centers + [(float("inf"), -1)]:
        if cluster and center - cluster[-1][0] > 8:
            if len({b for _, b in cluster}) >= 2:
                confirmed_cols.append(sum(c for c, _ in cluster) / len(cluster))
            cluster = []
        if bi >= 0:
            cluster.append((center, bi))

    # TAB 譜線系統列（遮罩路徑）：核心列落在譜線系統內且字高明顯小於
    # 簡譜列者為 TAB 品格數字列，跳過音符處理，避免假小節增生。
    staff_rows: set[int] = set()
    if ocr_ink is not None:
        staff_rows = set(int(y) for y in np.nonzero((ink != ocr_ink).any(axis=1))[0])

    def _apply_bar_votes(row: RowGeom) -> None:
        for g in row.glyphs:
            if g.bar_like and any(abs(g.comp.cx - col) <= 8 for col in confirmed_cols):
                g.kind = "bar"
                g.bar_like = False
        digit_gs = sorted(
            (g for g in row.glyphs if g.kind == "digit"), key=lambda g: g.comp.x0
        )
        if len(digit_gs) < 8 or (dominant_dh and row.met.dh < dominant_dh * 0.75):
            return
        xs = [g.comp.cx for g in digit_gs]
        row_cand_centers = [(a + b) / 2.0 for a, b in row.bar_candidates]
        # 跨列確認欄補入：僅在本列已有小節線候選佐證（±12px）時
        # 補入（候選存在但字形插入被黏連數字擋下者）。各譜行小節
        # 寬度不同，別列的小節線 x 位置在本列可能落在小節中段，
        # 無本列佐證的補入會切碎真小節（《十年》p2 實測）。
        for col in confirmed_cols:
            if not any(abs(col - c) <= 12 for c in row_cand_centers):
                continue
            if not (min(xs) - 4 <= col <= max(xs) + 4):
                continue
            if any(abs(g.comp.cx - col) <= 5 for g in row.glyphs):
                continue
            bx0, bx1 = int(col) - 1, int(col) + 1
            row.glyphs.append(Glyph(comp=_bar_comp_from_columns(ocr_ink if ocr_ink is not None else ink, bx0, bx1, Band(top=0, bottom=0), row.met), kind="bar"))
        # TAB 小節線欄補入：TAB 與簡譜同譜行的小節邊界對齊；簡譜
        # 小節線漏檢（印刷淡/與數字黏連）時，TAB 欄落在小節邊界
        # 寬間隙者補入。邊界間隙（兩側字形邊緣距）明顯寬於小節
        # 內間隙（實測邊界 70–118px、小節內約 38px，dh≈31），
        # 以邊緣間隙 ≥1.5*dh 排除對齊數字位置的 TAB 符桿欄；
        # 延音線字形同列入間隙計算（全音符小節尾端小節線靠此
        # 補入）。補入者為弱證據小節線，切分時由拍數裁決。
        note_gs = sorted(
            (g for g in row.glyphs if g.kind in ("digit", "dash")),
            key=lambda g: g.comp.x0,
        )
        for col in row.tab_cols:
            if not (min(xs) - 4 <= col <= max(xs) + 4):
                continue
            # TAB 符桿欄以音符間距（約 36px）週期出現：左右兩側
            # 皆有近鄰欄（<40px）或任一側極近（<22px）者為符桿
            # 欄。小節線欄右側常有下小節首音符桿欄（約 39px，
            # 《十年》p2 m3|m4 欄 1566 實測），僅單側近鄰不排除。
            _left_n = [c for c in row.tab_cols if c < col - 1]
            _right_n = [c for c in row.tab_cols if c > col + 1]
            _dl = col - max(_left_n) if _left_n else 999.0
            _dr = min(_right_n) - col if _right_n else 999.0
            if (_dl < 40 and _dr < 40) or _dl < 22 or _dr < 22:
                continue
            if any(abs(g.comp.cx - col) <= 5 for g in row.glyphs):
                continue
            left = [g for g in note_gs if g.comp.x1 < col]
            right = [g for g in note_gs if g.comp.x0 > col]
            if not left or not right:
                continue
            # 邊緣間隙門檻 2.6*dh：真小節邊界間隙實測 110–190px，
            # 小節內符桿欄間隙約 75px（《十年》p3 m10 欄 985
            # 實測），2.0*dh 無法區分。主層欄（覆蓋率 ≥0.8 的
            # TAB 強小節線欄）且欄位居間隙中央（兩側字緣距皆
            # ≥0.8*dh）者放寬至 1.8*dh：密集列真邊界間隙僅
            # 約 2.1*dh（《十年》p2 m18|m19 欄 758 實測），
            # 符桿欄貼近音符字緣，不符合中央條件。
            _gap = right[0].comp.x0 - left[-1].comp.x1
            _is_main = any(abs(col - c) <= 4 for c in row.tab_main_cols)
            _centered = (
                col - left[-1].comp.x1 >= row.met.dh * 0.8
                and right[0].comp.x0 - col >= row.met.dh * 0.8
            )
            if _gap < row.met.dh * (1.8 if (_is_main and _centered) else 2.6):
                continue
            # 欄至字緣距離以數字字形計：減時線字形 x 範圍與數字
            # 重疊，其右緣不是數字邊緣，會誤擋真邊界欄（《十年》
            # p3 欄 952 實測）。
            dleft = [g for g in digit_gs if g.comp.x1 < col]
            dright = [g for g in digit_gs if g.comp.x0 > col]
            if dleft and col - dleft[-1].comp.x1 < row.met.dh * 0.35:
                continue
            if dright and dright[0].comp.x0 - col < row.met.dh * 0.35:
                continue
            bx0, bx1 = int(col) - 1, int(col) + 1
            row.glyphs.append(Glyph(comp=_bar_comp_from_columns(ocr_ink if ocr_ink is not None else ink, bx0, bx1, Band(top=0, bottom=0), row.met), kind="bar", tab_inserted=True))
        row.glyphs.sort(key=lambda g: g.comp.x0)

    # --- 預檢：決定各列是否進入路由，並預先送出獨立 OCR 任務 ---
    # 跳過吉他六線譜(TAB)：不是簡譜/歌詞內容列。不可用「列高
    # 35–70px」當跳過條件——1080px 照片的簡譜數字列正好 35–42px，
    # 該條件會誤殺所有數字列（2026-12-10 就緒實測 0/5 主因）。
    # TAB 判定只用幾何特徵 _looks_like_tab。
    ctxs: dict[int, dict] = {}
    for bi, band in enumerate(bands):
        if bi in tab_bands:
            ctxs[bi] = {"kind": "tab", "band": band}
            continue
        band = expanded_bands.get(bi, band)
        row = prebuilt.get(bi)
        if row is None:
            continue
        # 圈號和弦列路由：含 ≥3 個寬高皆 ≥1.25*dh 的大元件（和弦
        # 圈）且小節線候選稀少者是和弦列，圈內數字不可當音符讀
        # （《月亮》實測每譜行插入 4 個假數字）。真數字列無此大
        # 元件（黏連數字對已拆分、寬高比 <1.25）。
        # 路由計數只算核心列內的字形：擴展窗涵蓋的相鄰列字形
        # （被垂直排除標為 chord 者）不應觸發和弦路由誤殺本列。
        def _in_core(g: Glyph) -> bool:
            return band.top - 2 <= g.comp.cy <= band.bottom + 2

        wide_n = len(
            [
                g
                for g in row.glyphs
                if _in_core(g)
                and g.comp.w >= row.met.dh * 1.25
                and g.comp.h >= row.met.dh * 1.25
            ]
        )
        if wide_n >= 3 and len(row.bar_candidates) <= 3:
            ctxs[bi] = {"kind": "tab", "band": band}
            continue
        # 和弦圖帶路由：和弦圈/方格字形 ≥3 且小節線候選 ≤1 者是
        # 和弦圖帶（指法數字不可當音符），走和弦 OCR。
        chord_n_pre = len(
            [g for g in row.glyphs if g.kind == "chord" and _in_core(g)]
        )
        if chord_n_pre >= 3 and len(row.bar_candidates) <= 1:
            ctxs[bi] = {"kind": "tab", "band": band}
            continue
        # TAB 系統範圍列過濾（雙路徑）：核心落在 TAB 譜線系統範圍
        # 內且字高明顯小於全頁主導字高（品格數字）→ 跳過。簡譜
        # 數字列字高接近主導字高，不受影響。
        if tab_ranges and dominant_dh and row.met.dh < dominant_dh * 0.75:
            core_h = max(1, band.bottom - band.top)
            tab_overlap = sum(
                max(0, min(band.bottom, y1) - max(band.top, y0))
                for y0, y1 in tab_ranges
            )
            if tab_overlap >= 0.5 * core_h:
                continue
        # TAB 譜線系統內部列（品格數字）：核心列過半落在譜線系統列內
        # 且字高明顯小於簡譜列 → 跳過，避免 TAB 數字被讀成假音符列。
        if staff_rows:
            core_rows = range(band.top, band.bottom)
            overlap = sum(1 for y in core_rows if y in staff_rows)
            overlap_frac = overlap / max(1, len(core_rows)) if core_rows else 0.0
            # 譜線系統內且無小節線證據的列是 TAB 品格/譜線殘片；
            # 真簡譜列不落在譜線系統列內，且必有小節線候選。
            if overlap_frac >= 0.3 and len(row.bar_candidates) <= 1:
                continue
            if dominant_dh and row.met.dh < dominant_dh * 0.8 and overlap_frac >= 0.5:
                continue
        _apply_bar_votes(row)
        glyphs = row.glyphs
        digit_glyphs = [g for g in glyphs if g.kind == "digit"]
        # 雙路徑短路（僅原始路）：遮罩路已覆蓋此 band 時跳過 OCR，
        # 合併結果不變（見 _raw_band_covered）。
        if cover is not None and _raw_band_covered(
            band, len(digit_glyphs), cover[0], cover[1], cover[2]
        ):
            continue
        # 過濾純雜訊：若字團數太少（<3）且沒有小節線，就跳過
        if len(glyphs) < 3 and len([g for g in glyphs if g.kind == "bar"]) < 2:
            continue
        ctxs[bi] = {
            "kind": "row",
            "band": band,
            "row": row,
            "glyphs": glyphs,
            "digit_glyphs": digit_glyphs,
            "strong_geom": _strong_note_geom(glyphs),
            "strip": _crop_band(img, band, page_w),
            "tag": "p%d-b%d" % (page_no, bi),
        }

    chord_futs = {}
    header_futs = {}
    strip_futs = {}
    lyric_futs = {}
    for bi, ctx in ctxs.items():
        band = ctx["band"]
        tag = "p%d-b%d" % (page_no, bi)
        if ctx["kind"] == "tab":
            chord_futs[bi] = submit(
                _chord_line_ocr, status, img, band, page_w, work_dir, tag
            )
            continue
        strip = ctx["strip"]
        # 標頭 OCR 僅在會被使用的列送出：前 3 列非強音符列，或可能
        # 進入高列分流（band.height >= tall_limit）者。放大頁面數字
        # 列高 69–84px，舊門檻 55px 會讓每列都白跑一次標頭 OCR。
        tall_limit_pre = max(55, int(dominant_dh * 1.55)) if dominant_dh else 55
        if (bi <= 2 and not ctx["strong_geom"]) or band.height >= tall_limit_pre:
            header_futs[bi] = submit(
                _run_tess, status, strip, work_dir / ("h-%s.png" % tag), digit_lang, 7
            )
        # 整列 psm 6 改為按需補跑（見路由迴圈）：psm 7 證據足夠時
        # psm 6 結果不會被選用（選用規則取數字數/信心較高者，
        # psm 7 數字數已達字形數且信心 ≥50 時 psm 6 不可能勝出
        # 改變下游判定，實測基準輸出不變）。
        strip_futs[bi] = (
            submit(_run_tess, status, strip, work_dir / ("d-%s.png" % tag), digit_lang, 7, DIGITS + "|-"),
            None,
        )
        row = ctx["row"]
        geom_veto = row.text_score < NOTE_MAX_WIDTH_RATIO and row.comps_per_cluster < 2.6
        if not ctx["strong_geom"] and lyric_lang != "eng" and not geom_veto:
            lyric_futs[bi] = submit(
                _lyric_ocr, status, img, band, page_w,
                work_dir / ("s-%s.png" % tag), lyric_lang, None,
            )

    # --- 路由判定與字形準備 ---
    pending_bands: list[tuple[int, dict]] = []
    all_pending: list[_PendingGlyph] = []
    for bi in sorted(ctxs):
        ctx = ctxs[bi]
        band = ctx["band"]
        if ctx["kind"] == "tab":
            # 裁上 1/3 看有沒有和弦名文字
            chord_text, chord_conf = chord_futs[bi].result()
            if chord_text:
                band_lines[bi] = [_line(chord_text, chord_conf, band)]
            continue
        row = ctx["row"]
        glyphs = ctx["glyphs"]
        digit_glyphs = ctx["digit_glyphs"]
        strong_geom = ctx["strong_geom"]
        strip = ctx["strip"]
        tag = ctx["tag"]

        # 前幾列先確認是不是調號／拍號／速度標頭，不然會被從數字列讀成一堆音符
        # 強音符幾何列的標頭結果必被丟棄（見下方 _strong_note），跳過 OCR。
        if bi <= 2 and not strong_geom:
            head, hconf = header_futs[bi].result()
            # 強音符證據（≥2 小節線字形＋≥4 數字字形）的列不是標頭：
            # 音符列雜訊（如「6/16/」）會命中 META_TIME 誤判（階段三
            # jp_clean_f_24 第 3 列實測）。
            _strong_note = (
                len([g for g in glyphs if g.kind == "bar"]) >= 2 and len(digit_glyphs) >= 4
            )
            if _is_meta(head) and not _strong_note:
                band_lines[bi] = [_line(head, hconf, band)]
                continue

        # --- 高列（元信息／和弦方格／表頭）分流 ---
        # band 高度明顯大於數字列基準高時，通常是標頭、和弦方格或
        # 圖表區，不是簡譜數字列。門檻以 dominant_dh 為基準（放大頁面
        # 數字列可達 75px，絕對門檻 55px 會把數字列全數誤路由，
        # 《月亮代表我的心》實測整頁 0 小節）；強數字幾何證據
        # （數字字形 ≥6 且小節線候選 ≥2）者直接走音符列處理。
        tall_limit = max(55, int(dominant_dh * 1.55)) if dominant_dh else 55
        strong_digit_evidence = len(digit_glyphs) >= 6 and len(row.bar_candidates) >= 2
        if band.height >= tall_limit and not strong_digit_evidence:
            head, hconf = header_futs[bi].result()
            head_clean = " ".join(head.split())
            # 標頭列改以中文+英文 psm 6 再讀一次：調號標記（1=G/原調1=A）
            # 在 psm 7 下常整列讀不到，psm 6 可讀出（實測 1=6/1=A）。
            if bi <= 2 and not _is_meta(head_clean):
                alt, aconf = _run_tess(
                    status, strip, work_dir / ("hm-%s.png" % tag),
                    ocr_languages(status, "chi_tra+eng"), 6,
                )
                if "1=" in alt.replace(" ", "") or _is_meta(alt):
                    head_clean = " ".join(alt.split())
                    hconf = aconf
            # 元信息（含調號/拍號/Capo）
            if _is_meta(head_clean):
                band_lines[bi] = [_line(head_clean, hconf, band)]
                continue
            # 幾乎全是 A-G 升降記號 → 和弦名行
            letters = re.findall(r"[A-Ga-g]", head_clean)
            if len(letters) >= 2 and len(letters) >= len([c for c in head_clean if c.isalnum()]) * 0.4:
                band_lines[bi] = [_line(head_clean, hconf, band)]
                continue
            # 用精準裁切提取和弦名稱文字（位於方格正上方的純文字行）
            chord_text, chord_conf = _chord_line_ocr(
                status, img, band, page_w, work_dir, tag
            )
            if chord_text:
                band_lines[bi] = [_line(chord_text, chord_conf, band)]
                continue
            # 讀不出足夠數字的圖形區（和弦方格）：整行只取極少數字 → 跳過逐字OCR。
            # 但字形幾何已有 ≥8 個數字字形者是真數字列（整列 OCR 失敗
            # 不代表沒有數字），不可吞掉，落回音符列逐字處理。
            if len(re.findall(r"[0-7]", head_clean)) < 2 and len(digit_glyphs) < 8:
                band_lines[bi] = [_line(head_clean, hconf, band)]
                continue

        # 和弦字母列路由：字高明顯小於主導字高且幾乎無小節線候選的
        # 列，多為 TAB 上方的和弦名稱列（G/C/Am…），字母被數字白名單
        # 誤讀成 0/4/5/6 假數字（《十年》實測每譜行一列假小節）。
        # 以 eng OCR 驗證和弦 token，成立者輸出和弦列、不走音符處理。
        if (
            dominant_dh
            and row.met.dh < dominant_dh * 0.85
            and len(row.bar_candidates) <= 1
            and len(digit_glyphs) >= 6
        ):
            # 緊裁 band 核心並放大 2x：含 TAB 的擴展視窗會讓 eng OCR
            # 整列崩壞（實測和弦 token 1 個 vs 緊裁 5 個）。
            ccrop = img.crop((0, band.top, page_w, band.bottom))
            ccrop = ccrop.resize(
                (ccrop.width * 2, ccrop.height * 2), Image.LANCZOS
            )
            ctext, cconf = _run_tess(
                status, ccrop, work_dir / ("ch-%s.png" % tag), "eng", 7
            )
            valid_chords = [
                t for t in ctext.split() if t and CHORD_TOKEN.match(t)
            ]
            if len(valid_chords) >= 2:
                band_lines[bi] = [_line(" ".join(valid_chords), cconf, band)]
                continue

        # 優先用中文模型確認是不是歌詞列（最可靠）；
        # 未安裝中文語言包時退回幾何備援規則。
        strip_png = work_dir / ("s-%s.png" % tag)
        # 強音符幾何列跳過歌詞 OCR：下方強數字證據否決必將 is_lyric
        # 設為 False；數字辨識失敗的 fallback 仍會補跑 _lyric_ocr，
        # 輸出與全跑相同（TAB 基準此項占單頁約 1/5 耗時）。
        if strong_geom:
            is_lyric, ltext, lconf = False, "", 0.0
        elif lyric_lang == "eng":
            is_lyric, ltext, lconf = False, "", 0.0
        elif bi in lyric_futs:
            is_lyric, ltext, lconf = _lyric_verdict(*lyric_futs[bi].result())
        else:
            # 幾何否決：字團窄且元件單純者必為數字列
            is_lyric, ltext, lconf = False, "", 0.0
        # 強數字證據否決歌詞判定：歌詞列不可能含小節線。實測 Last Dance
        # 第 2–4 譜行的數字列（24–32 個數字字形、5–9 條小節線）被
        # chi_tra 硬湊漢字誤判為歌詞後整列丟棄，是覆蓋率低的主因。
        bar_glyphs = [g for g in glyphs if g.kind == "bar"]
        # 門檻 4 而非 8：2/4 拍譜行每列僅約 7 個數字字形（階段三
        # jp_clean_f_24 實測整列被誤判歌詞丟棄）；歌詞列不可能含
        # ≥2 條小節線字形，4 個數字字形已足以否決。
        if len(bar_glyphs) >= 2 and len(digit_glyphs) >= 4:
            is_lyric = False
        if not is_lyric and lyric_lang == "eng":
            is_lyric = (
                row.text_score >= TEXT_WIDTH_RATIO
                or row.comps_per_cluster >= TEXT_COMPS_PER_CLUSTER
            )
            if is_lyric:
                ltext, lconf = _lyric_ocr(status, img, band, page_w, strip_png, lyric_lang, executor)

        if is_lyric or not digit_glyphs:
            if not ltext and digit_glyphs:
                ltext, lconf = _lyric_ocr(status, img, band, page_w, strip_png, lyric_lang, executor)
            if not ltext:
                # 沒有歌詞文字且沒有數字 → 純雜訊（只有小節線等），跳過
                continue
            # 信度過低者視為雜訊（如 37px 寬帶被 chi_tra 硬湊出漢字）
            if lconf < 50.0:
                continue
            band_lines[bi] = [_line(ltext, lconf, band)]
            continue

        # --- 音符列：整列辨識先行，逐字辨識互補 ---
        # 整列數字 OCR（psm 7/6 + 白名單）：逐字 psm 10 對斜體/粗體
        # 數字失敗率高；整列辨識保留上下文，實測可補回逐字漏讀的
        # 數字。整列結果供接受預篩與逐字共識短路使用。
        strip_text, strip_conf = strip_futs[bi][0].result()
        _d7 = [c for c in strip_text if c in DIGITS]
        # psm 6 按需補跑：psm 7 數字數未達字形數或信心 <65 時才跑
        # （psm 6 勝出條件為數字更多或同數信心更高；psm 7 已滿額
        # 且信心 ≥65 時，下游門檻判定不受 psm 6 影響）。
        if len(_d7) < len(digit_glyphs) or strip_conf < 65.0:
            strip_text6, strip_conf6 = submit(
                _run_tess, status, strip, work_dir / ("d6-%s.png" % tag),
                digit_lang, 6, DIGITS + "|-",
            ).result()
            _d6 = [c for c in strip_text6 if c in DIGITS]
            if (len(_d6), strip_conf6) > (len(_d7), strip_conf):
                strip_text, strip_conf = strip_text6, strip_conf6
        strip_digits = [c for c in strip_text if c in DIGITS]

        # 音符列接受預篩：strong 需小節線 ≥3 且數字字形 ≥6；medium
        # 需數字字形 ≥6、整列證據成立且字團寬比 ≤1.0。兩者皆不
        # 可能時，本列不可能成為音符列（TAB 殘片/圖形區為主），
        # 跳過逐字辨識，直接走與「數字辨識失敗」相同的歌詞
        # fallback 判定（相同文字/信心門檻），數字輸出不變。
        # bar_like 字形轉小節線後數字數只會減少、整列證據只會更容易
        # 成立，故預篩以「轉換後最寬鬆」的數字數評估 medium 可能性，
        # 確保不誤跳可能通過的列。
        bar_like_n = len([g for g in glyphs if g.bar_like])
        bar_potential = len([g for g in glyphs if g.kind == "bar"]) + bar_like_n
        strip_ok_possible = (
            len(strip_digits) >= max(1, len(digit_glyphs) - bar_like_n) * 0.6
            and strip_conf >= 35.0
        )
        can_strong = bar_potential >= 3 and len(digit_glyphs) >= 6
        can_medium = (
            len(digit_glyphs) >= 6 and strip_ok_possible and row.text_score <= 1.0
        )
        if not (can_strong or can_medium):
            text, conf = ltext, lconf
            # 與原「數字辨識失敗」fallback 相同：無歌詞文字時補跑
            # 歌詞 OCR（幾何否決的混合列仍可能含真歌詞，實測
            # IMG_5699 歌詞列即屬此類，不可跳過）。
            if not text:
                text, conf = submit(
                    _lyric_ocr, status, img, band, page_w, strip_png, lyric_lang, None
                ).result()
            if (
                text.strip()
                and conf >= 50.0
                and len(text.strip()) >= 4
                and len([c for c in text if c.strip()]) >= 2
            ):
                band_lines[bi] = [_line(text, conf, band)]
            continue

        pending = _prepare_glyphs(
            img, digit_glyphs, ocr_ink if ocr_ink is not None else ink, strip_digits
        )
        all_pending.extend(pending)
        ctx.update(
            {
                "pending": pending,
                "strip_digits": strip_digits,
                "strip_conf": strip_conf,
                "ltext": ltext,
                "lconf": lconf,
                "strip_png": strip_png,
            }
        )
        pending_bands.append((bi, ctx))

    # --- 批次逐字辨識（多頁 TIFF，一次呼叫讀全部待辨識字形）---
    _batch_finalize_glyphs(status, all_pending, work_dir, digit_lang, executor)

    # --- 音符列定案：小節線裁決、整列對齊、接受門檻 ---
    for bi, ctx in pending_bands:
        band = ctx["band"]
        row = ctx["row"]
        glyphs = ctx["glyphs"]
        digit_glyphs = ctx["digit_glyphs"]
        strip_digits = ctx["strip_digits"]
        strip_conf = ctx["strip_conf"]
        ltext, lconf = ctx["ltext"], ctx["lconf"]
        strip_png = ctx["strip_png"]
        confs: list[float] = []
        for item in ctx["pending"]:
            ch, cf = item.result if item.result is not None else ("", 0.0)
            item.glyph.char = ch
            item.glyph.conf = cf
            confs.append(cf if ch else 0.0)

        # 小節線疑似字形（bar_like）裁決：辨識不出數字、或只以低信心
        # 讀成「1」者，轉回小節線；高信心「1」保留為數字。
        # 須在整列對齊前完成，否則整列 OCR 會把小節線補成「1」。
        converted = False
        for g in glyphs:
            # 極窄莖元件（寬 ≤0.22*dh）是小節線莖而非數字「1」
            # （「1」寬約 0.35*dh）：OCR 可能把莖+減時線讀成「2」，
            # 直接轉小節線（《十年》p2 實測）。
            if g.bar_like and g.comp.w <= row.met.dh * 0.22:
                g.kind = "bar"
                g.char = ""
                g.conf = 0.0
                # 莖碎片轉小節線是弱證據（非候選確認），切分時
                # 由拍數裁決，避免碎片莖強切真小節。
                g.tab_inserted = True
                converted = True
            elif g.bar_like and (not g.char or (g.char == "1" and g.conf < 60.0)):
                g.kind = "bar"
                g.char = ""
                g.conf = 0.0
                g.tab_inserted = True
                converted = True
        if converted:
            digit_glyphs = [g for g in glyphs if g.kind == "digit"]
            confs = [g.conf if g.char else 0.0 for g in digit_glyphs]

        # 以序列對齊把整列數字映射回字形位置：逐字 OCR 在被遮罩
        # 切碎的列上失敗率高（大量 ?），整列辨識保留上下文較準。
        # 對齊後以整列數字為準，但逐字高信心（>=75）且與整列衝突
        # 時保留逐字結果。
        insertions: dict[int, list[str]] = {}
        if len(strip_digits) >= max(4, len(digit_glyphs) * 0.6):
            mapping, insertions = _align_sequences(
                [g.char for g in digit_glyphs], strip_digits
            )
            cnn_acc = {
                id(p.glyph) for p in ctx["pending"] if p.cnn_accepted
            }
            # CNN 定案與整列衝突者以逐字 Tesseract 第三方裁決：
            # CNN 在未見字型會高信心誤判（「3」→「5」0.98），整列
            # OCR 對齊位置也可能錯位，逐字 Tesseract 對單一字形
            # 最可靠（《十年》p3 實測）。
            verify: dict[int, tuple[str, float]] = {}
            conflicts = [
                (idx, ch)
                for idx, ch in mapping.items()
                if digit_glyphs[idx].char
                and digit_glyphs[idx].char != ch
                and id(digit_glyphs[idx]) in cnn_acc
                and strip_conf >= 35.0
            ]
            if conflicts:
                crop_by_id = {id(p.glyph): p.crop for p in ctx["pending"]}
                vres = _tess_batch_chunked(
                    status,
                    [crop_by_id[id(digit_glyphs[idx])] for idx, _ in conflicts],
                    work_dir,
                    "verify",
                    digit_lang,
                    10,
                    DIGITS,
                    executor,
                )
                for (idx, _ch), res in zip(conflicts, vres):
                    verify[idx] = _best_from_tess(res, None)
            for idx, ch in mapping.items():
                g = digit_glyphs[idx]
                if idx in verify:
                    vch, vcf = verify[idx]
                    if vch == ch:
                        g.char = ch
                        g.conf = max(g.conf, strip_conf * 0.9, vcf)
                    elif vch == g.char:
                        pass
                    elif vch and vcf >= 50.0:
                        g.char = vch
                        g.conf = vcf
                    continue
                if g.char and g.char != ch and g.conf >= 75.0:
                    continue
                g.char = ch
                g.conf = max(g.conf, strip_conf * 0.9)
            confs = [g.conf if g.char else 0.0 for g in digit_glyphs]
            # 僅在整列證據夠強時補入漏檢數字，避免整列誤讀污染
            if strip_conf < 35.0 or len(strip_digits) <= len(digit_glyphs):
                insertions = {}

        # 弱小節線序號：TAB 欄補入的小節線在 token 串中的 '|' 序號，
        # 供小節切分 DP 以拍數裁決（TAB 符桿欄可能誤入）。
        weak_bars: list[int] = []
        bar_ordinal = -1
        for g in glyphs:
            if g.kind == "bar":
                bar_ordinal += 1
                if g.tab_inserted:
                    weak_bars.append(bar_ordinal)
        if insertions:
            parts: list[str] = []
            di = 0
            for g in glyphs:
                if g.kind == "digit":
                    parts.extend(insertions.get(di, []))
                    di += 1
                tok = g.token()
                if tok:
                    parts.append(tok)
            parts.extend(insertions.get(di, []))
            token_text = " ".join(parts)
        else:
            token_text = " ".join(g.token() for g in glyphs if g.token())
        if not token_text.strip():
            continue

        # 若整列幾乎讀不到數字，退回文字辨識，避免產生一整列 `?`
        good = sum(1 for g in digit_glyphs if g.char)
        if digit_glyphs and good < len(digit_glyphs) * 0.34:
            text, conf = ltext, lconf
            if not text:
                text, conf = _lyric_ocr(status, img, band, page_w, strip_png, lyric_lang, executor)
            if text.strip():
                # 信度過低者視為雜訊（Tesseract 回傳 0-100 尺度）
                if conf < 50.0:
                    continue
                # 太短的文字也視為雜訊
                if len(text.strip()) >= 4 and len([c for c in text if c.strip()]) >= 2:
                    band_lines[bi] = [_line(text, conf, band)]
                    continue
            # 沒有歌詞文字、數字也全讀不出 → 純雜訊，跳過
            continue

        # 音符列接受門檻：逐字 OCR 改為只留筆畫後，歌詞字母/TAB 殘片/
        # 和弦方格也更容易被讀成數字，必須以結構證據把關，否則假小節
        # 大量增生（範例圖曾由 8 小節膨脹到 18 小節）。
        recognized_digits = [g.char for g in digit_glyphs if g.char]
        bar_n = len([g for g in glyphs if g.kind == "bar"])
        strip_ok = len(strip_digits) >= len(digit_glyphs) * 0.6 and strip_conf >= 35.0
        recognized_ratio = len(recognized_digits) / max(1, len(digit_glyphs))
        # 數字字形門檻 6 而非 8：2/4 拍譜行每列僅約 7 個數字字形
        # （階段三 jp_clean_f_24 實測整列被此門檻丟棄）；≥3 條小節線
        # 與數字字形對齊的結構證據已足以排除歌詞/TAB 殘片。
        # 短列放寬：譜尾殘列僅 5 個數字字形（「1」被小節線裁決轉走
        # 後更少），但小節線 ≥4 且辨識率 ≥0.6 時結構證據已足夠
        # （《十年》p3 譜尾列實測整列被 ≥6 門檻丟棄）。
        strong_note = bar_n >= 3 and (
            len(digit_glyphs) >= 6
            or (len(digit_glyphs) >= 5 and bar_n >= 4 and recognized_ratio >= 0.6)
        ) and recognized_ratio >= (0.45 if bar_n >= 4 else 0.5)
        # TAB 品格列防線：品格數字本身是真數字、TAB 直線又提供大量
        # 假小節線，strong 條件會被整批滿足；但其 text_score 極高
        # （實測 99–332，真簡譜列 ≤4）且字高明顯小於主導字高。
        if row.text_score > 10.0 and dominant_dh and row.met.dh < dominant_dh * 0.75:
            strong_note = False
        # TAB 系統範圍防線：核心列與 TAB 譜線系統範圍重疊 ≥30%
        # 者是 TAB 品格/譜線殘片列，真簡譜列位於 TAB 系統下方、
        # 核心不重疊（《十年》p2 實測 TAB 殘片列被誤接受為音符列）。
        tab_ov_frac = 0.0
        if tab_ranges:
            core_h = max(1, band.bottom - band.top)
            tab_ov = sum(
                max(0, min(band.bottom, y1) - max(band.top, y0))
                for y0, y1 in tab_ranges
            )
            tab_ov_frac = tab_ov / core_h
            # TAB 照片（Last Dance）簡譜列緊貼 TAB 系統下方，核心列
            # 與系統範圍重疊可達 0.3+，一刀切會誤殺真簡譜列；僅當
            # 字高亦明顯偏小（品格數字）才否決 strong。
            if tab_ov_frac >= 0.3 and (
                not dominant_dh or row.met.dh < dominant_dh * 0.82
            ):
                strong_note = False
        # 和弦圖/網格防線：真簡譜列小節線數約為數字數的 1/8–1/2
        # （短小節列可達 0.56）；和弦方格與 TAB 殘片的直線數與
        # 數字數同量級甚至更多（≥0.8）。短列（數字 <10，如譜尾
        # 殘小節列）小節線比例天然偏高，不適用此防線。
        if (
            len(digit_glyphs) >= 10
            and bar_n > max(8, len(digit_glyphs) * 0.8)
            and len(row.bar_candidates) >= 8
        ):
            strong_note = False
        # 和弦圖帶防線：含 ≥3 個和弦圈/方格字形且無小節線候選者
        # 是和弦圖帶（指法數字會被誤讀成音符），不是簡譜列。
        # 用原始候選數而非 bar_n：投票補入的小節線會讓 bar_n>0。
        chord_n = len([g for g in glyphs if g.kind == "chord"])
        if chord_n >= 3 and len(row.bar_candidates) == 0:
            strong_note = False
        # 小字列防線：和弦字母列（字高約主導字高 0.63–0.81×）與
        # TAB 品格列（0.44–0.56×）的字母/品格數字會被數字白名單
        # 誤讀；真簡譜列字高 ≥0.87×主導字高（《十年》《月亮》與
        # TAB 照片實測）。
        small_glyph_row = bool(
            dominant_dh
            and row.met.dh < dominant_dh * 0.82
            and not (
                len(row.bar_candidates) >= 3
                and row.met.dh >= dominant_dh * 0.7
                and tab_ov_frac < 0.3
            )
        )
        if small_glyph_row:
            strong_note = False
        medium_note = (
            len(digit_glyphs) >= 6
            and len(recognized_digits) >= 5
            and strip_ok
            and row.text_score <= 1.0
            and not small_glyph_row
        )
        # 和弦圈列防線：字高明顯大於主導字高、含和弦圈字形且小節線
        # 候選稀少者是圈號和弦列（圈內數字會被整列 OCR 讀成假音符，
        # 《月亮》實測）；真數字列小節線候選 ≥3。
        if (
            dominant_dh
            and row.met.dh > dominant_dh * 1.1
            and chord_n >= 2
            and len(row.bar_candidates) <= 2
        ):
            strong_note = False
            medium_note = False
        if not (strong_note or medium_note):
            # 強音符幾何否決歌詞判定後接受門檻未過的列：若歌詞證據
            # 成立（漢字占比 ≥60%），仍輸出歌詞列。原流程此類列經
            # 「數字辨識失敗」fallback 輸出歌詞；CNN/整列共識使辨識率
            # 跨過 fallback 門檻（34%）但未達接受門檻時，不可遺失
            # 真歌詞列（實測 IMG_5699 歌詞列）。
            text, conf = ltext, lconf
            if not text:
                text, conf = _lyric_ocr(
                    status, img, band, page_w, strip_png, lyric_lang, executor
                )
            is_lyr, text, conf = _lyric_verdict(text, conf)
            if (
                is_lyr
                and conf >= 50.0
                and len(text.strip()) >= 4
                and len([c for c in text if c.strip()]) >= 2
            ):
                band_lines[bi] = [_line(text, conf, band)]
            continue

        avg = sum(confs) / len(confs) if confs else 0.0
        # 計算平均信心：包含數字和小節線的信心
        bar_confs = [g.conf for g in glyphs if g.kind == "bar" and g.conf]
        all_confs = confs + bar_confs
        avg = sum(all_confs) / len(all_confs) if all_confs else 0.0
        has_bars = bar_n > 0
        # 噪音帶過濾：無小節線且信度極低才視為雜訊；有小節線的列
        # 結構證據強，不以列高+信度誤殺（原「height>=35 且 avg<30」
        # 條件與數字列高度重疊，已移除）。
        if not has_bars and avg < 20.0:
            continue
        if has_bars:
            # 結構證據（小節線+足量數字字形）強的列，信心下限 35，
            # 避免後段 group_lines 以 <0.20 門檻整列丟棄真音符列。
            if len(digit_glyphs) >= 8:
                avg = max(avg, 35.0)
            band_lines[bi] = [_line(token_text, avg, band, weak_bars)]
            continue
        # 純雜訊：所有數字都識別為 0 且平均信度低 → 幾乎確定是噪點
        nonzero = [g.char for g in digit_glyphs if g.char and g.char != "0"]
        if not nonzero and avg < 50.0:
            continue
        # 若整列數字皆為 0（無 1-7），且無未識別的 ? 字元 → 純噪點列，跳過
        if not nonzero and not any(g.char == "" for g in digit_glyphs):
            continue
        # 真實簡譜列每行至少 3-4 個非零數字；1-2 個非零數字極大機率是噪點
        if len(nonzero) < 3:
            continue
        band_lines[bi] = [_line(token_text, avg, band, weak_bars)]

    results = head_results + [
        line for bi in sorted(band_lines) for line in band_lines[bi]
    ]
    return results


def _crop_band(img: Image.Image, band: Band, page_w: int) -> Image.Image:
    # 用分析視窗（含高低音點/減時線衛星列）裁切：遮罩後的數字核心列
    # 可能只有 16px、切掉數字上下緣，整列 OCR 會整列失敗（conf=0）。
    # 上緣另以核心列頂 -0.15*列高為限：衛星視窗可能含上一列和弦圈
    # 的下緣，整列 OCR 會把圈內數字讀成假音符（《月亮》實測）。
    pad = max(3, int(band.height * 0.25))
    top = max(band.win_top, band.top - int(band.height * 0.15))
    strip = img.crop((0, max(0, top - pad), page_w, min(img.height, band.win_bottom + pad)))
    if strip.height < 48:
        scale = max(1, int(round(48.0 / max(1, strip.height))))
        # 放大倍率要設上限：高解析掃描件上一條很矮的列（例如 5px）會算出 10 倍，
        # 2500px 寬的頁面就變成 25000px 寬，Tesseract 會慢到像卡住。
        #
        # 上限必須看**放大後的寬度**。之前寫成 `4000 // strip.width`，
        # 頁寬只要超過 2000px 就直接算出 1，等於把放大整個關掉 —— 而不放大時
        # 有些歌詞列會整列讀不到。這個錯誤沒被測出來，是因為當時的測試圖只有
        # 1240px 寬剛好不受影響。真實掃描件都在 2400px 以上。
        scale = min(scale, 6)
        while scale > 1 and strip.width * scale > MAX_STRIP_WIDTH:
            scale -= 1
        if scale > 1:
            strip = strip.resize(
                (strip.width * scale, strip.height * scale), Image.LANCZOS
            )
    return strip


def _chord_line_ocr(
    status: EngineStatus,
    img: Image.Image,
    band: Band,
    page_w: int,
    work_dir: Path,
    tag: str,
) -> tuple[str, float]:
    """針對高列（和弦方格帶）上方的和弦名稱文字區域做精準裁切與 OCR。

    吉他彈唱譜中的和弦方格區塊：上方是純文字和弦名（C、G、Am、D/F#），
    下方是指法圖形。裁切上 25% 區域（和弦名稱文字通常在方格正上方），
    用 `eng` 語言模型 OCR 該區域，再用 CHORD_TOKEN 驗證每個 token。
    至少要有 1 個合法和弦 token 才返回，否則返回空字串（該帶不是和弦行）。
    """
    # 只裁切 band 的上 40%（和弦名稱文字在方格上方，不在方格內）
    pad = max(2, int(band.height * 0.08))
    top = max(0, band.top - pad)
    bottom = band.top + int(band.height * 0.40)
    crop = img.crop((0, top, page_w, bottom))
    if crop.height < 24:
        scale = max(1, int(round(24.0 / max(1, crop.height))))
        crop = crop.resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
    png = work_dir / ("chord-%s.png" % tag)
    crop.save(png)
    text, conf = _run_tess(status, crop, png, "eng", 7)
    text = " ".join(text.split())
    # 驗證每個 token 是否為合法和弦名
    valid_chords = [t for t in text.split() if t and CHORD_TOKEN.match(t)]
    if not valid_chords:
        return "", 0.0
    return " ".join(valid_chords), conf


def _line(
    text: str, conf: float, band: Band, weak_bars: list[int] | None = None
) -> OcrLine:
    return OcrLine(
        text=text,
        confidence=round(max(0.0, min(conf, 100.0)) / 100.0, 3),
        top=band.top,
        left=0,
        height=band.height,
        weak_bars=list(weak_bars or []),
    )


def _is_meta(text: str) -> bool:
    """標頭列必須真的像標頭，否則音符列的雜訊會被誤判成拍號。"""
    if not text:
        return False
    compact = re.sub(r"\s+", "", text)
    if len(compact) > 28:
        return False
    hits = sum(
        1
        for pat in (META_KEY, META_TIME, META_TEMPO, META_CAPO)
        if pat.search(text)
    )
    return hits >= 1
