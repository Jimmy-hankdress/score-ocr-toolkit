# -*- coding: utf-8 -*-
"""HOMR 五線譜 OMR 引擎整合（T024，2026-12-10）。

設計原則：
* HOMR 以「獨立子程序」執行（官方 LICENSE_FAQ 建議的清楚分離方式），
  本產品不 import homr 程式碼、不連結其函式庫。
* 固定版本 homr 0.7.1（checkpoint 509，見 requirements-homr.txt）。
* 一律帶 --no-title：停用 RapidOCR 標題偵測（授權審查義務，避免
  RapidOCR 模型散布問題）。
* HOMR 缺失／模型缺失／執行失敗 → 拋 HomrUnavailable，管線據此降級
  至自有五線譜引擎並在 warnings 誠實標示；絕不假裝 HOMR 成功。
* HOMR 輸出 MusicXML 先經正規化（空小節移除、和弦排序、小節內
  升降記號延續）再交 musicxml_import 轉首調簡譜。

授權：homr 程式碼與模型權重依其 LICENSE_FAQ 均以 AGPL-3.0 發布；
訓練資料血統風險（Camera-PrIMuS 等）之律師評估為商業散布前
必要條件（董事長決策 D009）。詳見 repo 根目錄 THIRD_PARTY_LICENSES.md。
"""
from __future__ import annotations

import os
import resource
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from ..config import PATHS
from ..models import ScoreDocument

HOMR_VERSION_PIN = "0.7.1"
HOMR_CHECKPOINT = "509"
LICENSE_NOTICE = (
    "Uses homr (Optical Music Recognition), licensed under AGPL-3.0. "
    "See THIRD_PARTY_LICENSES.md."
)
_TIMEOUT_S = 1200


class HomrUnavailable(RuntimeError):
    """HOMR 不可用（未安裝／模型缺失／執行失敗）。管線應降級並誠實標示。"""


@dataclass
class HomrStatus:
    available: bool = False
    path: str = ""
    version: str = ""
    note: str = ""
    sparse_head: bool = False

    def to_dict(self) -> dict:
        return {
            "available": self.available,
            "engine": "homr",
            "path": self.path,
            "version": self.version,
            "checkpoint": HOMR_CHECKPOINT,
            "sparse_head": self.sparse_head,
            "note": self.note,
            "license": "AGPL-3.0 (code and model weights, per homr LICENSE_FAQ)",
        }


def _exe(name: str) -> str:
    return f"{name}.exe" if sys.platform.startswith("win") else name


def _homr_argv(exe: str | Path, *args: str) -> list[str]:
    """HOMR 子程序命令列；.py 包裝器以目前直譯器執行（跨平台安全）。"""
    exe_str = str(exe)
    if exe_str.endswith(".py"):
        return [sys.executable, exe_str, *args]
    return [exe_str, *args]


def find_sparse_wrapper() -> Path | None:
    """D012 稀疏系統解碼頭包裝器（runtime/homr-sparse/）。

    僅在包裝器與兩個 ONNX 模型（本機檔案，不入 git）齊備時才啟用；
    缺任一檔案即回退一般 HOMR，絕不假裝稀疏頭可用。
    """
    sparse_dir = PATHS.runtime / "homr-sparse"
    wrapper = sparse_dir / "homr_sparse_wrapper.py"
    if not wrapper.exists():
        return None
    if not (sparse_dir / "head_memkv.onnx").exists():
        return None
    if not (sparse_dir / "head_step.onnx").exists():
        return None
    return wrapper


def _homr_candidates() -> list[Path]:
    """HOMR 候選依優先序：HOMR_CMD → 稀疏包裝器 → 隨包 → PATH。"""
    candidates: list[Path] = []
    env = os.environ.get("HOMR_CMD")
    if env and Path(env).exists():
        candidates.append(Path(env))
    sparse = find_sparse_wrapper()
    if sparse is not None:
        candidates.append(sparse)
    bundled = PATHS.runtime / "homr" / _exe("homr")
    if bundled.exists():
        candidates.append(bundled)
    found = shutil.which("homr")
    if found:
        candidates.append(Path(found))
    return candidates


def find_homr() -> Path | None:
    candidates = _homr_candidates()
    return candidates[0] if candidates else None


_status_cache: HomrStatus | None = None


def detect_homr(refresh: bool = False) -> HomrStatus:
    global _status_cache
    if _status_cache is not None and not refresh:
        return _status_cache
    status = HomrStatus()
    candidates = _homr_candidates()
    if not candidates:
        status.note = (
            "找不到 HOMR 引擎。五線譜圖片將降級使用自有幾何引擎（準確率較低）。"
            "安裝方式：pip install -r requirements-homr.txt，或設定環境變數 HOMR_CMD。"
        )
        _status_cache = status
        return status
    # 逐一驗證候選：稀疏包裝器需 homr 套件可 import，驗證失敗即回退
    # 下一候選（一般 HOMR），不因包裝器環境問題宣告整體不可用。
    exe = None
    failures: list[str] = []
    for cand in candidates:
        try:
            proc = subprocess.run(
                _homr_argv(cand, "--help"), capture_output=True, text=True, timeout=60
            )
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{cand}: {exc}")
            continue
        if proc.returncode != 0 or "--no-title" not in (proc.stdout or ""):
            failures.append(f"{cand}: --help 檢查未通過")
            continue
        exe = cand
        break
    if exe is None:
        status.note = (
            "HOMR 執行檔存在但 --help 檢查未通過（可能版本不符或模型缺失）。"
            "五線譜圖片將降級使用自有幾何引擎（準確率較低）。"
        )
        _status_cache = status
        return status
    status.available = True
    status.path = str(exe)
    status.version = HOMR_VERSION_PIN
    status.sparse_head = exe.name == "homr_sparse_wrapper.py"
    status.note = f"HOMR {HOMR_VERSION_PIN}（checkpoint {HOMR_CHECKPOINT}）就緒，以 --no-title 執行。"
    if status.sparse_head:
        status.note += (
            "含稀疏系統解碼頭（D012：以自製合成資料訓練之解碼頭＋幾何音高仲裁，"
            "修正稀疏 lead-sheet 音高誤讀；HOMR 編碼器/解碼器授權血統不變，"
            "商業散布前律師評估仍為必要條件 D009）。"
        )
    _status_cache = status
    return status


