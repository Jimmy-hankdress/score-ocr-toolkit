# -*- coding: utf-8 -*-
"""MusicXML 導入：.musicxml / .mxl → ScoreDocument（簡譜，首調 movable-do）。

2026-12-10 引擎修復新增：就緒實測發現 .musicxml 上傳被拒，阻斷
「五線譜檔案 → 簡譜」端到端路徑。本模組以標準庫 XML 解析
score-partwise，取第一聲部旋律，依調號（fifths+mode）把音高轉成
首調簡譜數字（含相對調號的升降記號與高低音點），保留小節結構、
和弦（harmony）與歌詞（lyric）。
"""
from __future__ import annotations

import io
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from ..models import ScoreDocument, ScoreMeasure, new_id

STEP_TO_SEMITONE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
STEP_ORDER = ["C", "D", "E", "F", "G", "A", "B"]
# fifths → 大調主音（首調 1 的音名與半音）
FIFTHS_TO_TONIC = {
    -7: ("C", -1), -6: ("G", -1), -5: ("D", -1), -4: ("A", -1),
    -3: ("E", -1), -2: ("B", -1), -1: ("F", 0), 0: ("C", 0),
    1: ("G", 0), 2: ("D", 0), 3: ("A", 0), 4: ("E", 0),
    5: ("B", 0), 6: ("F", 1), 7: ("C", 1),
}
KEY_NAME = {
    -7: "Cb", -6: "Gb", -5: "Db", -4: "Ab", -3: "Eb", -2: "Bb", -1: "F",
    0: "C", 1: "G", 2: "D", 3: "A", 4: "E", 5: "B", 6: "F#", 7: "C#",
}
# 各調號中被升/降的音級（用於判斷相對升降記號）
SHARP_ORDER = ["F", "C", "G", "D", "A", "E", "B"]
FLAT_ORDER = ["B", "E", "A", "D", "G", "C", "F"]


def _key_alter_map(fifths: int) -> dict[str, int]:
    m: dict[str, int] = {}
    if fifths > 0:
        for s in SHARP_ORDER[:fifths]:
            m[s] = 1
    elif fifths < 0:
        for s in FLAT_ORDER[:-fifths]:
            m[s] = -1
    return m


