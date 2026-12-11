# -*- coding: utf-8 -*-
"""MusicXML 導入測試（2026-12-10 引擎修復：.musicxml/.mxl 上傳支援）。"""
import io
import zipfile

import pytest

from app.formats.musicxml_import import parse_musicxml_document, pitch_to_jianpu
from app.formats.validation import ValidationError, classify, validate_bytes
from app.omr.layout import extract_metadata
from app.omr.engine import OcrLine

SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <work><work-title>測試曲</work-title></work>
  <part-list><score-part id="P1"><part-name>Melody</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>2</divisions>
        <key><fifths>1</fifths><mode>major</mode></key>
        <time><beats>4</beats><beat-type>4</beat-type></time>
      </attributes>
      <note><pitch><step>G</step><octave>4</octave></pitch><duration>2</duration></note>
      <note><pitch><step>A</step><octave>4</octave></pitch><duration>2</duration></note>
      <note><pitch><step>B</step><octave>4</octave></pitch><duration>2</duration></note>
      <note><pitch><step>D</step><octave>5</octave></pitch><duration>2</duration></note>
    </measure>
    <measure number="2">
      <note><pitch><step>F</step><alter>1</alter><octave>4</octave></pitch><duration>4</duration></note>
      <note><rest/><duration>2</duration></note>
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>2</duration></note>
    </measure>
  </part>
</score-partwise>
"""


def test_pitch_to_jianpu_movable_do():
    # 1=G：G4=1, A4=2, B4=3, D5=5, F#4=7（調號內升，不另標）, E4=6,
    assert pitch_to_jianpu("G", 0, 4, 1) == "1"
    assert pitch_to_jianpu("A", 0, 4, 1) == "2"
    assert pitch_to_jianpu("D", 0, 5, 1) == "5"
    assert pitch_to_jianpu("F", 1, 4, 1) == "7,"  # 主音下方的導音帶低音點
    assert pitch_to_jianpu("E", 0, 4, 1) == "6,"
    assert pitch_to_jianpu("G", 0, 5, 1) == "1'"
    # 1=C：C4=1, F#4=#4
    assert pitch_to_jianpu("C", 0, 4, 0) == "1"
    assert pitch_to_jianpu("F", 1, 4, 0) == "#4"


def test_parse_musicxml_document():
    doc, warnings = parse_musicxml_document(SAMPLE_XML.encode(), "test.musicxml")
    assert doc.key == "G"
    assert doc.engineMode == "musicxml-import"
    assert len(doc.measures) == 2
    assert doc.measures[0].noteText == "1 2 3 5"
    assert doc.measures[1].noteText == "7, - 0 6,"


def test_parse_mxl_container():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container><rootfiles><rootfile full-path="score.musicxml"/></rootfiles></container>')
        zf.writestr("score.musicxml", SAMPLE_XML)
    doc, _ = parse_musicxml_document(buf.getvalue(), "test.mxl")
    assert len(doc.measures) == 2


def test_classify_and_validate_musicxml():
    assert classify("a.musicxml") == ("musicxml", ".musicxml")
    assert classify("a.mxl") == ("musicxml", ".mxl")
    assert validate_bytes("a.musicxml", SAMPLE_XML.encode())["kind"] == "musicxml"
    with pytest.raises(ValidationError):
        validate_bytes("a.musicxml", b"not xml at all")
    with pytest.raises(ValidationError):
        validate_bytes("a.mxl", b"not a zip")


def test_key_priority_playing_key_over_original():
    lines = [
        OcrLine(text="1= G 4/4", confidence=0.9, top=0, left=0, height=20),
        OcrLine(text="原调1=A Capo=2", confidence=0.9, top=30, left=0, height=20),
    ]
    assert extract_metadata(lines)["key"] == "G"
    # 原調標記在前時，演奏調仍優先
    lines.reverse()
    assert extract_metadata(lines)["key"] == "G"


def test_import_reads_key_from_second_attributes():
    """小節含多個 <attributes> 時調號在第二個：須逐一讀取（階段三 tabi 實測）。"""
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes><divisions>4</divisions><staves>2</staves></attributes>
      <attributes><key><fifths>4</fifths></key><time><beats>4</beats><beat-type>4</beat-type></time>
      <clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef></attributes>
      <note><pitch><step>E</step><octave>4</octave></pitch><duration>16</duration><voice>1</voice><type>whole</type><staff>1</staff></note>
    </measure>
  </part>
</score-partwise>"""
    doc, _ = parse_musicxml_document(xml.encode("utf-8"), "t.musicxml")
    assert doc.key == "E"
    assert doc.measures[0].noteText.startswith("1")