# ---------------------------------------------------------------------------
# MusicXML 正規化
# ---------------------------------------------------------------------------

STEP_TO_SEMITONE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def _note_midi(note: ET.Element) -> int | None:
    pitch = note.find("pitch")
    if pitch is None:
        return None
    step = (pitch.findtext("step") or "C").strip().upper()
    alter_txt = pitch.findtext("alter")
    alter = int(float(alter_txt)) if alter_txt else 0
    octave = int(pitch.findtext("octave") or "4")
    return (octave + 1) * 12 + STEP_TO_SEMITONE.get(step, 0) + alter


def _remove_empty_measures(part: ET.Element) -> int:
    """移除零 <note> 的小節（HOMR 偶在首小節輸出全空小節造成編號偏移）。

    若被移除小節帶有 <attributes>（divisions/key/time/clef 等），
    把下一個小節缺少的 attributes 子元素移植過去，避免遺失譜表資訊。
    """
    removed = 0
    measures = part.findall("measure")
    pending_attrs: ET.Element | None = None
    for m in measures:
        if len(m.findall("note")) == 0:
            attrs = m.find("attributes")
            if attrs is not None:
                pending_attrs = attrs
            part.remove(m)
            removed += 1
            continue
        if pending_attrs is not None:
            cur = m.find("attributes")
            if cur is None:
                m.insert(0, deepcopy(pending_attrs))
            else:
                have = {c.tag for c in cur}
                for c in pending_attrs:
                    if c.tag not in have:
                        cur.append(deepcopy(c))
            pending_attrs = None
    return removed


def _sort_chord_groups(measure: ET.Element) -> int:
    """和弦音組排序：低→高（MusicXML 慣例）。回傳重排的組數。

    HOMR 輸出為高→低；正規化後第一音為最低音、其餘帶 <chord/>。
    簡譜旋律萃取由 musicxml_import 取組內最高音（旋律線）。
    """
    children = list(measure)
    sorted_groups = 0
    i = 0
    while i < len(children):
        el = children[i]
        if el.tag != "note" or el.find("chord") is not None or el.find("pitch") is None:
            i += 1
            continue
        group = [el]
        j = i + 1
        while j < len(children) and children[j].tag == "note" and children[j].find("chord") is not None:
            group.append(children[j])
            j += 1
        if len(group) > 1:
            midis = [_note_midi(n) or 0 for n in group]
            if midis != sorted(midis):
                order = sorted(group, key=lambda n: _note_midi(n) or 0)
                # 依 MusicXML 慣例：第一音不帶 <chord/>，其餘帶
                for k, n in enumerate(order):
                    ch = n.find("chord")
                    if k == 0 and ch is not None:
                        n.remove(ch)
                    elif k > 0 and ch is None:
                        n.insert(0, ET.Element("chord"))
                for offset, n in enumerate(order):
                    measure.remove(n)
                    measure.insert(i + offset, n)
                children = list(measure)
                sorted_groups += 1
        i = j
    return sorted_groups


def _carry_accidentals(measure: ET.Element) -> int:
    """小節內升降記號延續：同 (step, octave) 先前音符有顯式 alter 時，
    後續同音高且無 <alter> 的音符補上該 alter（標準記譜語意）。

    HOMR 偶爾只在第一個音輸出升降記號、後續同小節同音高漏掉；
    本補救依記譜規則還原。無法補救「整個小節都沒偵測到記號」的情況。
    """
    carried = 0
    seen: dict[tuple[str, str, str], int] = {}  # (voice, step, octave) -> alter
    for note in measure.findall("note"):
        pitch = note.find("pitch")
        if pitch is None:
            continue
        voice = note.findtext("voice") or "1"
        step = (pitch.findtext("step") or "C").strip().upper()
        octave = (pitch.findtext("octave") or "4").strip()
        key = (voice, step, octave)
        alter_el = pitch.find("alter")
        if alter_el is not None and alter_el.text:
            seen[key] = int(float(alter_el.text))
        elif key in seen and seen[key] != 0:
            alter_el = ET.Element("alter")
            alter_el.text = str(seen[key])
            step_el = pitch.find("step")
            pitch.insert(list(pitch).index(step_el) + 1, alter_el)
            carried += 1
    return carried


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


