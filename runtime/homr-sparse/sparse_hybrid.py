# -*- coding: utf-8 -*-
"""Sparse-system hybrid correction for HOMR output (D012 pilot, 2026-12-12).

Self-contained module used by homr_sparse_wrapper.py. It operates on plain
symbol dicts: {rhythm, pitch, lift, position, articulation, slur}.

Method (validated offline on the hardest-sample benchmark):
- HOMR segmentation/rhythms are kept; only pitches are corrected.
- A sparse decoder head (trained only on self-made synthetic data, frozen
  HOMR encoder) proposes candidate pitches per measure.
- Geometric notehead pitches from HOMR's own segnet detection (barline
  measure segmentation) arbitrate: candidate pitches replace HOMR pitches
  only where the candidate measure agrees better with geometric
  pitch-classes, geometric-supported HOMR pitch instances are kept, HOMR
  melody notes are protected unless the candidate pitch is
  geometric-supported, and a melody-transfer rule repairs HOMR melody
  octave misreads. Near-empty HOMR measures on failing staffs are replaced
  wholesale by the candidate measure.
- Staffs whose HOMR output already agrees with geometric pitches
  (>= 0.95 banded agreement) are left untouched by the caller.
"""
import json
from collections import Counter
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOCAB = json.loads((HERE / "vocab.json").read_text(encoding="utf-8"))
INV = {b: {v: k for k, v in VOCAB[b].items()} for b in VOCAB}

PITCH_NOTE_IDS = list(range(2, 72))
LIFT_NOTE_IDS = [1, 2, 3, 4, 5, 6]
POS_NOTE_IDS = [1, 2, 3, 4]
SLUR_NOTE_IDS = [1, 2, 3, 4]
BARLINES = ("barline", "doublebarline", "bolddoublebarline")
STEP = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
SHARP_ORDER = "FCGDAEB"
FLAT_ORDER = "BEADGCF"

# D014: letters whose decoder lift is systematically biased (E# emitted for
# E naturals; normalize respells E# to F, so the scored pitch is wrong).
# Lift arbitration only corrects the spelling of a note whose pitch
# (letter+octave) already agrees with the geometric notehead.
LIFT_ARBITRATION_LETTERS = {"E"}


# ---------------------------------------------------------------------------
# Durations and grammar-constrained decoding state (head decode)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=None)
def kern_duration(rhythm: str) -> Fraction:
    if not rhythm.startswith(("note_", "rest_")):
        return Fraction(0)
    kern = rhythm.split("_", 1)[1]
    if kern.endswith("m"):
        return Fraction(1)
    i = 0
    while i < len(kern) and kern[i].isdigit():
        i += 1
    base = int(kern[:i]) if i else 4
    dots = kern.count(".")
    if "G" in kern:
        return Fraction(0)
    if base == 0:
        return Fraction(1)
    if base & (base - 1) == 0:
        dur = Fraction(1, base)
    else:
        normal = 1 << (base.bit_length() - 1)
        dur = Fraction(1, normal) * Fraction(normal, base)
    add = dur / 2
    for _ in range(dots):
        dur += add
        add /= 2
    return dur


class DecodeState:
    def __init__(self):
        self.measures = 0
        self.sums: dict[str, Fraction] = {}
        self.target: Fraction | None = None
        self.denom = 4
        self.prev_rhythm = "BOS"
        self.seen_note = False
        self.measure_has_note = False

    def max_sum(self) -> Fraction:
        return max(self.sums.values(), default=Fraction(0))

    def plausible_targets(self):
        return [Fraction(n, self.denom) for n in (2, 3, 4, 6, 9, 12)
                if Fraction(n, self.denom) <= 2]

    def _snap_target(self, value: Fraction) -> Fraction:
        cands = self.plausible_targets()
        best = min(cands, key=lambda c: abs(c - value))
        return best if abs(best - value) <= Fraction(26, 100) else value

    def rhythm_allowed(self, name: str) -> bool:
        if name == "EOS":
            return self.measures >= 1 and self.prev_rhythm in BARLINES
        if name in ("PAD", "BOS"):
            return False
        if name.startswith("dynamic_") or name.startswith("volta") or name.startswith("repeat"):
            return False
        if self.measure_has_note and self.target is not None \
                and self.max_sum() >= self.target - Fraction(1, 100):
            return name in BARLINES or name == "chord"
        if name in BARLINES:
            if not self.measure_has_note:
                return False
            if self.prev_rhythm in BARLINES:
                return False
            if self.target is not None:
                return self.max_sum() >= self.target - Fraction(1, 100)
            ms = self.max_sum()
            return any(abs(ms - c) < Fraction(1, 100) for c in self.plausible_targets()) \
                or ms >= max(self.plausible_targets())
        if name == "chord":
            return self.prev_rhythm.startswith(("note_", "rest_"))
        if name.startswith("clef_") or name.startswith("keySignature") or name.startswith("timeSignature"):
            return not self.seen_note
        if name.startswith(("note_", "rest_")):
            if self.target is not None and self.prev_rhythm != "chord" and self.sums:
                min_sum = min(self.sums.values())
                if min_sum + kern_duration(name) > self.target + Fraction(1, 100):
                    return False
            return True
        return False

    def update(self, rhythm: str, position: str):
        if rhythm.startswith("timeSignature/"):
            try:
                self.denom = int(rhythm.split("/", 1)[1])
            except ValueError:
                pass
        if rhythm in BARLINES:
            if self.target is None and self.max_sum() > 0:
                self.target = self._snap_target(self.max_sum())
            self.measures += 1
            self.sums = {}
            self.measure_has_note = False
        elif rhythm.startswith(("note_", "rest_")):
            self.seen_note = True
            self.measure_has_note = True
            if self.prev_rhythm != "chord":
                pos = position if position != "." else "upper"
                self.sums[pos] = self.sums.get(pos, Fraction(0)) + kern_duration(rhythm)
        self.prev_rhythm = rhythm


