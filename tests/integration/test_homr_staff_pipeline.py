# -*- coding: utf-8 -*-
"""HOMR 五線譜管線整合測試（T024）。

需 HOMR 就緒（HOMR_CMD 或 PATH 有 homr）才執行；未安裝時 skip（優雅降級
由 unit 測試覆蓋）。以基準案例 melody_key（G 大調 8 小節）驗證
五線譜圖片 → HOMR → MusicXML → 簡譜 端到端。
"""
import os
from pathlib import Path

import pytest

from app.omr import homr_engine

BENCH_INPUT = (
    Path(__file__).resolve().parents[3]
    / "score-ocr-toolkit-test-env" / "homr-benchmark" / "inputs" / "melody_key.png"
)


@pytest.mark.skipif(
    not homr_engine.detect_homr().available,
    reason="HOMR 未安裝（設定 HOMR_CMD 後執行）",
)
@pytest.mark.skipif(not BENCH_INPUT.exists(), reason="基準輸入不存在")
def test_homr_staff_image_to_jianpu_end_to_end(tmp_path):
    doc, warnings = homr_engine.recognize_staff_document_homr(
        BENCH_INPUT, "melody_key.png", kind="image", work_dir=tmp_path / "homr"
    )
    assert doc.engineMode == "homr"
    assert "AGPL-3.0" in doc.engineNote
    assert len(doc.measures) == 8
    assert doc.key == "G"
    tokens = " ".join(m.noteText for m in doc.measures).split()
    assert len(tokens) >= 18  # GT 20 音，容許少量漏讀
    assert any("HOMR" in w for w in warnings)
