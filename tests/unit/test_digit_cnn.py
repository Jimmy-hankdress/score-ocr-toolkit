# -*- coding: utf-8 -*-
"""CNN 簡譜數字分類器測試：模型載入、合成字形分類、reject 行為。"""
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.omr.digit_cnn import _MODEL_PATH, cnn_digit, glyph_tensor
from app.omr.jianpu import Comp

pytestmark = pytest.mark.skipif(
    not _MODEL_PATH.exists(), reason="CNN 模型檔不存在（models/jianpu_digit_cnn.onnx）"
)

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _ink_for_digit(d: str) -> tuple[np.ndarray, Comp]:
    im = Image.new("L", (60, 80), 0)
    font = ImageFont.truetype(FONT, 48)
    ImageDraw.Draw(im).text((12, 10), d, fill=255, font=font)
    ink = np.asarray(im) > 80
    ys, xs = np.nonzero(ink)
    comp = Comp(int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()), int(ink.sum()))
    return ink, comp


@pytest.mark.parametrize("d", list("01234567"))
def test_cnn_classifies_rendered_digits(d):
    ink, comp = _ink_for_digit(d)
    got = cnn_digit(ink, comp)
    assert got is not None
    digit, prob, reject = got
    assert digit == d
    assert prob > reject


def test_cnn_tensor_shape():
    ink, comp = _ink_for_digit("5")
    x = glyph_tensor(ink, comp)
    assert x is not None
    assert x.shape == (1, 1, 28, 20)


def test_cnn_rejects_staff_lines():
    ink = np.zeros((80, 60), dtype=bool)
    for y in (20, 32, 44, 56):
        ink[y : y + 2, 5:55] = True
    comp = Comp(5, 20, 54, 57, int(ink.sum()))
    got = cnn_digit(ink, comp)
    assert got is not None
    digit, prob, reject = got
    assert reject > prob