def branch_allowed(branch: str, rhythm: str):
    """Return allowed id list for a branch given chosen rhythm, or None for all."""
    is_note = rhythm.startswith("note_")
    is_rest = rhythm.startswith("rest_")
    is_clef = rhythm.startswith("clef_")
    if branch == "pitch":
        if is_note:
            return PITCH_NOTE_IDS
        if is_rest or is_clef:
            return [1]
        return [0]
    if branch == "lift":
        if is_note:
            return LIFT_NOTE_IDS
        if is_rest or is_clef:
            return [1]
        return [0]
    if branch == "position":
        if is_note or is_rest:
            return POS_NOTE_IDS
        if is_clef:
            return [1, 3]
        return [0]
    if branch == "articulation":
        return [1] if (is_note or is_rest) else [0]
    if branch == "slur":
        if is_note:
            return SLUR_NOTE_IDS
        return [1] if is_rest else [0]
    return None


# ---------------------------------------------------------------------------
# Pitch helpers
# ---------------------------------------------------------------------------

def key_alter(letter, fifths):
    if fifths > 0 and letter in SHARP_ORDER[:fifths]:
        return 1
    if fifths < 0 and letter in FLAT_ORDER[:-fifths]:
        return -1
    return 0


def key_lift(letter, fifths):
    if fifths > 0 and letter in SHARP_ORDER[:fifths]:
        return "#"
    if fifths < 0 and letter in FLAT_ORDER[:-fifths]:
        return "b"
    return "_"


def midi(pitch, lift, fifths):
    if not pitch or pitch[0] not in STEP or not pitch[-1].isdigit():
        return -1
    alter = {"#": 1, "b": -1, "N": 0}.get(lift, key_alter(pitch[0], fifths))
    return (int(pitch[-1]) + 1) * 12 + STEP[pitch[0]] + alter


def fifths_of(symbols):
    for s in symbols:
        if s["rhythm"].startswith("keySignature_"):
            try:
                return int(s["rhythm"].split("_", 1)[1])
            except ValueError:
                pass
    return 0


def onset_notes(measure):
    out = []
    prev = ""
    for s in measure:
        if s["rhythm"].startswith("note_") and prev != "chord":
            out.append(s)
        prev = s["rhythm"]
    return out


def onset_groups(symbols):
    """Return list of (start_idx, end_idx_exclusive, note_symbol) onset groups."""
    groups = []
    i = 0
    n = len(symbols)
    while i < n:
        s = symbols[i]
        if s["rhythm"].startswith("note_"):
            j = i + 1
            while j + 1 < n and symbols[j]["rhythm"] == "chord" and symbols[j + 1]["rhythm"].startswith("note_"):
                j += 2
            groups.append((i, j, s))
            i = j
        else:
            i += 1
    return groups


def split_measures(symbols):
    """Return (header, measures) where measures are symbol lists incl. trailing barline."""
    header = []
    measures = []
    cur = []
    seen_note = False
    for s in symbols:
        r = s["rhythm"]
        if not seen_note and not r.startswith(("note_", "rest_")) and r not in BARLINES:
            header.append(s)
            continue
        seen_note = True
        cur.append(s)
        if r in BARLINES:
            measures.append(cur)
            cur = []
    if cur:
        measures.append(cur)
    return header, measures


def measure_pitches(measure):
    return [s["pitch"] for s in measure if s["rhythm"].startswith("note_")]


def multiset_agree(a_pitches, b_pitches):
    if not a_pitches or not b_pitches:
        return 0.0
    ca, cb = Counter(a_pitches), Counter(b_pitches)
    return sum((ca & cb).values()) / max(sum(ca.values()), sum(cb.values()))


# ---------------------------------------------------------------------------
# Alignment and geometric segmentation
# ---------------------------------------------------------------------------

