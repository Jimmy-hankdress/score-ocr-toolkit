# -*- coding: utf-8 -*-
"""HOMR 整合單元測試（T024）：MusicXML 正規化與優雅降級。

正規化三項（基準發現的缺陷補救）：
1. 空小節移除（tabi 首小節全空造成編號偏移）＋ attributes 移植。
2. 和弦音排序高→低改為低→高；簡譜旋律取組內最高音。
3. 小節內升降記號延續（同音高後續音符補 alter）。
降級：HOMR 缺失時 detect 回報不可用、辨識拋 HomrUnavailable（不假裝成功）。
"""
import xml.etree.ElementTree as ET

import pytest

from app.formats.musicxml_import import parse_musicxml_document
from app.omr import homr_engine
from app.omr.homr_engine import HomrUnavailable, normalize_musicxml

HOMR_LIKE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <key><fifths>1</fifths></key>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
    </measure>
    <measure number="2">
      <note><pitch><step>D</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice></note>
      <note><chord/><pitch><step>B</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice></note>
      <note><chord/><pitch><step>G</step><octave>4</octave></pitch><duration>4</duration><voice>1</voice></note>
      <note><pitch><step>C</step><alter>1</alter><octave>5</octave></pitch><duration>4</duration><voice>1</voice></note>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice></note>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice></note>
    </measure>
    <measure number="3">
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>1</voice></note>
    </measure>
  </part>
</score-partwise>
"""


def _measures(xml_text: str):
    root = ET.fromstring(xml_text)
    return root.find("part").findall("measure")


def test_normalize_removes_empty_measure_and_transplants_attributes():
    out, stats = normalize_musicxml(HOMR_LIKE_XML)
    measures = _measures(out)
    assert stats.empty_measures_removed == 1
    assert len(measures) == 2
    assert [m.get("number") for m in measures] == ["1", "2"]
    attrs = measures[0].find("attributes")
    assert attrs is not None
    assert attrs.findtext("divisions") == "4"
    assert attrs.find("key/fifths").text == "1"


def test_normalize_sorts_chord_low_to_high():
    out, stats = normalize_musicxml(HOMR_LIKE_XML)
    assert stats.chord_groups_sorted == 1
    notes = _measures(out)[0].findall("note")[:3]
    steps = [(n.findtext("pitch/step"), n.findtext("pitch/octave")) for n in notes]
    assert steps == [("G", "4"), ("B", "4"), ("D", "5")]
    assert notes[0].find("chord") is None
    assert notes[1].find("chord") is not None
    assert notes[2].find("chord") is not None


def test_normalize_carries_accidental_within_measure_only():
    out, stats = normalize_musicxml(HOMR_LIKE_XML)
    assert stats.accidentals_carried == 2
    m1 = _measures(out)[0].findall("note")
    # C#5 之後同小節兩個 C5 補上 alter=1
    assert m1[4].findtext("pitch/alter") == "1"
    assert m1[5].findtext("pitch/alter") == "1"
    # 下一小節不延續
    m2 = _measures(out)[1].findall("note")
    assert m2[0].find("pitch/alter") is None


def test_normalized_doc_melody_is_chord_top_and_sharp_carried():
    out, _ = normalize_musicxml(HOMR_LIKE_XML)
    doc, _ = parse_musicxml_document(out.encode("utf-8"), "homr-test.musicxml")
    assert len(doc.measures) == 2
    tokens = doc.measures[0].noteText.split()
    # 1=G：和弦組最高音 D5=5；C#5 = #4（延續後三個皆 #4）
    assert tokens[0] == "5"
    assert tokens[1:] == ["#4", "#4", "#4"]


NO_KEY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Melody</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes><divisions>2</divisions></attributes>
      <note><pitch><step>D</step><octave>5</octave></pitch><duration>2</duration></note>
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>2</duration></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>2</duration></note>
    </measure>
    <measure number="2">
      <note><pitch><step>F</step><alter>1</alter><octave>4</octave></pitch><duration>2</duration></note>
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>2</duration></note>
      <note><pitch><step>D</step><octave>4</octave></pitch><duration>2</duration></note>
    </measure>
  </part>
</score-partwise>
"""


