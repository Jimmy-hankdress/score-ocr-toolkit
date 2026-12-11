# -*- coding: utf-8 -*-
"""小節線偵測、黏連字形拆分與 DP 聯合切分測試（P003 階段二續）。

合成影像模擬簡譜列：數字區 y=40..57（dh=18、base=57），
小節線向上延伸至 y=30；數字「1」只佔數字區。
"""
import numpy as np

from app.omr.jianpu import Band, Comp, Metrics, _barline_candidates, _split_wide_comp
from app.omr.layout import _segment_measures_dp, _split_cells

DH = 18.0
BASE = 57.0
TOP = int(BASE - DH)  # 39


def _ink_with_bars_and_ones() -> tuple[np.ndarray, Band, Metrics]:
    ink = np.zeros((90, 400), dtype=bool)
    # 數字「5」塊（寬 10）
    for x0 in (20, 60, 140, 180, 260, 300):
        ink[TOP + 1 : TOP + 18, x0 : x0 + 10] = True
    # 數字「1」（寬 4，只佔數字區）
    ink[TOP + 1 : TOP + 18, 100:104] = True
    ink[TOP + 1 : TOP + 18, 220:224] = True
    # 小節線（寬 2，向上延伸至 TOP-9）
    for bx in (130, 250):
        ink[TOP - 9 : TOP + 18, bx : bx + 2] = True
    band = Band(top=TOP, bottom=int(BASE), win_top=TOP - 12, win_bottom=int(BASE) + 6)
    return ink, band, Metrics(base=BASE, dh=DH)


def test_barline_candidates_find_bars_not_ones():
    ink, band, met = _barline_candidates_setup()
    cands = _barline_candidates(ink, band, met)
    xs = [c[0] for c in cands]
    assert 130 in xs and 250 in xs
    assert 100 not in xs and 220 not in xs


def _barline_candidates_setup():
    return _ink_with_bars_and_ones()


def test_barline_candidates_reject_dense_stems():
    ink = np.zeros((90, 400), dtype=bool)
    # TAB 莖：密集垂直線（間距 12 < 2.2*dh）
    for bx in range(20, 380, 12):
        ink[TOP - 9 : TOP + 18, bx : bx + 2] = True
    band = Band(top=TOP, bottom=int(BASE), win_top=TOP - 12, win_bottom=int(BASE) + 6)
    assert _barline_candidates(ink, band, Metrics(base=BASE, dh=DH)) == []


def test_split_wide_comp_splits_underline_joined_pair():
    ink = np.zeros((90, 120), dtype=bool)
    # 兩數字（寬 10）以底部減時線相連 → 單一寬元件
    ink[40:58, 10:20] = True
    ink[40:58, 26:36] = True
    ink[57:59, 10:36] = True  # 減時線
    comp = Comp(10, 40, 35, 58, int(ink.sum()))
    parts = _split_wide_comp(ink, comp, Metrics(base=58.0, dh=19.0))
    assert parts is not None
    mains = [p for p in parts if p.h >= 10]
    assert len(mains) == 2


def test_split_wide_comp_keeps_single_wide_digit():
    ink = np.zeros((90, 120), dtype=bool)
    ink[40:58, 10:26] = True  # 單一寬數字塊，無谷底
    comp = Comp(10, 40, 25, 58, int(ink.sum()))
    assert _split_wide_comp(ink, comp, Metrics(base=58.0, dh=19.0)) is None


def test_dp_keeps_bar_segmentation_when_underlines_missing():
    cells = _split_cells("3 2 3 2 2 1 1 6 | 1 2 2 6 6 1 1 | 4 3 4 3 3 2 2 1 | 2 3 3 0")
    assert cells == ["3 2 3 2 2 1 1 6", "1 2 2 6 6 1 1", "4 3 4 3 3 2 2 1", "2 3 3 0"]