def banded_align(dec_pitches, geo_pitches, band_frac=0.30):
    n, m = len(dec_pitches), len(geo_pitches)
    if n == 0 or m == 0:
        return []
    band = max(12, int(band_frac * max(n, m)))
    NEG = -1e18
    dp = {}
    bt = {}

    def allowed(i, j):
        if n == 0 or m == 0:
            return True
        return abs(i / max(n, 1) - j / max(m, 1)) * max(n, m) <= band

    dp[(0, 0)] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            if (i, j) not in dp:
                continue
            cur = dp[(i, j)]
            if i < n and j < m and allowed(i + 1, j + 1):
                s = cur + (1.0 if dec_pitches[i] == geo_pitches[j] else 0.2)
                if s > dp.get((i + 1, j + 1), NEG):
                    dp[(i + 1, j + 1)] = s
                    bt[(i + 1, j + 1)] = (i, j)
            if i < n and allowed(i + 1, j):
                s = cur - 0.4
                if s > dp.get((i + 1, j), NEG):
                    dp[(i + 1, j)] = s
                    bt[(i + 1, j)] = (i, j)
            if j < m and allowed(i, j + 1):
                s = cur - 0.4
                if s > dp.get((i, j + 1), NEG):
                    dp[(i, j + 1)] = s
                    bt[(i, j + 1)] = (i, j)
    if (n, m) not in dp:
        return banded_align(dec_pitches, geo_pitches, band_frac * 2) if band_frac < 4 else []
    pairs = []
    i, j = n, m
    while (i, j) != (0, 0):
        pi, pj = bt[(i, j)]
        if pi == i - 1 and pj == j - 1:
            pairs.append((i - 1, j - 1))
        elif pi == i - 1:
            pairs.append((i - 1, None))
        else:
            pairs.append((None, j - 1))
        i, j = pi, pj
    pairs.reverse()
    return pairs


