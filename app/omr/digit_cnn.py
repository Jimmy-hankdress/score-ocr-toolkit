# -*- coding: utf-8 -*-
"""CNN 簡譜數字分類器（ONNX Runtime 推論）。

模型：models/jianpu_digit_cnn.onnx（Conv16-Pool-Conv32-Pool-FC96-FC9，
類別 0-7 為數字、8 為 reject 非數字字形）。訓練資料為開源字型合成渲染
＋基準集真實字形，來源與授權見 models/README.md。

輸入正規化與模板分類器一致（28x20、保留目標元件、去橫線），
使 CNN 可直接取代/輔助 recognize_digit 的逐字分類環節。
onnxruntime 或模型缺失時回傳 None，引擎自動退回 Tesseract+模板路徑。

效能：正規化遮罩（glyph_norm）可由呼叫端算好後以 cnn_digit_from_norm
重用，避免 CNN 與模板路徑各算一次連通元件；session 以鎖保護惰性
初始化，供逐字辨識平行化（ThreadPoolExecutor）安全共用。
"""
from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
from PIL import Image

from app.omr.jianpu import Comp, _normalize_glyph_mask, _strip_line_rows, components

_MODEL_PATH = Path(__file__).resolve().parents[2] / "models" / "jianpu_digit_cnn.onnx"
_session = None
_session_failed = False
_session_lock = threading.Lock()


def _get_session():
    global _session, _session_failed
    if _session is not None or _session_failed:
        return _session
    with _session_lock:
        if _session is not None or _session_failed:
            return _session
        try:
            import onnxruntime as ort

            if not _MODEL_PATH.exists():
                _session_failed = True
                return None
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            _session = ort.InferenceSession(
                str(_MODEL_PATH), sess_options=opts, providers=["CPUExecutionProvider"]
            )
        except Exception:
            _session_failed = True
            return None
    return _session


def warmup() -> None:
    """預先建立 session，供平行辨識前在主執行緒完成惰性初始化。"""
    _get_session()


def glyph_norm(ink: np.ndarray, comp: Comp) -> np.ndarray | None:
    """與模板路徑相同的字形正規化，回傳 (28,20) float32 遮罩或 None。"""
    sub = ink[comp.y0 : comp.y1 + 1, comp.x0 : comp.x1 + 1]
    keep = np.zeros(sub.shape, dtype=bool)
    for c in components(sub, ox=comp.x0, oy=comp.y0):
        if c.x0 <= comp.x1 and c.x1 >= comp.x0 and c.y0 <= comp.y1 and c.y1 >= comp.y0:
            keep[c.y0 - comp.y0 : c.y1 - comp.y0 + 1, c.x0 - comp.x0 : c.x1 - comp.x0 + 1] |= sub[
                c.y0 - comp.y0 : c.y1 - comp.y0 + 1, c.x0 - comp.x0 : c.x1 - comp.x0 + 1
            ]
    return _normalize_glyph_mask(_strip_line_rows(keep))


def glyph_tensor(ink: np.ndarray, comp: Comp) -> np.ndarray | None:
    """回傳 (1,1,28,20) float32 張量；字形過小回傳 None。"""
    norm = glyph_norm(ink, comp)
    if norm is None:
        return None
    return norm[None, None].astype(np.float32)


def cnn_digit_from_norm(norm: np.ndarray | None) -> tuple[str, float, float] | None:
    """以已正規化的 (28,20) 遮罩推論，回傳 (最佳數字, 該數字機率, reject 機率)。"""
    if norm is None:
        return None
    sess = _get_session()
    if sess is None:
        return None
    try:
        probs = sess.run(None, {"X": norm[None, None].astype(np.float32)})[0][0]
    except Exception:
        return None
    best = int(np.argmax(probs[:8]))
    return str(best), float(probs[best]), float(probs[8])


def cnn_digit(ink: np.ndarray, comp: Comp) -> tuple[str, float, float] | None:
    """回傳 (最佳數字, 該數字機率, reject 機率)；模型不可用時回傳 None。"""
    return cnn_digit_from_norm(glyph_norm(ink, comp))
