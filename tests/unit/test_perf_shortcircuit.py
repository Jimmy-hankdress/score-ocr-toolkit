# -*- coding: utf-8 -*-
"""效能短路與批次辨識測試（階段六前補齊③：TAB 照片效能優化）。

覆蓋：CNN 裁決門檻、psm 8 短路、模板/救援裁決、整列共識短路、
強音符幾何、雙路徑覆蓋短路、多頁 TIFF 批次與逐張呼叫等價性。
"""
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.omr import jianpu
from app.omr.engine import EngineStatus, detect_engine
from app.omr.jianpu import (
    Band,
    Comp,
    Glyph,
    _align_sequences,
    _best_from_tess,
    _cnn_decision,
    _masked_strong_spans,
    _psm8_needed,
    _raw_band_covered,
    _rescue_outcome,
    _run_tess,
    _run_tess_batch,
    _strong_note_geom,
    _template_outcome,
)

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _glyph(kind: str, x: int = 0, bar_like: bool = False) -> Glyph:
    return Glyph(comp=Comp(x, 0, x + 9, 17, 100), kind=kind, bar_like=bar_like)


# ---------- CNN 裁決 ----------


def test_cnn_decision_accept_threshold(monkeypatch):
    monkeypatch.setattr(
        "app.omr.digit_cnn.cnn_digit_from_norm", lambda norm: ("5", 0.52, 0.10)
    )
    action, best, suspect = _cnn_decision(np.zeros((28, 20), dtype=np.float32))
    assert action == "accept" and best == ("5", 0.52) and not suspect


def test_cnn_decision_below_threshold_goes_tess(monkeypatch):
    monkeypatch.setattr(
        "app.omr.digit_cnn.cnn_digit_from_norm", lambda norm: ("5", 0.45, 0.10)
    )
    action, _, _ = _cnn_decision(np.zeros((28, 20), dtype=np.float32))
    assert action == "tess"


def test_cnn_decision_reject_and_suspect(monkeypatch):
    monkeypatch.setattr(
        "app.omr.digit_cnn.cnn_digit_from_norm", lambda norm: ("3", 0.05, 0.95)
    )
    assert _cnn_decision(np.zeros((28, 20), dtype=np.float32))[0] == "reject"
    monkeypatch.setattr(
        "app.omr.digit_cnn.cnn_digit_from_norm", lambda norm: ("3", 0.20, 0.70)
    )
    action, _, suspect = _cnn_decision(np.zeros((28, 20), dtype=np.float32))
    assert action == "tess" and suspect


def test_cnn_decision_no_norm_goes_tess():
    assert _cnn_decision(None)[0] == "tess"


# ---------- psm 8 短路與裁決 ----------


def test_psm8_skipped_when_psm10_high_conf():
    assert not _psm8_needed(("5", 90.0), "", 0.0, None)


def test_psm8_skipped_on_strip_agreement():
    assert not _psm8_needed(("5", 60.0), "5", 0.60, "5")
    assert not _psm8_needed(("5", 60.0), "", 0.30, "5")


def test_psm8_needed_when_template_opposes():
    assert _psm8_needed(("5", 60.0), "3", 0.70, "5")


def test_psm8_needed_when_no_digit_or_disagreement():
    assert _psm8_needed(("", 0.0), "", 0.0, "5")
    assert _psm8_needed(("3", 60.0), "", 0.0, "5")
    assert _psm8_needed(("5", 40.0), "", 0.0, "5")


def test_best_from_tess_picks_higher_conf():
    assert _best_from_tess(("5", 60.0), ("3", 90.0)) == ("3", 90.0)
    assert _best_from_tess(("5", 60.0), None) == ("5", 60.0)
    assert _best_from_tess(("", 0.0), ("7", 30.0)) == ("7", 30.0)


def test_template_outcome_suspect_guard():
    assert _template_outcome(("5", 60.0), "5", 0.60, True) == ("", 0.0)
    assert _template_outcome(("5", 60.0), "5", 0.60, False) == ("5", 60.0)
    assert _template_outcome(("5", 90.0), "3", 0.60, False) is None
    assert _template_outcome(("5", 90.0), "3", 0.85, False) == ("3", 90.0)


def test_rescue_outcome_paths():
    # 可疑字形低信心回空
    assert _rescue_outcome(("5", 60.0), 0.30, True, None, ("5", 0.2)) == ("", 0.0)
    # 放寬救援
    assert _rescue_outcome(("", 0.0), 0.30, False, ("7", 50.0), ("5", 0.2)) == ("7", 40.0)
    # 形近字救援
    assert _rescue_outcome(("", 0.0), 0.30, False, ("S", 50.0), ("5", 0.2)) == ("5", 25.0)
    # CNN 救援
    assert _rescue_outcome(("", 0.0), 0.30, False, ("", 0.0), ("5", 0.45)) == ("5", 45.0)


# ---------- 幾何與雙路徑短路 ----------


def test_strong_note_geom():
    glyphs = [_glyph("bar", 0), _glyph("bar", 20)] + [_glyph("digit", 40 + i * 20) for i in range(4)]
    assert _strong_note_geom(glyphs)
    assert not _strong_note_geom(glyphs[:5])
    assert not _strong_note_geom([_glyph("digit", i * 20) for i in range(8)])