def _infer_and_insert_key_time(part: ET.Element, stats: "NormalizeStats") -> None:
    """HOMR 輸出不帶 <key>/<time>（調號升降直接寫在各音 alter）。

    以 alter 分布推斷調號（使「alter == 調號預設」比例最高的 fifths），
    插入 <key> 並移除與調號重複的 alter（還原標準記譜語意，讓
    movable-do 換算正確）；拍號以最滿小節的總時值推斷。
    已有 <key>/<time> 時不覆寫。
    """
    measures = part.findall("measure")
    if not measures:
        return
    first_attrs = measures[0].find("attributes")
    has_key = first_attrs is not None and first_attrs.find("key") is not None
    has_time = first_attrs is not None and first_attrs.find("time") is not None
    if has_key and has_time:
        return

    pitched: list[tuple[str, int]] = []
    for note in part.findall(".//note"):
        pitch = note.find("pitch")
        if pitch is None:
            continue
        step = (pitch.findtext("step") or "C").strip().upper()
        alter_txt = pitch.findtext("alter")
        alter = int(float(alter_txt)) if alter_txt else 0
        pitched.append((step, alter))

    if first_attrs is None:
        first_attrs = ET.Element("attributes")
        measures[0].insert(0, first_attrs)

    if not has_key and pitched:
        best_fifths, best_score = 0, -1.0
        for fifths in range(-7, 8):
            kmap = _key_alter_map(fifths)
            matches = sum(1 for step, alter in pitched if alter == kmap.get(step, 0))
            score = matches / len(pitched)
            if score > best_score or (score == best_score and abs(fifths) < abs(best_fifths)):
                best_fifths, best_score = fifths, score
        stats.inferred_fifths = best_fifths
        stats.key_confidence = round(best_score, 4)
        key_el = ET.Element("key")
        fifths_el = ET.SubElement(key_el, "fifths")
        fifths_el.text = str(best_fifths)
        div_el = first_attrs.find("divisions")
        pos = list(first_attrs).index(div_el) + 1 if div_el is not None else 0
        first_attrs.insert(pos, key_el)
        # 注意：不移除 alter。MusicXML 的 alter 為絕對音高變化量，
        # 本產品 importer 以 alter 與調號預設之差判定臨時記號；
        # 移除會把調號內升音誤判為還原記號。

    if not has_time:
        divisions = 1
        div_el = first_attrs.find("divisions")
        if div_el is not None and div_el.text:
            divisions = max(1, int(div_el.text))
        fullest = 0.0
        for m in measures:
            total = 0.0
            for note in m.findall("note"):
                if note.find("chord") is not None:
                    continue
                staff = note.findtext("staff") or "1"
                voice = note.findtext("voice") or "1"
                if staff != "1" or voice != "1":
                    continue
                dur_txt = note.findtext("duration")
                if dur_txt:
                    total += int(dur_txt) / divisions
            fullest = max(fullest, total)
        beats_map = {2.0: (2, 4), 3.0: (3, 4), 4.0: (4, 4), 6.0: (6, 8), 12.0: (12, 8)}
        beats, beat_type = beats_map.get(round(fullest), (4, 4))
        stats.inferred_time = f"{beats}/{beat_type}"
        time_el = ET.Element("time")
        ET.SubElement(time_el, "beats").text = str(beats)
        ET.SubElement(time_el, "beat-type").text = str(beat_type)
        key_el = first_attrs.find("key")
        pos = list(first_attrs).index(key_el) + 1 if key_el is not None else len(list(first_attrs))
        first_attrs.insert(pos, time_el)


def _measure_duration_quarters(measure: ET.Element, divisions: int) -> float:
    total = 0.0
    for note in measure.findall("note"):
        if note.find("chord") is not None:
            continue
        if (note.findtext("staff") or "1") != "1" or (note.findtext("voice") or "1") != "1":
            continue
        dur_txt = note.findtext("duration")
        if dur_txt:
            total += int(dur_txt) / divisions
    return total


def _split_merged_measures(part: ET.Element) -> int:
    """HOMR 偶爾漏檢小節線，把兩小節併成一小節（階段三 st_melody_d_68、
    st_melody_chords 實測：8 小節輸出 7 小節，覆蓋率 0.875）。

    以各小節時值的眾數為目標拍數，在累計時值恰達目標的音符邊界切分
    超長小節。僅處理單譜表 part（多譜表需同步切分各 staff，HOMR 鋼琴
    案未見此問題）；音符跨越邊界（連結線跨小節）時不切，避免破壞時值。
    """
    measures = part.findall("measure")
    if len(measures) < 3:
        return 0
    first_attrs = measures[0].find("attributes")
    divisions = 1
    if first_attrs is not None:
        div_el = first_attrs.find("divisions")
        if div_el is not None and div_el.text:
            divisions = max(1, int(div_el.text))
    # 多譜表不切（backup 結構下逐 staff 同步切分風險高）
    staves = {n.findtext("staff") or "1" for n in part.findall(".//note")}
    if len(staves) > 1:
        return 0
    durations = [round(_measure_duration_quarters(m, divisions), 3) for m in measures]
    counts: dict[float, int] = {}
    for d in durations:
        if d >= 1.0:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        return 0
    target, mode_count = max(counts.items(), key=lambda kv: kv[1])
    if mode_count < 2 or target < 1.0:
        return 0
    splits = 0
    idx = 0
    while idx < len(measures):
        measure = measures[idx]
        total = _measure_duration_quarters(measure, divisions)
        if total <= target + 1e-6:
            idx += 1
            continue
        # 找累計時值恰達 target 的切點（切點後須仍有音符）
        acc = 0.0
        cut_at = None
        children = list(measure)
        for ci, el in enumerate(children):
            if el.tag != "note" or el.find("chord") is not None:
                continue
            dur_txt = el.findtext("duration")
            if not dur_txt:
                continue
            acc += int(dur_txt) / divisions
            if abs(acc - target) < 1e-6:
                # 切點 = 此音符（含其和弦續音）之後
                cut_at = ci + 1
                while cut_at < len(children) and children[cut_at].tag == "note" and children[cut_at].find("chord") is not None:
                    cut_at += 1
                break
            if acc > target + 1e-6:
                break
        if cut_at is None or cut_at >= len(children):
            idx += 1
            continue
        new_measure = ET.Element("measure")
        for el in children[cut_at:]:
            measure.remove(el)
            new_measure.append(el)
        part.insert(list(part).index(measure) + 1, new_measure)
        measures = part.findall("measure")
        splits += 1
        idx += 1  # 新小節可能仍超長（連續合併），下一輪檢查它
    if splits:
        for i, m in enumerate(part.findall("measure"), start=1):
            m.set("number", str(i))
    return splits