def pitch_to_jianpu(step: str, alter: int, octave: int, fifths: int) -> str:
    """音高 → 首調簡譜 token（含 #/b 與高低音點）。

    數字由音級相對主音音級決定；升降記號為「與調號預設之差」；
    八度以主音所在八度（主音音級在第 4 八度為基準音區）計算：
    音高半音總值相對主音基準（主音在 octave 4 的半音值）每高 12 半音
    加一個高音點，低於基準音區（主音以下至下一個主音）加低音點。
    """
    tonic_step, tonic_alter = FIFTHS_TO_TONIC.get(fifths, ("C", 0))
    digit = (STEP_ORDER.index(step) - STEP_ORDER.index(tonic_step)) % 7 + 1
    key_alter = _key_alter_map(fifths).get(step, 0)
    diff = alter - key_alter
    acc = "#" * diff if diff > 0 else "b" * (-diff)
    midi = (octave + 1) * 12 + STEP_TO_SEMITONE[step] + alter
    tonic_midi = 5 * 12 + STEP_TO_SEMITONE[tonic_step] + tonic_alter  # octave 4
    rel = midi - tonic_midi
    if rel >= 12:
        dots = "'" * (rel // 12)
    elif rel < 0:
        dots = "," * ((-rel - 1) // 12 + 1)
    else:
        dots = ""
    return f"{acc}{digit}{dots}"


def _duration_suffix(duration: int, divisions: int, beat_type: int) -> tuple[str, int]:
    """回傳 (時值後綴, 佔拍數)：以一拍為單位換算減時線/延音線。"""
    if divisions <= 0:
        divisions = 1
    quarters = duration / divisions  # 四分音符數
    beats = quarters * (beat_type / 4.0)
    if beats >= 1.99:
        whole = int(round(beats))
        return " -" * (whole - 1), whole
    if beats >= 0.99:
        return "", 1
    if beats >= 0.49:
        return "_", 1
    if beats >= 0.24:
        return "__", 1
    return "__", 1


def extract_musicxml_text(payload: bytes, filename: str) -> str:
    """取出 MusicXML 文字：.mxl 為 zip 容器，依 container.xml 或副檔名找主檔。"""
    if filename.lower().endswith(".mxl"):
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            names = zf.namelist()
            target = None
            if "META-INF/container.xml" in names:
                try:
                    root = ET.fromstring(zf.read("META-INF/container.xml"))
                    for el in root.iter():
                        if el.tag.endswith("rootfile"):
                            target = el.get("full-path")
                            break
                except ET.ParseError:
                    target = None
            if not target:
                cands = [n for n in names if n.lower().endswith((".musicxml", ".xml")) and "container" not in n.lower()]
                target = cands[0] if cands else None
            if not target:
                raise ValueError(".mxl 容器內找不到 MusicXML 主檔。")
            return zf.read(target).decode("utf-8-sig", errors="replace")
    return payload.decode("utf-8-sig", errors="replace")


def parse_musicxml_document(payload: bytes, filename: str) -> tuple[ScoreDocument, list[str]]:
    warnings: list[str] = []
    xml_text = extract_musicxml_text(payload, filename)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"MusicXML 解析失敗：{exc}") from exc
    if root.tag.endswith("score-timewise"):
        raise ValueError("目前不支援 score-timewise 格式，請改用 score-partwise 匯出。")

    def find_text(path: str) -> str:
        el = root.find(path)
        return el.text.strip() if el is not None and el.text else ""

    title = find_text("work/work-title") or find_text("movement-title") or Path(filename).stem
    composer = ""
    lyricist = ""
    for creator in root.iter("creator"):
        ctype = (creator.get("type") or "").lower()
        if ctype == "composer":
            composer = (creator.text or "").strip()
        elif ctype == "lyricist":
            lyricist = (creator.text or "").strip()

    parts = root.findall("part")
    if not parts:
        raise ValueError("MusicXML 內找不到 <part> 聲部。")
    if len(parts) > 1:
        warnings.append(f"MusicXML 含 {len(parts)} 個聲部，本版取第一聲部旋律轉簡譜。")
    part = parts[0]

    fifths = 0
    mode = "major"
    beats_per = 4
    beat_type = 4
    divisions = 1
    measures: list[ScoreMeasure] = []
    line_idx = 0

    # 多譜表（鋼琴大譜表等）：簡譜旋律取第一譜表（高音譜表）；
    # HOMR 以 voice 區分譜表、部分檔案以 staff 區分，兩者皆需處理。
    _staffs = {
        (n.findtext("staff") or "1").strip()
        for n in part.findall(".//note")
        if n.find("pitch") is not None
    }
    target_staff = min(_staffs) if len(_staffs) > 1 else None
    if target_staff is not None:
        warnings.append("樂譜含多個譜表，簡譜取第一譜表旋律。")

    for m_idx, measure_el in enumerate(part.findall("measure")):
        # 一個小節可有多個 <attributes>（MuseScore/HOMR 常把 divisions/
        # staves 與 key/time/clef 分開輸出）；須逐一讀取，否則調號遺失
        # 造成首調換算錯誤（階段三 tabi 實測 fifths=4 被讀成 C 大調）。
        for attrs in measure_el.findall("attributes"):
            div_el = attrs.find("divisions")
            if div_el is not None and div_el.text:
                divisions = int(div_el.text)
            key_el = attrs.find("key")
            if key_el is not None:
                f_el = key_el.find("fifths")
                if f_el is not None and f_el.text:
                    fifths = int(f_el.text)
                mode_el = key_el.find("mode")
                if mode_el is not None and mode_el.text:
                    mode = mode_el.text.strip().lower()
            time_el = attrs.find("time")
            if time_el is not None:
                b_el = time_el.find("beats")
                bt_el = time_el.find("beat-type")
                if b_el is not None and b_el.text:
                    beats_per = int(b_el.text)
                if bt_el is not None and bt_el.text:
                    beat_type = int(bt_el.text)

        tokens: list[str] = []
        lyrics: list[str] = []
        chords: list[str] = []
        first_voice: str | None = None
        pending_chord = ""
        # 和弦組旋律萃取：組內取最高音為旋律（HOMR 正規化後為低→高排序，
        # 第一音為最低音；鋼琴右手旋律通常在最高音）。先掃描建立
        # 「組首元素 → 組內最高音高」對照。
        chord_top: dict[int, tuple[str, int, int]] = {}
        _group_first: ET.Element | None = None
        _group_notes: list[ET.Element] = []

        def _flush_group() -> None:
            if _group_first is None or len(_group_notes) <= 1:
                return
            best: tuple[str, int, int] | None = None
            best_midi = -1
            for n in _group_notes:
                p = n.find("pitch")
                if p is None:
                    continue
                st = (p.findtext("step") or "C").strip().upper()
                al_txt = p.findtext("alter")
                al = int(float(al_txt)) if al_txt else 0
                oc = int(p.findtext("octave") or "4")
                midi = (oc + 1) * 12 + STEP_TO_SEMITONE.get(st, 0) + al
                if midi > best_midi:
                    best_midi = midi
                    best = (st, al, oc)
            if best is not None:
                chord_top[id(_group_first)] = best

        for _el in measure_el:
            if _el.tag != "note":
                continue
            if _el.find("chord") is not None:
                _group_notes.append(_el)
            else:
                _flush_group()
                _group_first = _el
                _group_notes = [_el]
        _flush_group()

        for el in measure_el:
            if el.tag == "harmony":
                rs = el.find("root/root-step")
                if rs is not None and rs.text:
                    chord = rs.text.strip()
                    ra = el.find("root/root-alter")
                    if ra is not None and ra.text:
                        chord += "#" if ra.text.strip() == "1" else ("b" if ra.text.strip() == "-1" else "")
                    kind_el = el.find("kind")
                    if kind_el is not None:
                        kind_text = (kind_el.get("text") or kind_el.text or "").strip()
                        if kind_text and kind_text not in ("major",):
                            chord += {"minor": "m", "dominant": "7", "diminished": "dim",
                                      "augmented": "aug", "minor-seventh": "m7",
                                      "major-seventh": "maj7"}.get(kind_text, kind_text)
                    pending_chord = chord
                continue
            if el.tag != "note":
                continue
            if target_staff is not None and (el.findtext("staff") or "1").strip() != target_staff:
                continue  # 多譜表：只取第一譜表旋律
            if el.find("chord") is not None:
                continue  # 和弦音：旋律取組內最高音（見 chord_top）
            if el.find("grace") is not None:
                continue
            voice_el = el.find("voice")
            voice = voice_el.text.strip() if voice_el is not None and voice_el.text else "1"
            if first_voice is None:
                first_voice = voice
            if voice != first_voice:
                continue
            dur_el = el.find("duration")
            duration = int(dur_el.text) if dur_el is not None and dur_el.text else divisions
            suffix, _ = _duration_suffix(duration, divisions, beat_type)
            if el.find("rest") is not None:
                tokens.append("0" + suffix)
            else:
                pitch = el.find("pitch")
                if pitch is None:
                    continue
                if id(el) in chord_top:
                    step, alter, octave = chord_top[id(el)]
                else:
                    step = (pitch.findtext("step") or "C").strip().upper()
                    alter_txt = pitch.findtext("alter")
                    alter = int(float(alter_txt)) if alter_txt else 0
                    octave = int(pitch.findtext("octave") or "4")
                tokens.append(pitch_to_jianpu(step, alter, octave, fifths) + suffix)
            lyric_el = el.find("lyric/text")
            lyrics.append(lyric_el.text.strip() if lyric_el is not None and lyric_el.text else "")
            chords.append(pending_chord)
            pending_chord = ""

        if not tokens:
            continue
        measure = ScoreMeasure(
            number=len(measures) + 1,
            lineIndex=line_idx,
            linePosition=(len(measures) % 4) + 1,
            noteText=" ".join(tokens),
            lyricText=" ".join(t for t in lyrics if t),
            chordText=" ".join(c for c in chords if c),
            sourcePage=1,
        )
        measure.expand_beats()
        measures.append(measure)
        if len(measures) % 4 == 0:
            line_idx += 1

    if not measures:
        raise ValueError("MusicXML 解析成功但沒有可轉換的音符小節。")

    doc = ScoreDocument(
        id=new_id("doc"),
        title=title,
        composer=composer,
        lyricist=lyricist,
        key=KEY_NAME.get(fifths, "C"),
        timeSignature=f"{beats_per}/{beat_type}",
        tempo=90,
        measures=measures,
        engineMode="musicxml-import",
        engineNote=f"MusicXML 導入（首調簡譜，1={KEY_NAME.get(fifths, 'C')}）",
        sourceName=filename,
    )
    if mode == "minor":
        warnings.append("原譜為小調調號；簡譜以關係大調首調標示（1 為關係大調主音）。")
    return doc, warnings
