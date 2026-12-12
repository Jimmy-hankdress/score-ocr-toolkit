# -*- coding: utf-8 -*-
"""D014 幾何逐音仲裁單元測試：幾何重建、升記號仲裁、幾何重切、譜行排序。

純 Python（sparse_hybrid 不依賴 homr），可在 venv 直接跑。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runtime" / "homr-sparse"))

import sparse_hybrid as sh


def _note(pitch, lift="_", rhythm="note_4", position="upper"):
    return {"rhythm": rhythm, "pitch": pitch, "lift": lift,
            "position": position, "articulation": "_", "slur": "_"}


def _bar():
    return {"rhythm": "barline", "pitch": ".", "lift": ".",
            "position": ".", "articulation": ".", "slur": "."}


def _geo(pitches, xs=None):
    notes = []
    for i, p in enumerate(pitches):
        x = xs[i] if xs else float(i * 10)
        notes.append({"pitch": p, "x": x, "y": 100.0, "clef": "G2"})
    return {"is_grandstaff": False, "barlines": [], "measures": [notes], "notes": notes}


def _geo_staff(measure_pitch_lists):
    measures = []
    notes = []
    x = 0.0
    bars = []
    for mp in measure_pitch_lists:
        seg = []
        # spread each measure's notes across a comparable width so
        # normalize_segments does not merge narrow segments
        step = 100.0 / max(len(mp), 1)
        for j, p in enumerate(mp):
            n = {"pitch": p, "x": x + j * step, "y": 100.0, "clef": "G2"}
            seg.append(n)
            notes.append(n)
        measures.append(seg)
        x += 100.0
        bars.append(x)
    return {"is_grandstaff": False, "barlines": bars[:-1],
            "measures": measures, "notes": notes}


def test_geo_reconstruct_spells_from_key():
    geo = _geo_staff([["D5", "F5"], ["F5", "B4", "C5", "B4", "F4", "F5"]])
    out = sh.geo_reconstruct(geo, fifths=2)  # D major: F#, C#
    pitches = [(s["pitch"], s["lift"]) for s in out if s["rhythm"].startswith("note_")]
    assert pitches == [("D5", "_"), ("F5", "#"),
                       ("F5", "#"), ("B4", "_"), ("C5", "#"),
                       ("B4", "_"), ("F4", "#"), ("F5", "#")]
    # each measure totals 2..4 quarters (normalize merge/split safe)
    assert [s["rhythm"] for s in out if s["rhythm"].startswith("note_")].count("note_2") == 2
    assert [s["rhythm"] for s in out if s["rhythm"].startswith("note_")].count("note_8") == 6


def test_geo_reconstruct_natural_key():
    geo = _geo_staff([["D5", "F5"]])
    out = sh.geo_reconstruct(geo, fifths=0)
    pitches = [(s["pitch"], s["lift"]) for s in out if s["rhythm"].startswith("note_")]
    assert pitches == [("D5", "_"), ("F5", "_")]


def test_page_fifths_picks_healthiest_staff():
    # near-empty fragments misread the key (0/1 sharps); healthy staff reads 2
    assert sh.page_fifths([(1, 0.0), (0, 0.0), (2, 1.0)]) == 2
    assert sh.page_fifths([(2, 0.5), (2, 0.9)]) == 2
    assert sh.page_fifths([]) == 0


def test_sort_row_order_fragments():
    # Ellie p2: right Coda fragment detected before left m46-47 fragment
    rows = [(458.4, 523.4, 960.0), (461.5, 524.7, 160.0), (860.9, 924.7, 160.0)]
    assert sh.sort_row_order(rows) == [1, 0, 2]
    # adjacent systems only touch at boundaries: order kept
    rows = [(195.0, 389.0, 348.0), (389.0, 599.0, 364.0), (590.0, 766.0, 340.0)]
    assert sh.sort_row_order(rows) == [0, 1, 2]
    assert sh.sort_row_order([(0.0, 10.0, 5.0)]) == [0]


def test_lift_arbitration_e_sharp_to_natural():
    # Moonlight p9 mechanism: decoder E# (normalize respells to F) where
    # geometry + key say E natural. F# notes must stay F#.
    header = [{"rhythm": "clef_G2", "pitch": "_", "lift": "_",
               "position": "upper", "articulation": "_", "slur": "_"},
              {"rhythm": "keySignature_4", "pitch": ".", "lift": ".",
               "position": ".", "articulation": ".", "slur": "."}]
    meas = [_note("C4", "#"), _note("E4", "#"), _note("G4", "#"), _bar()]
    symbols = header + meas
    geo = _geo(["C4", "E4", "G4"])
    out, info = sh.per_note_geo_arbitration(symbols, geo, fifths=4)
    got = [(s["pitch"], s["lift"]) for s in out if s["rhythm"].startswith("note_")]
    assert got == [("C4", "#"), ("E4", "_"), ("G4", "#")]
    assert info["lift_corrections"] == 1


def test_lift_arbitration_blocked_when_agreement_high():
    # 4 notes, only one E#: pc agreement 0.75 -> gate blocks, nothing changes.
    header = [{"rhythm": "clef_G2", "pitch": "_", "lift": "_",
               "position": "upper", "articulation": "_", "slur": "_"},
              {"rhythm": "keySignature_4", "pitch": ".", "lift": ".",
               "position": ".", "articulation": ".", "slur": "."}]
    meas = [_note("C4", "#"), _note("E4", "#"), _note("G4", "#"),
            _note("C5", "#"), _bar()]
    symbols = header + meas
    geo = _geo(["C4", "E4", "G4", "C5"])
    out, info = sh.per_note_geo_arbitration(symbols, geo, fifths=4)
    got = [(s["pitch"], s["lift"]) for s in out if s["rhythm"].startswith("note_")]
    assert got == [("C4", "#"), ("E4", "#"), ("G4", "#"), ("C5", "#")]
    assert info["lift_corrections"] == 0


def test_resegment_by_geo_splits_merged():
    # hybrid merged two sparse measures into one; geo has two measures
    header = [{"rhythm": "clef_G2", "pitch": "_", "lift": "_",
               "position": "upper", "articulation": "_", "slur": "_"}]
    meas = [_note("D5"), _note("B4"), _note("B4"),
            _note("D5"), _note("B4"), _note("B4"), _bar()]
    symbols = header + meas
    geo = _geo_staff([["D5", "D5", "B4", "B4"], ["D5", "D5", "B4", "B4"]])
    out, info = sh.resegment_by_geo(symbols, geo, fifths=2)
    assert info["resegmented"] is True
    _h, measures = sh.split_measures(out)
    assert len(measures) == 2
    assert [[s["pitch"] for s in sh.onset_notes(m)] for m in measures] == \
        [["D5", "B4", "B4"], ["D5", "B4", "B4"]]


def test_resegment_noop_when_counts_match():
    header = [{"rhythm": "clef_G2", "pitch": "_", "lift": "_",
               "position": "upper", "articulation": "_", "slur": "_"}]
    meas = [_note("D5"), _note("B4"), _bar(), _note("D5"), _note("B4"), _bar()]
    symbols = header + meas
    geo = _geo_staff([["D5", "B4"], ["D5", "B4"]])
    out, info = sh.resegment_by_geo(symbols, geo, fifths=2)
    assert info["resegmented"] is False
    assert out == symbols


def test_hybrid_staff_applies_lift_arbitration():
    # end-to-end: hybrid_staff output carries the E-natural correction
    header = [{"rhythm": "clef_G2", "pitch": "_", "lift": "_",
               "position": "upper", "articulation": "_", "slur": "_"},
              {"rhythm": "keySignature_4", "pitch": ".", "lift": ".",
               "position": ".", "articulation": ".", "slur": "."}]
    homr = header + [_note("C4", "#"), _note("E4", "#"), _note("G4", "#"), _bar(),
                     _note("C4", "#"), _note("E4", "#"), _note("G4", "#"), _bar()]
    head = [dict(s) for s in homr]
    geo = _geo_staff([["C4", "E4", "G4"], ["C4", "E4", "G4"]])
    out, info = sh.hybrid_staff(homr, head, geo)
    got = [(s["pitch"], s["lift"]) for s in out if s["rhythm"].startswith("note_")]
    assert ("E4", "_") in got
    assert ("E4", "#") not in got
    assert info.get("lift_corrections", 0) >= 1