_ENHARMONIC_RESPELL = {
    # (step, alter) -> (new_step, octave_delta)：罕見拼寫正規化為
    # 自然音名（HOMR 在老舊印刷密集段輸出 E#/B# 等拼寫，音高正確
    # 但拼寫錯誤會使首調簡譜換算與比對失真；Moonlight p9 實測）。
    ("E", 1): ("F", 0),
    ("B", 1): ("C", 1),
    ("F", -1): ("E", 0),
    ("C", -1): ("B", -1),
    ("E", 2): ("F", 1),   # E## -> F#（alter 2->1）
    ("B", 2): ("C", 1),   # B## -> C#（八度進位，alter 1）
    ("F", -2): ("E", -1),  # Fbb -> Eb
    ("C", -2): ("B", -1),  # Cbb -> Bb（八度退位）
}
_RESPELL_ALTER = {
    ("E", 1): 0, ("B", 1): 0, ("F", -1): 0, ("C", -1): 0,
    ("E", 2): 1, ("B", 2): 1, ("F", -2): -1, ("C", -2): -1,
}


def _respell_enharmonic(part: ET.Element) -> int:
    """等音拼寫正規化：E#/B#/Fb/Cb 與其雙重變化改寫為等音自然拼寫。

    僅處理拼寫層面（MIDI 音高不變）；調性上下文的臨時記號語意由
    importer 依 alter 與調號之差判定，改寫後 alter 同步調整。
    """
    changed = 0
    for note in part.findall(".//note"):
        pitch = note.find("pitch")
        if pitch is None:
            continue
        step_el = pitch.find("step")
        alter_el = pitch.find("alter")
        if step_el is None or alter_el is None or not alter_el.text:
            continue
        step = (step_el.text or "").strip().upper()
        alter = int(float(alter_el.text))
        key = (step, alter)
        if key not in _ENHARMONIC_RESPELL:
            continue
        new_step, oct_delta = _ENHARMONIC_RESPELL[key]
        step_el.text = new_step
        new_alter = _RESPELL_ALTER[key]
        if new_alter == 0:
            pitch.remove(alter_el)
        else:
            alter_el.text = str(new_alter)
        if oct_delta:
            oct_el = pitch.find("octave")
            if oct_el is not None and oct_el.text:
                oct_el.text = str(int(oct_el.text) + oct_delta)
        changed += 1
    return changed


def _merge_fragment_measures(part: ET.Element) -> int:
    """合併碎片小節：時值 <0.35×目標拍數的小節併入相鄰小節。

    HOMR 過度切分偶產生僅含 1–2 音的碎片小節（老舊印刷譜線
    斷裂被誤判小節線）；碎片使後續小節編號整體漂移。目標拍數
    以各小節時值（staff1/voice1）眾數估計；合併後總時值不得
    超過 1.3×目標。僅單譜表 part 執行（多譜表需同步合併各
    staff，風險高，維持原樣）。
    """
    measures = part.findall("measure")
    if len(measures) < 4:
        return 0
    staves = {n.findtext("staff") or "1" for n in part.findall(".//note")}
    if len(staves) > 1:
        return 0
    first_attrs = measures[0].find("attributes")
    divisions = 1
    if first_attrs is not None:
        div_el = first_attrs.find("divisions")
        if div_el is not None and div_el.text:
            divisions = max(1, int(div_el.text))
    durations = [round(_measure_duration_quarters(m, divisions), 3) for m in measures]
    counts: dict[float, int] = {}
    for d in durations:
        if d >= 1.0:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        return 0
    target, mode_count = max(counts.items(), key=lambda kv: kv[1])
    if mode_count < 2 or target < 1.0:
        return 0
    merged = 0
    idx = 0
    while idx < len(measures):
        d = _measure_duration_quarters(measures[idx], divisions)
        if d <= 0 or d >= target * 0.35:
            idx += 1
            continue
        # 併入前一小節（優先）或後一小節，合併後不得超 1.3×目標
        target_idx = None
        if idx > 0:
            prev_d = _measure_duration_quarters(measures[idx - 1], divisions)
            if prev_d + d <= target * 1.3:
                target_idx = idx - 1
        if target_idx is None and idx + 1 < len(measures):
            next_d = _measure_duration_quarters(measures[idx + 1], divisions)
            if next_d + d <= target * 1.3:
                target_idx = idx + 1
        if target_idx is None:
            idx += 1
            continue
        frag = measures[idx]
        dest = measures[target_idx]
        frag_children = [c for c in frag if c.tag != "attributes"]
        if target_idx < idx:
            for c in frag_children:
                frag.remove(c)
                dest.append(c)
        else:
            insert_at = 0
            dest_children = list(dest)
            while insert_at < len(dest_children) and dest_children[insert_at].tag == "attributes":
                insert_at += 1
            for offset, c in enumerate(frag_children):
                frag.remove(c)
                dest.insert(insert_at + offset, c)
        part.remove(frag)
        merged += 1
        measures = part.findall("measure")
        idx = max(0, target_idx)
    if merged:
        for i, m in enumerate(part.findall("measure"), start=1):
            m.set("number", str(i))
    return merged