def test_normalize_infers_key_and_time_when_missing():
    # HOMR 不輸出 <key>/<time>：F# 以 alter 表示 → 應推斷 1=G（fifths=1）、3/4
    out, stats = normalize_musicxml(NO_KEY_XML)
    assert stats.inferred_fifths == 1
    assert stats.inferred_time == "3/4"
    doc, _ = parse_musicxml_document(out.encode("utf-8"), "nokey.musicxml")
    assert doc.key == "G"
    assert doc.timeSignature == "3/4"
    # F#4 在 G 調為低音 7（調號內升音不另標 #；F4 低於主音 G4 故帶低音點）
    assert doc.measures[1].noteText.split()[0] == "7,"


def test_homr_missing_is_graceful(monkeypatch):
    monkeypatch.setenv("HOMR_CMD", "/nonexistent/homr")
    monkeypatch.setattr(homr_engine.shutil, "which", lambda _: None)
    monkeypatch.setattr(homr_engine, "_status_cache", None)
    status = homr_engine.detect_homr(refresh=True)
    assert status.available is False
    assert "降級" in status.note
    with pytest.raises(HomrUnavailable):
        homr_engine.run_homr_on_image(
            homr_engine.Path("whatever.png"), homr_engine.Path("/tmp/homr-test")
        )
    monkeypatch.setattr(homr_engine, "_status_cache", None)


def test_sparse_wrapper_requires_models(tmp_path, monkeypatch):
    """D012：稀疏包裝器僅在 ONNX 模型齊備時啟用，缺檔不假裝可用。"""
    sparse_dir = tmp_path / "runtime" / "homr-sparse"
    sparse_dir.mkdir(parents=True)
    (sparse_dir / "homr_sparse_wrapper.py").write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(homr_engine.PATHS, "install", tmp_path)
    assert homr_engine.find_sparse_wrapper() is None
    (sparse_dir / "head_memkv.onnx").write_bytes(b"x")
    assert homr_engine.find_sparse_wrapper() is None
    (sparse_dir / "head_step.onnx").write_bytes(b"x")
    found = homr_engine.find_sparse_wrapper()
    assert found is not None and found.name == "homr_sparse_wrapper.py"


def test_detect_falls_back_when_sparse_help_fails(tmp_path, monkeypatch):
    """D012：稀疏包裝器 --help 失敗時回退一般 HOMR，不宣告整體不可用。"""
    sparse = tmp_path / "homr_sparse_wrapper.py"
    sparse.write_text("# stub\n", encoding="utf-8")
    plain = tmp_path / "homr"
    plain.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(homr_engine, "_homr_candidates", lambda: [sparse, plain])
    monkeypatch.setattr(homr_engine, "_status_cache", None)

    class _Proc:
        def __init__(self, rc, out):
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    def fake_run(argv, **_kw):
        if any("homr_sparse_wrapper.py" in a for a in argv):
            return _Proc(1, "")
        return _Proc(0, "usage: homr [--no-title] image")

    monkeypatch.setattr(homr_engine.subprocess, "run", fake_run)
    status = homr_engine.detect_homr(refresh=True)
    assert status.available is True
    assert status.path == str(plain)
    assert status.sparse_head is False
    monkeypatch.setattr(homr_engine, "_status_cache", None)


def _note(step, octave, dur=4):
    return (f"<note><pitch><step>{step}</step><octave>{octave}</octave></pitch>"
            f"<duration>{dur}</duration><voice>1</voice><type>quarter</type></note>")


def test_normalize_splits_merged_measure():
    """HOMR 漏檢小節線把兩小節併成一小節時，正規化以眾數拍數切分（階段三）。"""
    m_full = "".join(_note(s, 4) for s in "CDEF")
    m_merged = "".join(_note(s, 4) for s in "GABC") + "".join(_note(s, 4) for s in "DEFG")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>M</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1"><attributes><divisions>4</divisions><clef><sign>G</sign><line>2</line></clef></attributes>{m_full}</measure>
    <measure number="2">{m_merged}</measure>
    <measure number="3">{m_full}</measure>
    <measure number="4">{m_full}</measure>
  </part>
</score-partwise>"""
    out, stats = normalize_musicxml(xml)
    root = ET.fromstring(out)
    measures = root.find("part").findall("measure")
    assert len(measures) == 5
    assert stats.measures_split == 1
    # 切分後第 2、3 小節各 4 音
    assert len(measures[1].findall("note")) == 4
    assert len(measures[2].findall("note")) == 4