def test_masked_strong_spans():
    from app.omr.engine import OcrLine

    lines = [
        OcrLine(text="1 2 3 | 4 5 6", confidence=0.9, top=100, left=0, height=20),
        OcrLine(text="歌詞一行", confidence=0.9, top=140, left=0, height=20),
        OcrLine(text="1 2 3", confidence=0.9, top=180, left=0, height=20),
    ]
    assert _masked_strong_spans(lines) == [(100, 120, 6)]


def test_raw_band_covered_by_strong_span():
    band = Band(top=105, bottom=125)
    strong = [(100, 120, 20)]
    assert _raw_band_covered(band, 18, strong, strong, set())
    assert not _raw_band_covered(band, 30, strong, strong, set())


def test_raw_band_covered_by_tab_region():
    band = Band(top=200, bottom=220)
    masked_rows = set(range(200, 215))
    assert _raw_band_covered(band, 5, [], [], masked_rows)
    # 附近有遮罩列時不跳過（合併時原始列可能競爭）
    assert not _raw_band_covered(band, 5, [], [(190, 210, 10)], masked_rows)


def test_align_sequences_mapping_and_insertions():
    mapping, insertions = _align_sequences(["1", "", "3"], ["1", "2", "3", "5"])
    assert mapping[0] == "1" and mapping[1] == "2" and mapping[2] == "3"
    assert insertions == {3: ["5"]}


# ---------- 整列共識短路（_prepare_glyphs） ----------


def _ink_digit(d: str) -> tuple[np.ndarray, Image.Image, Comp]:
    im = Image.new("L", (60, 80), 255)
    font = ImageFont.truetype(FONT, 48)
    ImageDraw.Draw(im).text((12, 10), d, fill=0, font=font)
    ink = np.asarray(im) < 128
    ys, xs = np.nonzero(ink)
    comp = Comp(int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()), int(ink.sum()))
    return ink, im, comp


def test_prepare_glyphs_strip_consensus(monkeypatch):
    ink, img, comp = _ink_digit("5")
    glyphs = [Glyph(comp=comp, kind="digit")]
    monkeypatch.setattr(
        jianpu, "_cnn_decision", lambda norm: ("tess", ("5", 0.42), False)
    )
    pending = jianpu._prepare_glyphs(img, glyphs, ink, ["5", "1", "2", "3"])
    assert pending[0].result == ("5", 42.0)


def test_prepare_glyphs_no_consensus_when_strip_disagrees(monkeypatch):
    ink, img, comp = _ink_digit("5")
    glyphs = [Glyph(comp=comp, kind="digit")]
    monkeypatch.setattr(
        jianpu, "_cnn_decision", lambda norm: ("tess", ("5", 0.42), False)
    )
    pending = jianpu._prepare_glyphs(img, glyphs, ink, ["3", "1", "2", "3"])
    assert pending[0].result is None


def test_prepare_glyphs_no_consensus_for_bar_like(monkeypatch):
    ink, img, comp = _ink_digit("1")
    glyphs = [Glyph(comp=comp, kind="digit", bar_like=True)]
    monkeypatch.setattr(
        jianpu, "_cnn_decision", lambda norm: ("tess", ("1", 0.42), False)
    )
    pending = jianpu._prepare_glyphs(img, glyphs, ink, ["1", "1", "2", "3"])
    assert pending[0].result is None


# ---------- 批次辨識等價性（需 Tesseract） ----------

_STATUS = detect_engine()
needs_tess = pytest.mark.skipif(
    not _STATUS.available, reason="Tesseract 不可用"
)


@needs_tess
def test_run_tess_batch_matches_single(tmp_path):
    images = []
    for d in "01234567":
        _, im, _ = _ink_digit(d)
        images.append(im)
    batch = _run_tess_batch(
        _STATUS, images, tmp_path / "batch.tiff", "eng", 10, jianpu.DIGITS
    )
    singles = [
        _run_tess(_STATUS, im, tmp_path / ("g%d.png" % i), "eng", 10, jianpu.DIGITS)
        for i, im in enumerate(images)
    ]
    assert batch == singles
    assert [b[0] for b in batch] == list("01234567")


@needs_tess
def test_batch_finalize_matches_finalize_digit(tmp_path):
    ink, img, comp = _ink_digit("7")
    glyph = Glyph(comp=comp, kind="digit")
    pending = jianpu._prepare_glyphs(img, [glyph], ink, ["7", "1", "2", "3"])
    jianpu._batch_finalize_glyphs(_STATUS, pending, tmp_path, "eng", None)
    single = jianpu.recognize_digit(_STATUS, img, comp, tmp_path, "single", "eng", ink=ink)
    assert pending[0].result == single == ("7", pending[0].result[1])


def test_ocr_workers_env(monkeypatch):
    monkeypatch.setenv("SCORE_OCR_WORKERS", "1")
    assert jianpu._ocr_workers() == 1
    monkeypatch.setenv("SCORE_OCR_WORKERS", "99")
    assert jianpu._ocr_workers() == 8
    monkeypatch.delenv("SCORE_OCR_WORKERS")
    assert 1 <= jianpu._ocr_workers() <= 8