@dataclass
class NormalizeStats:
    empty_measures_removed: int = 0
    measures_split: int = 0
    measures_merged: int = 0
    enharmonic_respelled: int = 0
    chord_groups_sorted: int = 0
    accidentals_carried: int = 0
    measures: int = 0
    inferred_fifths: int | None = None
    key_confidence: float = 0.0
    key_alters_stripped: int = 0
    inferred_time: str = ""

    def summary(self) -> str:
        parts = []
        if self.empty_measures_removed:
            parts.append(f"移除空小節 {self.empty_measures_removed}")
        if self.measures_split:
            parts.append(f"合併小節切分 {self.measures_split} 處")
        if self.measures_merged:
            parts.append(f"碎片小節合併 {self.measures_merged} 處")
        if self.enharmonic_respelled:
            parts.append(f"等音拼寫正規化 {self.enharmonic_respelled} 音")
        if self.chord_groups_sorted:
            parts.append(f"和弦排序 {self.chord_groups_sorted} 組")
        if self.accidentals_carried:
            parts.append(f"升降記號延續 {self.accidentals_carried} 音")
        if self.inferred_fifths is not None:
            parts.append(
                f"調號推斷 fifths={self.inferred_fifths}（吻合率 {self.key_confidence:.0%}）"
            )
        if self.inferred_time:
            parts.append(f"拍號推斷 {self.inferred_time}")
        return "；".join(parts) if parts else "無需正規化"


def normalize_musicxml(xml_text: str) -> tuple[str, NormalizeStats]:
    """HOMR MusicXML 正規化：空小節移除、和弦排序、升降記號延續、
    調號/拍號推斷補入、小節重編號。"""
    root = ET.fromstring(xml_text)
    stats = NormalizeStats()
    for part in root.findall("part"):
        stats.empty_measures_removed += _remove_empty_measures(part)
        for idx, m in enumerate(part.findall("measure"), start=1):
            m.set("number", str(idx))
            stats.chord_groups_sorted += _sort_chord_groups(m)
            stats.accidentals_carried += _carry_accidentals(m)
        _infer_and_insert_key_time(part, stats)
        stats.measures_split += _split_merged_measures(part)
        stats.measures_merged += _merge_fragment_measures(part)
        stats.enharmonic_respelled += _respell_enharmonic(part)
        stats.measures = max(stats.measures, len(part.findall("measure")))
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True), stats


# ---------------------------------------------------------------------------
# 辨識執行
# ---------------------------------------------------------------------------


@dataclass
class HomrRunResult:
    musicxml: str
    wall_seconds: float
    child_peak_rss_mb: float
    stats: NormalizeStats = field(default_factory=NormalizeStats)


def run_homr_on_image(image_path: Path, work_dir: Path) -> HomrRunResult:
    """對單張影像執行 HOMR（--no-title），回傳正規化後 MusicXML 與量測。"""
    status = detect_homr()
    if not status.available:
        raise HomrUnavailable(status.note or "HOMR 不可用。")
    work_dir.mkdir(parents=True, exist_ok=True)
    img_copy = work_dir / image_path.name
    # 白邊 padding：譜面貼近影像邊緣時 HOMR 譜行偵測易漏音符（階段三
    # st_piano_g_44 實測：加邊後音符 66→73 全數找回）。邊寬取寬度
    # 3%（40–160px）。原始影像不動，只加工工作副本。
    try:
        from PIL import Image as _PILImage

        _img = _PILImage.open(image_path).convert("L")
        _pad = max(40, min(160, int(_img.width * 0.03)))
        _canvas = _PILImage.new("L", (_img.width + 2 * _pad, _img.height + 2 * _pad), 255)
        _canvas.paste(_img, (_pad, _pad))
        _canvas.save(img_copy)
    except Exception:
        if img_copy.resolve() != image_path.resolve():
            shutil.copy2(image_path, img_copy)
    out_xml = img_copy.with_suffix(".musicxml")
    if out_xml.exists():
        out_xml.unlink()

    # 逐譜行系統路徑實測（衝刺二④）：本 VM 上逐系統裁切推論
    # （76 秒）慢於整頁路徑（46 秒）——HOMR 整頁內部已逐系統
    # 處理，裁切重複跑 transformer 反而更慢；且分數無提升。
    # 預設停用速度路徑（HOMR_PARALLEL=1 可啟用於多核環境再測），
    # 逐系統補檢保留為整頁失敗/漏檢時的品質備援。
    parallel = (
        _run_homr_parallel_systems(status, img_copy, work_dir)
        if os.environ.get("HOMR_PARALLEL") == "1"
        else None
    )
    if parallel is not None:
        merged_xml, merged_wall = parallel
        try:
            normalized, stats = normalize_musicxml(merged_xml)
            rss_mb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0
            return HomrRunResult(
                normalized, round(merged_wall, 2), round(rss_mb, 1), stats
            )
        except ET.ParseError:
            pass

    t0 = time.time()
    try:
        proc = subprocess.run(
            _homr_argv(status.path, "--no-title", str(img_copy)),
            capture_output=True, text=True, timeout=_TIMEOUT_S, cwd=str(work_dir),
        )
    except subprocess.TimeoutExpired as exc:
        raise HomrUnavailable(f"HOMR 執行逾時（>{_TIMEOUT_S}s）：{image_path.name}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise HomrUnavailable(f"HOMR 執行失敗：{exc}") from exc
    wall = time.time() - t0
    rss_mb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0

    if proc.returncode != 0 or not out_xml.exists():
        # 整頁失敗（如短譜行頁 HOMR 內部 OpenCV 斷言）先走逐譜行
        # 補檢；補檢亦失敗才宣告不可用。
        merged = _run_homr_per_system(status, img_copy, work_dir)
        if merged is not None:
            merged_xml, merged_wall = merged
            try:
                normalized, stats = normalize_musicxml(merged_xml)
                return HomrRunResult(
                    normalized, round(wall + merged_wall, 2), round(rss_mb, 1), stats
                )
            except ET.ParseError:
                pass
        tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-600:]
        raise HomrUnavailable(
            f"HOMR 辨識失敗（exit {proc.returncode}）：{image_path.name}。{tail}"
        )
    raw_xml = out_xml.read_text(encoding="utf-8-sig", errors="replace")
    try:
        normalized, stats = normalize_musicxml(raw_xml)
    except ET.ParseError as exc:
        raise HomrUnavailable(f"HOMR 輸出 MusicXML 無法解析：{exc}") from exc
    # 短譜行補檢：整頁辨識小節數 ≤1 時（短譜行頁 HOMR 譜行偵測
    # 易整頁漏檢，《十年》董事長樣本 Ellie p2 實測 0 小節），改
    # 逐譜行系統裁切辨識後合併小節。
    if stats.measures <= 1:
        merged = _run_homr_per_system(status, img_copy, work_dir)
        if merged is not None:
            merged_xml, merged_wall = merged
            try:
                normalized, stats = normalize_musicxml(merged_xml)
                wall += merged_wall
            except ET.ParseError:
                pass
    return HomrRunResult(normalized, round(wall, 2), round(rss_mb, 1), stats)


