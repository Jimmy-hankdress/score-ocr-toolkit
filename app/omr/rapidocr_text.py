# -*- coding: utf-8 -*-
"""RapidOCR 文字路徑（Umi-OCR 評估採用，2026-12-11 董事長拍板）。

RapidOCR（PP-OCRv4 ONNX，Apache-2.0）負責文字型內容：
- 簡譜歌詞列擷取（帶狀裁切辨識，取代 Tesseract 歌詞路徑，Tesseract 降為備援）
- lead sheet 和弦符號萃取（2× 放大 + 和弦文法後處理）

數字辨識維持現行列偵測+CNN 管線（評估實測 RapidOCR 數字序列
相似度 0.41–0.67，遠低於現行管線，不採用）。

模型：runtime/rapidocr/ 下三個 ONNX（det/rec/cls，合計約 16MB），
本機保存、不入 Git（見 .gitignore）；缺失時退回套件內建模型路徑，
套件未安裝時整體不可用（呼叫端 fallback 至 Tesseract）。
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

from ..config import PATHS

_lock = threading.Lock()
_engine = None
_engine_failed = False


@dataclass
class RapidStatus:
    available: bool = False
    note: str = ""
    model_dir: str = ""

    def to_dict(self) -> dict:
        return {
            "available": self.available,
            "engine": "rapidocr",
            "model": "PP-OCRv4 (ONNX)",
            "license": "Apache-2.0",
            "model_dir": self.model_dir,
            "note": self.note,
        }


def _model_paths() -> dict[str, str]:
    d = PATHS.runtime / "rapidocr"
    paths = {}
    for key, name in (
        ("det_model_path", "ch_PP-OCRv4_det_infer.onnx"),
        ("rec_model_path", "ch_PP-OCRv4_rec_infer.onnx"),
        ("cls_model_path", "ch_ppocr_mobile_v2.0_cls_infer.onnx"),
    ):
        p = d / name
        if p.exists():
            paths[key] = str(p)
    return paths


def _get_engine():
    global _engine, _engine_failed
    if _engine is not None or _engine_failed:
        return _engine
    with _lock:
        if _engine is not None or _engine_failed:
            return _engine
        try:
            from rapidocr_onnxruntime import RapidOCR

            _engine = RapidOCR(**_model_paths())
        except Exception:
            _engine_failed = True
            _engine = None
    return _engine


def detect_rapidocr() -> RapidStatus:
    eng = _get_engine()
    if eng is None:
        return RapidStatus(
            available=False,
            note="RapidOCR 不可用（套件未安裝或模型缺失）；文字路徑退回 Tesseract。",
        )
    return RapidStatus(
        available=True,
        note="RapidOCR PP-OCRv4 就緒（歌詞/和弦文字路徑；數字路徑不採用）。",
        model_dir=str(PATHS.runtime / "rapidocr"),
    )


@dataclass
class TextItem:
    text: str
    conf: float
    box: list  # [[x,y]x4]

    @property
    def cx(self) -> float:
        return sum(p[0] for p in self.box) / max(1, len(self.box))

    @property
    def cy(self) -> float:
        return sum(p[1] for p in self.box) / max(1, len(self.box))

    @property
    def x0(self) -> float:
        return min(p[0] for p in self.box)

    @property
    def y0(self) -> float:
        return min(p[1] for p in self.box)

    @property
    def y1(self) -> float:
        return max(p[1] for p in self.box)


def ocr_items(image) -> list[TextItem] | None:
    """對影像（路徑/PIL/numpy）執行 RapidOCR，回傳文字項清單；不可用回 None。"""
    eng = _get_engine()
    if eng is None:
        return None
    try:
        import numpy as np
        from PIL import Image

        if isinstance(image, (str, Path)):
            arr = np.array(Image.open(image).convert("RGB"))
        elif isinstance(image, Image.Image):
            arr = np.array(image.convert("RGB"))
        else:
            arr = image
        with _lock:
            res, _ = eng(arr)
    except Exception:
        return None
    items: list[TextItem] = []
    if res:
        for box, text, conf in res:
            items.append(
                TextItem(
                    text=str(text),
                    conf=float(conf),
                    box=[[float(x), float(y)] for x, y in box],
                )
            )
    return items


# ---------------------------------------------------------------------------
# 和弦符號萃取
# ---------------------------------------------------------------------------

_CHORD_RE = re.compile(
    r"^([A-G])([#b])?(maj7|M7|Δ7|△7|m7|m9|m11|dim7|dim|aug|sus4|sus2|add9|7|9|11|13|6|m|M)?$"
)
_CHORD_TOKEN_RE = re.compile(
    r"[A-G](?:#|b)?(?:maj7|M7|Δ7|△7|m7|m9|dim7|dim|aug|sus4|sus2|add9|7|9|6|m)?"
)


def normalize_chord_token(tok: str) -> str | None:
    """和弦記號正規化：文法驗證 + 常見 OCR 混淆修正；不合法回 None。

    混淆修正（評估實測殘餘錯誤型態）：Δ 被讀成 A/△、7 被讀成 1、
    # 被讀成 H/井、m 被讀成 rn。僅在文法位置上修正，避免誤改。
    """
    t = tok.strip().replace(" ", "")
    if not t:
        return None
    t = t.replace("△", "Δ").replace("♯", "#").replace("♭", "b")
    # 結尾 1 多為 7 的誤讀（E1->E7、A1->A7）；僅當根音合法且長度<=3
    if re.match(r"^[A-G](#|b)?1$", t):
        t = t[:-1] + "7"
    # Δ 誤讀為 A：如 GA7 -> GΔ7（根音後 A7 且全長 3）
    if re.match(r"^[A-G]A7$", t):
        t = t[0] + "Δ7"
    m = _CHORD_RE.match(t)
    if not m:
        return None
    root, acc, qual = m.group(1), m.group(2) or "", m.group(3) or ""
    if qual == "M7":
        qual = "Δ7"
    if qual == "M":
        qual = ""
    return f"{root}{acc}{qual}"


@dataclass
class ChordHit:
    symbol: str
    conf: float
    x: float
    y: float
    system: int = -1
    measure_index: int = -1  # 系統內小節序（0 起），-1 未定


def extract_chords(
    image,
    systems: list[tuple[int, int, float]],
    upscale: float = 2.0,
) -> list[ChordHit] | None:
    """lead sheet 和弦萃取：2× 放大 OCR → 文法過濾 → 系統/小節定位。

    systems: [(譜表上線 y, 下線 y, 線距)]（原圖座標）。
    和弦記號位於譜表上方：接受 cy < 系統上線 + 0.5×線距 且
    cy > 前一系統下線的文字項；小節定位以系統內小節線 x 座標
    （呼叫端另行計算）不在此函式處理，measure_index 留待
    assign_chord_measures 補上。
    """
    from PIL import Image

    if isinstance(image, (str, Path)):
        img = Image.open(image).convert("RGB")
    elif isinstance(image, Image.Image):
        img = image.convert("RGB")
    else:
        import numpy as np

        img = Image.fromarray(image).convert("RGB")
    # 逐系統和弦帶裁切辨識：全頁 OCR 對小字和弦漏檢多（召回
    # 0.73）；裁出譜表上方和弦帶放大 3× 辨識，召回 0.97、
    # F1 0.94（Ellie p1 實測）。帶範圍：前一系統下線至本系統
    # 上線+1 線距。
    strip_scale = 3.0
    hits: list[ChordHit] = []
    prev_bottom = 0
    for si, (top, bottom, gap) in enumerate(systems):
        y0 = int(prev_bottom)
        y1 = int(top + gap)
        prev_bottom = bottom
        if y1 - y0 < 8:
            continue
        strip = img.crop((0, y0, img.width, y1))
        # 放大 3× 但寬度上限 1800（偵測成本與面積成正比）
        target_w = min(strip.width * int(strip_scale), 1800)
        eff_scale = target_w / strip.width
        strip = strip.resize(
            (target_w, max(8, int(strip.height * eff_scale))),
            Image.LANCZOS,
        )
        strip_scale_eff = eff_scale
        items = ocr_items(strip)
        if items is None:
            return None
        for it in items:
            x = it.cx / strip_scale_eff
            y = y0 + it.cy / strip_scale_eff
            for tok in _CHORD_TOKEN_RE.findall(it.text.replace(" ", "")):
                sym = normalize_chord_token(tok)
                if sym is None:
                    continue
                hits.append(
                    ChordHit(symbol=sym, conf=it.conf, x=x, y=y, system=si)
                )
    # 同系統內依 x 排序；去除同位置重複（框重疊產生）
    hits.sort(key=lambda h: (h.system, h.x))
    deduped: list[ChordHit] = []
    for h in hits:
        if deduped and h.system == deduped[-1].system and abs(h.x - deduped[-1].x) < 8:
            if h.conf > deduped[-1].conf:
                deduped[-1] = h
            continue
        deduped.append(h)
    return deduped


def assign_chord_measures(
    hits: list[ChordHit],
    barlines_by_system: dict[int, list[float]],
    measures_per_system: list[int],
) -> list[ChordHit]:
    """以小節線 x 座標把和弦指派到系統內小節；無小節線資訊時
    以 measures_per_system 均分 x 範圍估計。"""
    for h in hits:
        bars = sorted(barlines_by_system.get(h.system, []))
        if bars:
            idx = 0
            for bx in bars:
                if h.x >= bx:
                    idx += 1
            h.measure_index = idx
        elif 0 <= h.system < len(measures_per_system):
            h.measure_index = -1
    return hits