def test_dp_splits_merged_measure():
    cells = _split_cells(
        "2_ 3_ 2_ 2_ 0 6_ 6_ 1 2_ 3_ 2_ 2_ 2 0 | 5_ 5_ 5_ 3_ 5_ 5_ 5_ 3 | 6_ 7_ 6_ 5_ 0 3_ 3_ 5"
    )
    assert len(cells) == 4
    assert cells[2] == "5_ 5_ 5_ 3_ 5_ 5_ 5_ 3"


def test_dp_ignores_spurious_bar_inside_full_measure():
    # 誤檢小節線（TAB 符桿）把滿小節切成 2+2 拍：拍數證據應勝過
    # 小節線獎勵，合併回完整小節（IMG_5699 第 2 譜行實例）。
    cells = _split_cells(
        "3_ 5_ 5_ 3_ | 5_ 5_ 5_ 2_ 6_ | 6_ 3_ 3_ 2_ 2_ 1_ 1_ | 2_ 3_ 2_ 3_ 3_ 5_"
    )
    assert cells[0] == "3_ 5_ 5_ 3_ 5_ 5_ 5_ 2_ 6_"
    assert cells[1] == "6_ 3_ 3_ 2_ 2_ 1_ 1_"


def test_dp_merges_fragment_measure():
    cells = _split_cells(
        "3_ 2_ 3_ 2_ | 2_ 1_ 1_ 6_ | 1 | 2_ 2_ 6_ 6_ 1_ 1 | 4_ 3_ 4_ 3_ 3_ 2_ 2_ 1"
    )
    assert all(len(c.split()) >= 3 for c in cells)


def test_dp_clean_example_unchanged():
    cells = _split_cells("1 2 3 5 | 5 6 5 3 | 6 5 3 2 | 1 - - -")
    assert cells == ["1 2 3 5", "5 6 5 3", "6 5 3 2", "1 - - -"]


def test_dp_rest_measures_kept():
    cells = _split_cells("0 0 0 0 | 0 0 0 0 | 0 0 0 0 | 0 0 0 0 | 0 0 0 0")
    assert cells == ["0 0 0 0"] * 5


def test_segment_dp_direct():
    tokens = ["1", "2", "3", "5", "5", "6", "5", "3"]
    bar_before = [False, False, False, False, True, False, False, False]
    assert _segment_measures_dp(tokens, bar_before, 4) == ["1 2 3 5", "5 6 5 3"]


# ---------- 階段三：拍號驅動切分與 deskew 方向 ----------

def test_beats_target_from_time_signature():
    from app.omr.engine import OcrLine
    from app.omr.layout import beats_target_from_lines

    def line(text):
        return OcrLine(text=text, confidence=0.9, top=0, left=0, height=20)

    assert beats_target_from_lines([line("1=F 2/4")]) == 2.0
    assert beats_target_from_lines([line("1=G 3/4")]) == 3.0
    assert beats_target_from_lines([line("1=D 6/8")]) == 3.0
    assert beats_target_from_lines([line("1=C 4/4")]) == 4.0
    assert beats_target_from_lines([line("1 2 3 5")]) == 4.0  # 無拍號預設


def test_split_cells_respects_two_four():
    cells = _split_cells("5, 6, | 1 2 | 3 2 | 1 -", beats_per_measure=2.0)
    assert len(cells) == 4


def test_deskew_counter_rotates():
    """deskew 須反向旋轉：同向旋轉會把傾斜加倍（階段三實測）。"""
    from PIL import Image, ImageDraw

    from app.omr.jianpu import deskew_image, find_bands, load_ink

    img = Image.new("L", (1200, 700), 255)
    d = ImageDraw.Draw(img)
    for y in (150, 350, 550):
        for x in range(100, 1100, 60):
            d.rectangle([x, y, x + 24, y + 34], fill=0)
    rotated = img.rotate(2.5, resample=Image.BICUBIC, fillcolor=255)
    p = "/tmp/deskew_test.png"
    rotated.save(p)
    ink, im = load_ink(__import__("pathlib").Path(p))
    _, ink2 = deskew_image(im, ink)
    assert len(find_bands(ink2)) == 3