def _detect_staff_systems(img_path: Path) -> list[tuple[int, int, float]]:
    """投影法偵測五線譜系統：回傳 [(上線 y, 下線 y, 線距)]。"""
    import numpy as np
    from PIL import Image

    img = np.array(Image.open(img_path).convert("L"))
    h, w = img.shape
    ink = img < 160
    cov = ink.mean(axis=1)
    line_rows = [y for y in range(h) if cov[y] > 0.45]
    lines: list[list[int]] = []
    for y in line_rows:
        if lines and y - lines[-1][-1] <= 3:
            lines[-1].append(y)
        else:
            lines.append([y])
    centers = [sum(g) / len(g) for g in lines]
    systems: list[tuple[int, int, float]] = []
    i = 0
    while i + 4 < len(centers):
        grp = centers[i : i + 5]
        gaps = [grp[k + 1] - grp[k] for k in range(4)]
        if max(gaps) / max(1.0, min(gaps)) <= 1.6 and 5 <= gaps[0] <= 60:
            systems.append((int(grp[0]), int(grp[-1]), float(gaps[0])))
            i += 5
        else:
            i += 1
    return systems


def _group_staff_systems(
    systems: list[tuple[int, int, float]],
) -> list[list[tuple[int, int, float]]]:
    """把單譜表清單分組為譜行系統：間距 <1.6×譜表高者視為同一
    鋼琴大譜表（高低音譜表成對裁切，HOMR 才能正確輸出雙譜表
    part）；間距大者各自成系統（lead sheet 單譜表譜行）。"""
    groups: list[list[tuple[int, int, float]]] = []
    for sys_ in systems:
        if groups:
            prev = groups[-1][-1]
            staff_h = max(1, prev[1] - prev[0])
            if sys_[0] - prev[1] < staff_h * 1.6 and len(groups[-1]) < 2:
                groups[-1].append(sys_)
                continue
        groups.append([sys_])
    return groups