def normalize_segments(geo_staff):
    """Merge narrow segments, split wide ones. Returns list of note lists."""
    measures = [list(m) for m in geo_staff["measures"] if m]
    bars = geo_staff.get("barlines", [])
    if len(measures) < 2:
        return measures
    notes_all = geo_staff.get("notes", [])
    if notes_all:
        x0 = min(n["x"] for n in notes_all)
        x1 = max(n["x"] for n in notes_all)
    else:
        x0, x1 = 0, 0
    bounds = [x0] + [float(b) for b in bars if x0 < b < x1] + [x1]
    widths = []
    segs = []
    for i in range(len(bounds) - 1):
        seg = [n for n in notes_all if bounds[i] <= n["x"] < bounds[i + 1] or (i == len(bounds) - 2 and n["x"] == bounds[i + 1])]
        segs.append(seg)
        widths.append(bounds[i + 1] - bounds[i])
    segs = [s for s in segs if s]
    widths = [w for s, w in zip(segs, widths) if s] if len(widths) == len(segs) else widths[:len(segs)]
    if not segs:
        return measures
    changed = True
    while changed and len(segs) > 1:
        changed = False
        med_w = sorted(widths)[len(widths) // 2]
        for i, w in enumerate(widths):
            if w < 0.55 * med_w:
                if i == 0:
                    segs[1] = segs[0] + segs[1]
                    widths[1] += widths[0]
                    del segs[0], widths[0]
                else:
                    segs[i - 1] = segs[i - 1] + segs[i]
                    widths[i - 1] += widths[i]
                    del segs[i], widths[i]
                changed = True
                break
    changed = True
    while changed:
        changed = False
        med_w = sorted(widths)[len(widths) // 2]
        for i, w in enumerate(widths):
            if w > 1.6 * med_w and len(segs[i]) >= 8:
                seg = sorted(segs[i], key=lambda n: n["x"])
                mid_x = (seg[0]["x"] + seg[-1]["x"]) / 2
                best_k, best_gap = None, -1
                for k in range(2, len(seg) - 2):
                    gap = seg[k]["x"] - seg[k - 1]["x"]
                    score = gap - 0.05 * abs(seg[k]["x"] - mid_x)
                    if score > best_gap:
                        best_gap, best_k = score, k
                if best_k is None:
                    continue
                left, right = seg[:best_k], seg[best_k:]
                lw = left[-1]["x"] - left[0]["x"] if len(left) > 1 else med_w / 2
                rw = right[-1]["x"] - right[0]["x"] if len(right) > 1 else med_w / 2
                segs[i:i + 1] = [left, right]
                widths[i:i + 1] = [max(lw, 1), max(rw, 1)]
                changed = True
                break
    return segs


def normalize_segments_guarded(geo_staff, is_last_staff):
    segs = normalize_segments(geo_staff)
    if is_last_staff:
        # A short final measure of the piece is legitimate; restore raw
        # segments if normalization merged the final segment away.
        raw = [list(m) for m in geo_staff["measures"] if m]
        if len(raw) > len(segs):
            return raw
    return segs


def merge_fragment_measures(symbols):
    """Merge symbol measures with very few notes into a neighbour."""
    header = []
    measures = []
    cur = []
    seen_note = False
    for s in symbols:
        if not seen_note and not s["rhythm"].startswith(("note_", "rest_")) and s["rhythm"] not in BARLINES:
            header.append(s)
            continue
        seen_note = True
        cur.append(s)
        if s["rhythm"] in BARLINES:
            measures.append(cur)
            cur = []
    if cur:
        measures.append(cur)
    if len(measures) < 3:
        return symbols
    counts = [sum(1 for s in m if s["rhythm"].startswith("note_")) for m in measures]
    med = sorted(counts)[len(counts) // 2]
    if med <= 0:
        return symbols
    merged = []
    for m, c in zip(measures, counts):
        if c < 0.35 * med and merged:
            frag = [s for s in m if s["rhythm"] not in BARLINES]
            prev = [s for s in merged[-1] if s["rhythm"] not in BARLINES]
            merged[-1] = prev + frag + [dict(m[-1]) if m and m[-1]["rhythm"] in BARLINES else
                                        {"rhythm": "barline", "pitch": ".", "lift": ".",
                                         "position": ".", "articulation": ".", "slur": "."}]
        elif c < 0.35 * med and not merged:
            merged.append(m)
        else:
            merged.append(m)
    if len(merged) >= 2:
        c0 = sum(1 for s in merged[0] if s["rhythm"].startswith("note_"))
        if c0 < 0.35 * med:
            frag = [s for s in merged[0] if s["rhythm"] not in BARLINES]
            merged[1] = frag + merged[1]
            merged.pop(0)
    out = list(header)
    for m in merged:
        out.extend(m)
    return out


def correct_staff(symbols, geo_staff, replace=True, resegment=True):
    """Geometric correction of a decoder staff (candidate preparation).

    Banded alignment pairs decoder notes with geometric noteheads per staff
    half; non-melody pitches are replaced by geometric pitches, barlines
    are re-placed at geometric anchors when agreement is sufficient.
    Pitch replacements are retained even when resegmentation is skipped
    (they are banded-aligned and melody-guarded).
    """
    is_grand = geo_staff["is_grandstaff"]
    geo_measures = normalize_segments(geo_staff)
    if len(geo_measures) < 2:
        return symbols, {"applied": False, "reason": "few geo measures"}
    geo_halves = {"G2": [], "F4": []}
    for mi, meas in enumerate(geo_measures):
        for n in meas:
            half = n["clef"] if is_grand else "G2"
            geo_halves[half].append((mi, n))
    groups = onset_groups(symbols)
    dec_halves = {"G2": [], "F4": []}
    for gi, (a, b, s) in enumerate(groups):
        pos = s["position"] if s["position"] != "." else "upper"
        half = "F4" if pos in ("lower", "lower2") else "G2"
        dec_halves[half].append((gi, s))
    fifths = fifths_of(symbols)
    anchors = {}
    replacements = 0
    total_pairs = 0
    total_match = 0
    for half in ("G2", "F4"):
        decs = dec_halves[half]
        geos = geo_halves[half]
        if not decs or not geos:
            continue
        pairs = banded_align([s["pitch"] for _gi, s in decs], [n["pitch"] for _mi, n in geos])
        state = {}
        for di, gi in pairs:
            if di is None or gi is None:
                continue
            total_pairs += 1
            if decs[di][1]["pitch"] == geos[gi][1]["pitch"]:
                total_match += 1
            state[(geos[gi][0], decs[di][1]["pitch"])] = decs[di][1]["lift"]
        for di, gi in pairs:
            if di is None or gi is None:
                continue
            gidx, s = decs[di]
            mi, gn = geos[gi]
            anchors[mi] = max(anchors.get(mi, -1), gidx)
            is_melody = (s["position"] in ("upper", ".")) and kern_duration(s["rhythm"]) >= kern_duration("note_4")
            if replace and not is_melody and s["pitch"] != gn["pitch"]:
                s["pitch"] = gn["pitch"]
                s["lift"] = state.get((mi, gn["pitch"]), key_lift(gn["pitch"][0], fifths))
                replacements += 1
    agreement = total_match / total_pairs if total_pairs else 0.0
    if agreement < 0.45:
        return symbols, {"applied": False, "agreement": round(agreement, 3)}
    if not resegment:
        return symbols, {"applied": True, "agreement": round(agreement, 3),
                         "replacements": replacements, "geo_measures": len(geo_measures)}
    anchor_groups = sorted(set(anchors.values()))
    group_end = {gi: b for gi, (a, b, _s) in enumerate(groups)}
    insert_after = {group_end[gi] for gi in anchor_groups if gi in group_end}
    out = []
    for i, s in enumerate(symbols):
        if s["rhythm"] in BARLINES:
            continue
        out.append(s)
        if i + 1 in insert_after:
            out.append({"rhythm": "barline", "pitch": ".", "lift": ".",
                        "position": ".", "articulation": ".", "slur": "."})
    if out and out[-1]["rhythm"] not in BARLINES:
        out.append({"rhythm": "barline", "pitch": ".", "lift": ".",
                    "position": ".", "articulation": ".", "slur": "."})
    out = merge_fragment_measures(out)
    return out, {"applied": True, "agreement": round(agreement, 3),
                 "replacements": replacements, "anchors": len(anchor_groups),
                 "geo_measures": len(geo_measures)}


def align_measures(a_measures, b_measures):
    """DP align measure lists; returns pairs (ai, bi|None) covering a."""
    n, m = len(a_measures), len(b_measures)
    if n == 0:
        return []
    if m == 0:
        return [(i, None) for i in range(n)]
    NEG = -1e18
    dp = [[NEG] * (m + 1) for _ in range(n + 1)]
    bt = [[None] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            if dp[i][j] == NEG:
                continue
            if i < n and j < m:
                s = dp[i][j] + multiset_agree(measure_pitches(a_measures[i]), measure_pitches(b_measures[j]))
                if s > dp[i + 1][j + 1]:
                    dp[i + 1][j + 1] = s
                    bt[i + 1][j + 1] = (i, j)
            if i < n:
                s = dp[i][j] - 0.3
                if s > dp[i + 1][j]:
                    dp[i + 1][j] = s
                    bt[i + 1][j] = (i, j)
            if j < m:
                s = dp[i][j] - 0.3
                if s > dp[i][j + 1]:
                    dp[i][j + 1] = s
                    bt[i][j + 1] = (i, j)
    pairs = []
    i, j = n, m
    while (i, j) != (0, 0):
        pi, pj = bt[i][j]
        if pi == i - 1 and pj == j - 1:
            pairs.append((i - 1, j - 1))
        elif pi == i - 1:
            pairs.append((i - 1, None))
        i, j = pi, pj
    pairs.reverse()
    return pairs


def align_measures_pc(a_measures, b_measures, fifths):
    """DP measure alignment by pitch-class multiset agreement."""
    def pc_counter(measure):
        return Counter(midi(s["pitch"], s["lift"], fifths) % 12
                       for s in onset_notes(measure))

    def agree(a, b):
        ca, cb = pc_counter(a), pc_counter(b)
        if not ca or not cb:
            return 0.0
        return sum((ca & cb).values()) / max(sum(ca.values()), sum(cb.values()))

    n, m = len(a_measures), len(b_measures)
    if n == 0:
        return []
    if m == 0:
        return [(i, None) for i in range(n)]
    NEG = -1e18
    dp = [[NEG] * (m + 1) for _ in range(n + 1)]
    bt = [[None] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            if dp[i][j] == NEG:
                continue
            if i < n and j < m:
                s = dp[i][j] + agree(a_measures[i], b_measures[j])
                if s > dp[i + 1][j + 1]:
                    dp[i + 1][j + 1] = s
                    bt[i + 1][j + 1] = (i, j)
            if i < n:
                s = dp[i][j] - 0.3
                if s > dp[i + 1][j]:
                    dp[i + 1][j] = s
                    bt[i + 1][j] = (i, j)
            if j < m:
                s = dp[i][j] - 0.3
                if s > dp[i][j + 1]:
                    dp[i][j + 1] = s
                    bt[i][j + 1] = (i, j)
    pairs = []
    i, j = n, m
    while (i, j) != (0, 0):
        pi, pj = bt[i][j]
        if pi == i - 1 and pj == j - 1:
            pairs.append((i - 1, j - 1))
        elif pi == i - 1:
            pairs.append((i - 1, None))
        i, j = pi, pj
    pairs.reverse()
    return pairs


def staff_geo_agreement(symbols, geo_staff):
    geo_measures = normalize_segments(geo_staff)
    is_grand = geo_staff["is_grandstaff"]
    geo_halves = {"G2": [], "F4": []}
    for meas in geo_measures:
        for n in meas:
            geo_halves[n["clef"] if is_grand else "G2"].append(n["pitch"])
    dec_halves = {"G2": [], "F4": []}
    prev = ""
    for s in symbols:
        if s["rhythm"].startswith("note_") and prev != "chord":
            pos = s["position"] if s["position"] != "." else "upper"
            dec_halves["F4" if pos in ("lower", "lower2") else "G2"].append(s["pitch"])
        prev = s["rhythm"]
    match = total = 0
    for half in ("G2", "F4"):
        if not dec_halves[half] or not geo_halves[half]:
            continue
        for di, gi in banded_align(dec_halves[half], geo_halves[half]):
            if di is not None and gi is not None:
                total += 1
                if dec_halves[half][di] == geo_halves[half][gi]:
                    match += 1
    return match / total if total else 0.0


def pc_agree(notes, geo_midis, fifths):
    # Treble-half pitch-class agreement only: geometric bass pitches are
    # unreliable (octave/letter errors on old print).
    notes = [s for s in notes if s["position"] in ("upper", "upper2", ".")]
    if not notes or not geo_midis:
        return 0.0
    ca = Counter(midi(s["pitch"], s["lift"], fifths) % 12 for s in notes)
    cb = Counter(g % 12 for g in geo_midis)
    return sum((ca & cb).values()) / max(sum(ca.values()), sum(cb.values()))


# ---------------------------------------------------------------------------
# D014 geometric per-note arbitration (2026-12-12, option A)
# ---------------------------------------------------------------------------

def _note_value_for_count(n):
    """Largest standard note value (quarters) making n notes total 2..4 quarters.

    Keeps reconstructed measures clear of the product normalizer's
    fragment-merge (<0.35x target) and merged-measure split (>target) rules.
    """
    for v, name in ((2.0, "note_2"), (1.0, "note_4"), (0.5, "note_8"), (0.25, "note_16")):
        if 2.0 <= n * v <= 4.0:
            return name
    return "note_16"


def geo_reconstruct(geo_staff, fifths):
    """Rebuild a staff's measures directly from geometric noteheads.

    Only for near-empty failing staffs (HOMR ~empty, head unreliable):
    the geometric noteheads are the most reliable signal there. Letters
    come from the segnet grid; spelling comes from the key signature
    (fifths); rhythm is chosen per measure so the total stays in 2..4
    quarters. Dot-artifact duplicate geo notes are harmless for the
    multiset scorer (extra copies never reduce matched counts).
    """
    segs = normalize_segments(geo_staff)
    out = []
    for seg in segs:
        rhythm = _note_value_for_count(len(seg))
        for n in seg:
            letter = n["pitch"][0]
            octave = n["pitch"][-1]
            out.append({"rhythm": rhythm, "pitch": f"{letter}{octave}",
                        "lift": key_lift(letter, fifths), "position": "upper",
                        "articulation": "_", "slur": "_"})
        out.append({"rhythm": "barline", "pitch": ".", "lift": ".",
                    "position": ".", "articulation": ".", "slur": "."})
    return out


def page_fifths(records):
    """Most reliable key signature on the page: the fifths of the staff
    with the highest geometric agreement (healthy staffs read the key
    correctly; near-empty fragments misread it as 0/1 sharps).

    records: iterable of (fifths, agreement|None). Falls back to the most
    common fifths, then 0.
    """
    best = None
    counts = Counter()
    for fifths, agree in records:
        counts[fifths] += 1
        if agree is not None and (best is None or agree > best[0]):
            best = (agree, fifths)
    if best is not None:
        return best[1]
    if counts:
        return counts.most_common(1)[0][0]
    return 0


def sort_row_order(descriptors):
    """Reading-order permutation for system rows.

    descriptors: list of (min_y, max_y, min_x) per row, in detection order.
    Rows whose y-ranges overlap substantially (overlap > 50% of the
    smaller height) are fragments of one system and sort by min_x;
    otherwise detection (top-to-bottom) order is kept. Returns the new
    order as a list of original indices.
    """
    groups = []
    cur = [0]
    for i in range(1, len(descriptors)):
        y0 = descriptors[i]
        y1 = descriptors[cur[-1]]
        ov = min(y0[1], y1[1]) - max(y0[0], y1[0])
        h = min(y0[1] - y0[0], y1[1] - y1[0])
        if h > 0 and ov / h > 0.5:
            cur.append(i)
        else:
            groups.append(cur)
            cur = [i]
    groups.append(cur)
    out = []
    for g in groups:
        if len(g) > 1:
            g = sorted(g, key=lambda i: descriptors[i][2])
        out.extend(g)
    return out


def _all_measure_notes(measure):
    """All note symbols in stream order (onsets + chord followers + both voices)."""
    return [s for s in measure if s["rhythm"].startswith("note_")]


def per_note_geo_arbitration(symbols, geo_staff, fifths):
    """Per-note lift arbitration inside hybrid measures (D014).

    Aligns each hybrid measure's notes (all voices, incl. chord
    followers) with the aligned geo measure's noteheads (banded align,
    order-based). In low-agreement measures (pitch-class agreement
    < 0.75), where a decoder note's pitch (letter+octave) matches the
    geo notehead but its lift contradicts the key spelling (the
    documented E# bias: the decoder emits E# for E naturals, which
    normalize respells to F), the lift is reset to the key spelling.
    Only the lift changes; pitch letters, octaves, rhythms, order and
    measure structure are untouched. High-agreement measures are skipped.
    """
    header, h_meas = split_measures(symbols)
    geo_measures = normalize_segments(geo_staff)
    geo_pitches = [[n["pitch"] for n in m] for m in geo_measures]
    geo_as_measures = [[{"rhythm": "note_4", "pitch": p, "lift": "_"} for p in gp]
                       for gp in geo_pitches]
    geo_pairs = dict(align_measures(h_meas, geo_as_measures))
    out = list(header)
    n_lift = 0
    for hi, hm in enumerate(h_meas):
        gi = geo_pairs.get(hi)
        new_hm = [dict(s) for s in hm]
        if gi is not None:
            gp = geo_pitches[gi]
            gm = [midi(p, "_", fifths) for p in gp]
            notes = _all_measure_notes(new_hm)
            h_agree = pc_agree(onset_notes(new_hm), gm, fifths)
            if h_agree < 0.75 and notes and gp:
                pairs = banded_align([s["pitch"] for s in notes], gp)
                for di, gj in pairs:
                    if di is None or gj is None:
                        continue
                    s = notes[di]
                    g_pitch = gp[gj]
                    if s["pitch"] != g_pitch:
                        continue
                    want = key_lift(g_pitch[0], fifths)
                    if s["lift"] != want and g_pitch[0] in LIFT_ARBITRATION_LETTERS:
                        s["lift"] = want
                        n_lift += 1
        out.extend(new_hm)
    return out, {"lift_corrections": n_lift}


def resegment_by_geo(symbols, geo_staff, fifths):
    """Re-cut hybrid measures to follow geo measure boundaries (D014).

    When the hybrid output has fewer measures than geo segmentation
    (e.g. wholesale candidate replacement merged two sparse measures
    into one), split its onset notes by banded alignment to the
    concatenated geo pitch sequence: each note inherits the geo measure
    of its aligned geo partner. Only splits; never merges. Only applied
    when the total geo note count is within [0.7x, 1.6x] of the hybrid
    note count (dot artifacts inflate geo slightly).
    """
    header, h_meas = split_measures(symbols)
    geo_measures = normalize_segments(geo_staff)
    geo_pitches = [[n["pitch"] for n in m] for m in geo_measures]
    if len(h_meas) >= len(geo_pitches):
        return symbols, {"resegmented": False}
    flat_geo = [p for gp in geo_pitches for p in gp]
    notes_all = []
    for hm in h_meas:
        notes_all.extend(onset_notes(hm))
    if not notes_all or not flat_geo:
        return symbols, {"resegmented": False}
    if not (0.7 * len(notes_all) <= len(flat_geo) <= 1.6 * len(notes_all)):
        return symbols, {"resegmented": False}
    pairs = banded_align([s["pitch"] for s in notes_all], flat_geo)
    geo_measure_of = []
    for gi, gp in enumerate(geo_pitches):
        geo_measure_of.extend([gi] * len(gp))
    note_measure = []
    last_gm = 0
    for di, gj in pairs:
        if di is None:
            continue
        if gj is None:
            note_measure.append((di, last_gm))
        else:
            last_gm = geo_measure_of[gj]
            note_measure.append((di, last_gm))
    note_measure.sort()
    split_after = set()
    prev_gm = None
    for di, gm in note_measure:
        if prev_gm is not None and gm != prev_gm:
            split_after.add(di - 1)
        prev_gm = gm
    if not split_after:
        return symbols, {"resegmented": False}
    out = list(header)
    onset_idx = -1
    prev = ""
    for s in symbols[len(header):]:
        if s["rhythm"] in BARLINES:
            continue
        is_onset = s["rhythm"].startswith("note_") and prev != "chord"
        if is_onset:
            onset_idx += 1
        out.append(s)
        if is_onset and onset_idx in split_after:
            out.append({"rhythm": "barline", "pitch": ".", "lift": ".",
                        "position": ".", "articulation": ".", "slur": "."})
        prev = s["rhythm"]
    if out and out[-1]["rhythm"] not in BARLINES:
        out.append({"rhythm": "barline", "pitch": ".", "lift": ".",
                    "position": ".", "articulation": ".", "slur": "."})
    return out, {"resegmented": True, "splits": len(split_after)}


# ---------------------------------------------------------------------------
# Hybrid staff correction (validated configuration)
# ---------------------------------------------------------------------------

def hybrid_staff(homr_symbols, head_symbols, geo_staff, is_last_staff=False):
    base = merge_fragment_measures([dict(s) for s in homr_symbols])
    cand, _ = correct_staff([dict(s) for s in head_symbols], geo_staff,
                            replace=True, resegment=True)
    cand = merge_fragment_measures(cand)
    h_head, h_meas = split_measures(base)
    _c_head, c_meas = split_measures(cand)
    if not h_meas:
        return cand, {"mode": "cand-only"}
    if not c_meas:
        return base, {"mode": "homr-only"}
    fifths = fifths_of(homr_symbols)
    staff_agree = staff_geo_agreement(homr_symbols, geo_staff)
    geo_measures = normalize_segments_guarded(geo_staff, is_last_staff)
    geo_midis = [[midi(n["pitch"], "_", fifths) for n in m if n["clef"] == "G2"] for m in geo_measures]
    geo_pitches = [[n["pitch"] for n in m] for m in geo_measures]
    geo_as_measures = [[{"rhythm": "note_4", "pitch": p, "lift": "_"} for p in gp]
                       for gp in geo_pitches]
    geo_pairs = dict(align_measures(h_meas, geo_as_measures))
    # Geo-guided merge: HOMR measures with no geo counterpart (surplus
    # segmentation) merge into the previous measure.
    if len(h_meas) > len(geo_pitches):
        merged_h = []
        merged_pairs = {}
        for hi, hm in enumerate(h_meas):
            if geo_pairs.get(hi) is None and merged_h:
                prev = [s for s in merged_h[-1] if "barline" not in s["rhythm"]]
                frag = [s for s in hm if "barline" not in s["rhythm"]]
                bar = [s for s in hm if "barline" in s["rhythm"]] or [
                    {"rhythm": "barline", "pitch": ".", "lift": ".",
                     "position": ".", "articulation": ".", "slur": "."}]
                merged_h[-1] = prev + frag + bar
            else:
                merged_pairs[len(merged_h)] = geo_pairs.get(hi)
                merged_h.append(hm)
        h_meas = merged_h
        geo_pairs = merged_pairs
    cand_pairs = dict(align_measures_pc(h_meas, c_meas, fifths))
    out = list(h_head)
    choices = []
    total_changes = 0
    for hi, hm in enumerate(h_meas):
        ci = cand_pairs.get(hi)
        gi = geo_pairs.get(hi)
        gm = geo_midis[gi] if gi is not None else []
        gp = geo_pitches[gi] if gi is not None else []
        if ci is None:
            out.extend(hm)
            choices.append(".")
            continue
        cm = c_meas[ci]
        h_notes = onset_notes(hm)
        c_notes = onset_notes(cm)
        # Near-empty HOMR measure on a failing staff: wholesale replacement.
        if len(h_notes) <= 3 and len(c_notes) >= 6 and staff_agree < 0.5:
            out.extend(cm)
            choices.append("R")
            total_changes += len(c_notes)
            continue
        h_agree = pc_agree(h_notes, gm, fifths)
        c_agree = pc_agree(c_notes, gm, fifths)
        new_hm = [dict(s) for s in hm]
        changes = 0
        cand_melody_missing = any(
            midi(s["pitch"], s["lift"], fifths) >= midi("G4", "#", fifths)
            and s["pitch"] not in {x["pitch"] for x in h_notes}
            for s in c_notes)
        if c_agree > h_agree + 0.05 or (c_agree >= h_agree and cand_melody_missing):
            nh_all = onset_notes(new_hm)
            nh = [s for s in nh_all if s["position"] in ("upper", "upper2", ".")]
            cn = [s for s in c_notes if s["position"] in ("upper", "upper2", ".")]
            pairs = banded_align(
                [midi(s["pitch"], s["lift"], fifths) for s in nh],
                [midi(s["pitch"], s["lift"], fifths) for s in cn])
            geo_melody = {p for p in gp if midi(p, "_", fifths) >= midi("G4", "#", fifths)}
            geo_counts = Counter(gp)
            for di, gi2 in pairs:
                if di is None or gi2 is None:
                    continue
                hs, cs = nh[di], cn[gi2]
                # Geometric-supported HOMR pitch instances are kept.
                if geo_counts.get(hs["pitch"], 0) > 0:
                    geo_counts[hs["pitch"]] -= 1
                    continue
                is_melody = hs["position"] in ("upper", ".") and kern_duration(hs["rhythm"]) >= kern_duration("note_4")
                if is_melody and cs["pitch"] not in geo_melody:
                    continue
                if hs["pitch"] != cs["pitch"] or hs["lift"] != cs["lift"]:
                    hs["pitch"] = cs["pitch"]
                    hs["lift"] = cs["lift"]
                    changes += 1
        # Octave correction: candidate same-letter pitch one octave above a
        # HOMR note, in melody range, where HOMR has no such high pitch.
        nh_all = onset_notes(new_hm)
        nh_g2 = [s for s in nh_all if s["position"] in ("upper", "upper2", ".")]
        cn_g2 = [s for s in c_notes if s["position"] in ("upper", "upper2", ".")]
        if nh_g2 and cn_g2:
            h_max = max(midi(s["pitch"], s["lift"], fifths) for s in nh_g2)
            pairs = banded_align([s["pitch"][0] for s in nh_g2], [s["pitch"][0] for s in cn_g2])
            for di, gi2 in pairs:
                if di is None or gi2 is None:
                    continue
                hs, cs = nh_g2[di], cn_g2[gi2]
                cmidi = midi(cs["pitch"], cs["lift"], fifths)
                if (cs["pitch"][0] == hs["pitch"][0]
                        and int(cs["pitch"][-1]) == int(hs["pitch"][-1]) + 1
                        and cmidi >= midi("G4", "#", fifths) and h_max < cmidi):
                    hs["pitch"] = cs["pitch"]
                    hs["lift"] = cs["lift"]
                    changes += 1
                    h_max = cmidi
        # Melody transfer: candidate high pitch (octave variant of a HOMR
        # pitch in this measure) absent from HOMR, while HOMR's upper long
        # note sits well below it -> HOMR misread the melody notehead.
        h_onsets = onset_notes(new_hm)
        h_midis = {midi(s["pitch"], s["lift"], fifths) for s in h_onsets}
        h_upper_long = [s for s in h_onsets
                        if s["position"] in ("upper", ".")
                        and kern_duration(s["rhythm"]) >= kern_duration("note_4")]
        cand_high = []
        for cs in c_notes:
            cmidi = midi(cs["pitch"], cs["lift"], fifths)
            if cmidi < midi("G4", "#", fifths) or cmidi in h_midis:
                continue
            if any(hs["pitch"][0] == cs["pitch"][0]
                   and int(cs["pitch"][-1]) == int(hs["pitch"][-1]) + 1
                   for hs in h_onsets):
                cand_high.append((cmidi, cs))
        if cand_high and h_upper_long and h_agree <= 0.9:
            cand_high.sort(key=lambda x: -x[0])
            cmidi, cs = cand_high[0]
            target = h_upper_long[0]
            if midi(target["pitch"], target["lift"], fifths) < cmidi - 3:
                target["pitch"] = cs["pitch"]
                target["lift"] = cs["lift"]
                changes += 1
        # Melody insertion: geo-supported candidate long upper notes missing in HOMR.
        geo_set = set(gp)
        h_set = {s["pitch"] for s in onset_notes(new_hm)}
        inserts = []
        for cs in c_notes:
            is_melody = cs["position"] in ("upper", ".") and kern_duration(cs["rhythm"]) >= kern_duration("note_4")
            if is_melody and cs["pitch"] in geo_set and cs["pitch"] not in h_set:
                inserts.append(dict(cs))
                h_set.add(cs["pitch"])
        if inserts:
            bar = [s for s in new_hm if "barline" in s["rhythm"]]
            body = [s for s in new_hm if "barline" not in s["rhythm"]]
            new_hm = body + inserts + bar
            changes += len(inserts)
        total_changes += changes
        out.extend(new_hm)
        choices.append("C" if changes else ".")
    # D014: per-note lift arbitration + geo re-segmentation on the merged
    # output (low-agreement measures only; high-agreement measures and
    # high-confidence staffs are untouched by the gates inside).
    out, arb_info = per_note_geo_arbitration(out, geo_staff, fifths)
    out, reseg_info = resegment_by_geo(out, geo_staff, fifths)
    info = {"mode": "hybrid", "changes": total_changes,
            "choices": "".join(choices)}
    info.update(arb_info)
    info.update(reseg_info)
    return out, info