def _run_homr_parallel_systems(
    status: HomrStatus, img_copy: Path, work_dir: Path
) -> tuple[str, float] | None:
    """逐譜行系統平行執行 HOMR（速度路徑）。

    HOMR 整頁推論逐譜行串行，單頁 39–53 秒；逐系統平行（4 並發）
    可降至 ≤30 秒。裁切時把譜線距放大至約 18px（低解析頁面譜線
    距僅 6px，HOMR 對過小裁切易失敗）。任一系統失敗回傳 None，
    由呼叫端退回整頁路徑（品質優先）。
    """
    from concurrent.futures import ThreadPoolExecutor

    from PIL import Image

    try:
        systems = _detect_staff_systems(img_copy)
    except Exception:
        return None
    groups = _group_staff_systems(systems)
    if len(groups) < 3:
        return None
    # 品質守衛：逐系統平行路徑僅用於全單譜表頁面（lead sheet 型，
    # 實測與整頁同分）；含大譜表（鋼琴雙行）的頁面逐系統裁切使
    # F1 下降（tabi-hard 0.9827→0.9164 實測），退回整頁路徑。
    if any(len(g) > 1 for g in groups):
        return None
    img = Image.open(img_copy).convert("L")
    h = img.height
    sys_dir = work_dir / "parallel-systems"
    sys_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    # 單一 HOMR 程序處理全部系統裁切（多圖參數）：模型只載入
    # 一次。逐系統各開程序在低核數環境因重複載入模型與執行緒
    # 競爭反而更慢（實測 64 秒）；多圖串行攤銷載入成本。
    crop_paths: list[Path] = []
    for si, group in enumerate(groups):
        top, bottom, gap = group[0][0], group[-1][1], group[0][2]
        y0 = max(0, int(top - gap * 4.5))
        y1 = min(h, int(bottom + gap * 4.5))
        crop = img.crop((0, y0, img.width, y1))
        scale = max(1, round(18 / gap)) if gap > 0 else 1
        if scale > 1:
            crop = crop.resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
        crop_path = sys_dir / f"sys{si + 1}.png"
        crop.save(crop_path)
        out_xml = crop_path.with_suffix(".musicxml")
        if out_xml.exists():
            out_xml.unlink()
        crop_paths.append(crop_path)
    try:
        proc = subprocess.run(
            _homr_argv(status.path, "--no-title") + [str(p) for p in crop_paths],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
            cwd=str(sys_dir),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    roots: list[ET.Element] = []
    for crop_path in crop_paths:
        out_xml = crop_path.with_suffix(".musicxml")
        if not out_xml.exists():
            return None
        try:
            roots.append(
                ET.fromstring(out_xml.read_text(encoding="utf-8-sig", errors="replace"))
            )
        except ET.ParseError:
            return None
    base = roots[0]
    base_part = base.find("part")
    if base_part is None:
        return None
    measures: list[ET.Element] = []
    for root in roots:
        part = root.find("part")
        if part is None:
            return None
        measures.extend(deepcopy(m) for m in part.findall("measure"))
    if len(measures) < 3:
        return None
    for child in list(base_part):
        base_part.remove(child)
    for idx, m in enumerate(measures, start=1):
        m.set("number", str(idx))
        base_part.append(m)
    ET.indent(base, space="  ")
    return ET.tostring(base, encoding="unicode", xml_declaration=True), time.time() - t0


def _run_homr_per_system(
    status: HomrStatus, img_copy: Path, work_dir: Path
) -> tuple[str, float] | None:
    """逐譜行系統裁切執行 HOMR，合併各系統小節為單一 MusicXML。

    僅供整頁漏檢時的補檢路徑；任一系統失敗不阻斷其餘系統。
    合併方式：以第一個成功系統的 part-list/attributes 為骨架，
    依序串接各系統 part 的 measure 並重新編號。
    """
    from PIL import Image

    try:
        systems = _detect_staff_systems(img_copy)
    except Exception:
        return None
    if len(systems) < 1:
        return None
    img = Image.open(img_copy).convert("L")
    h = img.height
    sys_dir = work_dir / "per-system"
    sys_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    roots: list[ET.Element] = []
    for si, (top, bottom, gap) in enumerate(systems):
        y0 = max(0, int(top - gap * 4.5))
        y1 = min(h, int(bottom + gap * 4.5))
        crop_path = sys_dir / f"sys{si + 1}.png"
        img.crop((0, y0, img.width, y1)).save(crop_path)
        out_xml = crop_path.with_suffix(".musicxml")
        if out_xml.exists():
            out_xml.unlink()
        try:
            proc = subprocess.run(
                _homr_argv(status.path, "--no-title", str(crop_path)),
                capture_output=True, text=True, timeout=_TIMEOUT_S,
                cwd=str(sys_dir),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0 or not out_xml.exists():
            continue
        try:
            roots.append(ET.fromstring(out_xml.read_text(encoding="utf-8-sig", errors="replace")))
        except ET.ParseError:
            continue
    if not roots:
        return None
    base = roots[0]
    base_part = base.find("part")
    if base_part is None:
        return None
    measures: list[ET.Element] = []
    for root in roots:
        part = root.find("part")
        if part is None:
            continue
        for m in part.findall("measure"):
            measures.append(deepcopy(m))
    if not measures:
        return None
    for child in list(base_part):
        base_part.remove(child)
    for idx, m in enumerate(measures, start=1):
        m.set("number", str(idx))
        base_part.append(m)
    ET.indent(base, space="  ")
    return ET.tostring(base, encoding="unicode", xml_declaration=True), time.time() - t0


def _render_pages(source: Path, kind: str, work_dir: Path) -> list[Path]:
    """把來源轉成 HOMR 可吃的頁面影像清單（影像直接用；PDF 逐頁 300dpi PNG）。"""
    if kind != "pdf" and source.suffix.lower() != ".pdf":
        return [source]
    import fitz  # PyMuPDF（產品既有相依）

    work_dir.mkdir(parents=True, exist_ok=True)
    pages: list[Path] = []
    doc = fitz.open(str(source))
    try:
        for pno in range(len(doc)):
            pix = doc[pno].get_pixmap(dpi=300)
            out = work_dir / f"page_{pno + 1}.png"
            pix.save(str(out))
            pages.append(out)
    finally:
        doc.close()
    return pages


def _detect_barlines(img_path: Path, system: tuple[int, int, float]) -> list[float]:
    """偵測單一譜表系統的小節線 x 座標（欄墨覆蓋率法）。

    小節線欄在譜表上下線之間近乎全墨；譜線本身只佔 5 列，
    覆蓋率門檻 0.7 可區分。回傳內部小節線中心 x（排除譜表
    左右邊界 ±10px）。
    """
    import numpy as np
    from PIL import Image

    img = np.array(Image.open(img_path).convert("L"))
    top, bottom, _gap = system
    band = img[top : bottom + 1]
    if band.shape[0] < 5:
        return []
    ink = band < 160
    cov = ink.mean(axis=0)
    cols = [x for x in range(img.shape[1]) if cov[x] >= 0.7]
    if not cols:
        return []
    runs: list[list[int]] = []
    for x in cols:
        if runs and x - runs[-1][-1] <= 2:
            runs[-1].append(x)
        else:
            runs.append([x])
    centers = [sum(r) / len(r) for r in runs if len(r) <= 8]
    # 譜表水平範圍：譜線列墨的左右界
    line_rows = [y for y in range(band.shape[0]) if ink[y].mean() > 0.45]
    if line_rows:
        xs = np.nonzero(ink[line_rows[0]])[0]
        if len(xs):
            left, right = float(xs.min()), float(xs.max())
            centers = [c for c in centers if left + 10 < c < right - 10]
    return centers


def _attach_chords(
    doc: ScoreDocument, page_image: Path, page_no: int, warnings: list[str]
) -> int:
    """RapidOCR 和弦萃取並指派至本頁小節（lead sheet 和弦路徑）。

    回傳成功指派的和弦數；RapidOCR 不可用時回 0（不影響主辨識）。
    """
    try:
        from . import rapidocr_text
    except Exception:
        return 0
    if not rapidocr_text.detect_rapidocr().available:
        return 0
    try:
        systems = _detect_staff_systems(page_image)
        hits = rapidocr_text.extract_chords(page_image, systems, upscale=2.0)
        if not hits:
            return 0
        barlines = {si: _detect_barlines(page_image, s) for si, s in enumerate(systems)}
        # 每系統小節數以小節線段數估計；與 HOMR 本頁小節數對齊分配
        seg_counts = [len(barlines.get(si, [])) + 1 for si in range(len(systems))]
        page_measures = [m for m in doc.measures if m.sourcePage == page_no]
        total_seg = sum(seg_counts)
        if not page_measures or total_seg <= 0:
            return 0
        assigned = 0
        cum_seg = 0
        for si, seg_n in enumerate(seg_counts):
            for h in [x for x in hits if x.system == si]:
                bars = sorted(barlines.get(si, []))
                seg_idx = sum(1 for bx in bars if h.x >= bx)
                global_seg = cum_seg + seg_idx
                m_idx = min(
                    len(page_measures) - 1,
                    int(global_seg / total_seg * len(page_measures)),
                )
                measure = page_measures[m_idx]
                existing = measure.chordText.strip()
                measure.chordText = f"{existing} {h.symbol}".strip()
                assigned += 1
            cum_seg += seg_n
        if assigned:
            warnings.append(
                f"第 {page_no} 頁 RapidOCR 和弦萃取：{assigned} 個和弦記號已指派至小節。"
            )
        return assigned
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"第 {page_no} 頁和弦萃取失敗（不影響主辨識）：{exc}")
        return 0


def recognize_staff_document_homr(
    source: Path,
    filename: str,
    kind: str = "image",
    work_dir: Path | None = None,
    progress=None,
) -> tuple[ScoreDocument, list[str]]:
    """五線譜圖片/PDF → HOMR → MusicXML（正規化）→ 首調簡譜 ScoreDocument。

    HOMR 不可用或失敗時拋 HomrUnavailable，由管線決定降級。
    """
    from ..formats.musicxml_import import parse_musicxml_document

    status = detect_homr()
    if not status.available:
        raise HomrUnavailable(status.note or "HOMR 不可用。")
    if work_dir is None:
        work_dir = PATHS.work / "homr"
    work_dir.mkdir(parents=True, exist_ok=True)

    pages = _render_pages(source, kind, work_dir / "pages")
    if not pages:
        raise HomrUnavailable("來源沒有可辨識的頁面影像。")

    warnings: list[str] = []
    merged: ScoreDocument | None = None
    total_wall = 0.0
    peak_rss = 0.0
    for idx, page in enumerate(pages, start=1):
        if progress:
            progress(
                0.1 + 0.8 * ((idx - 1) / len(pages)),
                f"HOMR 五線譜辨識 第 {idx}/{len(pages)} 頁…",
            )
        result = run_homr_on_image(page, work_dir / f"page_{idx}")
        total_wall += result.wall_seconds
        peak_rss = max(peak_rss, result.child_peak_rss_mb)
        doc, parse_warnings = parse_musicxml_document(
            result.musicxml.encode("utf-8"), filename
        )
        warnings.extend(parse_warnings)
        warnings.append(
            f"第 {idx} 頁 HOMR 完成：{result.wall_seconds}s，"
            f"正規化（{result.stats.summary()}）。"
        )
        for m in doc.measures:
            m.sourcePage = idx
        _attach_chords(doc, page, idx, warnings)
        if merged is None:
            merged = doc
        else:
            merged.measures.extend(doc.measures)

    assert merged is not None
    merged.title = Path(filename).stem or merged.title
    merged.engineMode = "homr"
    merged.engineNote = (
        f"HOMR {HOMR_VERSION_PIN}（checkpoint {HOMR_CHECKPOINT}，--no-title）五線譜 OMR → "
        f"MusicXML → 首調簡譜｜{len(pages)} 頁｜耗時 {total_wall:.1f}s｜"
        f"子程序峰值記憶體約 {peak_rss:.0f} MB｜{LICENSE_NOTICE}"
    )
    merged.sourceName = filename
    warnings.append(
        "五線譜由 HOMR 辨識；真實印刷譜照片基準仍待階段三補測，"
        "辨識結果請於編輯器校對後再使用。"
    )
    return merged.renumber(), warnings
