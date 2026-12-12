#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HOMR-compatible wrapper with sparse-system decoder head (D012, 2026-12-12).

Drop-in replacement for the `homr` CLI:
  homr_sparse_wrapper.py --no-title <image>
Writes <image>.musicxml next to the input (same contract as the homr CLI).

Pipeline mirrors homr.main.process_image (staff detection replicated to
retain barline boxes for geometric pitch arbitration), but per staff the
HOMR transformer output is corrected by a sparse decoder head trained only
on self-made synthetic data over the frozen HOMR encoder, arbitrated by
geometric notehead pitches from HOMR's own segnet detection. Staffs whose
HOMR output already agrees with geometric pitches (>= 0.85) are left
untouched. Any head/hybrid failure falls back to plain HOMR output for
that staff; missing head models fall back to HOMR only. HOMR runs in this
separate subprocess exactly as with the stock CLI (AGPL separation kept:
the product does not import homr code).

Env: HOMR_SPARSE_MEMKV / HOMR_SPARSE_STEP (ONNX paths, default next to
     this script), HOMR_SPARSE_MODE=hybrid|homr (default hybrid).
"""
import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sparse_hybrid as sh  # noqa: E402

from homr.bounding_boxes import create_rotated_bounding_boxes  # noqa: E402
from homr.bar_line_detection import detect_bar_lines  # noqa: E402
from homr.brace_dot_detection import (  # noqa: E402
    find_braces_brackets_and_grand_staff_lines,
    prepare_brace_dot_image,
)
from homr.main import (  # noqa: E402
    ProcessingConfig,
    load_and_preprocess_predictions,
    predict_symbols,
)
from homr.model import Note  # noqa: E402
from homr.music_xml_generator import XmlGeneratorArguments, generate_xml  # noqa: E402
from homr.note_detection import add_notes_to_staffs, combine_noteheads_with_stems  # noqa: E402
from homr.point_mapping import identity  # noqa: E402
from homr.simple_logging import eprint  # noqa: E402
from homr.staff_detection import (  # noqa: E402
    break_wide_fragments,
    detect_staff,
    estimate_unit_size_from_clefs,
)
from homr.staff_parsing import (  # noqa: E402
    _assign_parts,
    _clean_up_voice,
    _get_symbol_center,
    _measure_rests_like,
    prepare_staff_image,
)
from homr.staff_regions import StaffRegions  # noqa: E402
from homr.system_repair import _layout, repair_systems  # noqa: E402
from homr.transformer.configs import Config  # noqa: E402
from homr.transformer.staff2score import Staff2Score, _transform  # noqa: E402
from homr.transformer.vocabulary import EncodedSymbol, is_upper_or_has_no_position  # noqa: E402

VOCAB = sh.VOCAB
INV = sh.INV
INPUT_BRANCHES = ["rhythm", "pitch", "lift", "articulation", "slur"]
BOS = {"rhythm": 1, "pitch": 0, "lift": 0, "articulation": 0, "slur": 0}
EOS_RHYTHM = 2
LETTERS = "CDEFGAB"
SKIP_AGREEMENT = 0.85
RHYTHM_ITEMS = sorted(INV["rhythm"].items())


def sym_to_dict(s: EncodedSymbol) -> dict:
    return {
        "rhythm": s.rhythm,
        "pitch": s.pitch,
        "lift": s.lift,
        "position": s.position,
        "articulation": s.articulation,
        "slur": s.slur,
    }


def dict_to_sym(d: dict) -> EncodedSymbol:
    return EncodedSymbol(
        rhythm=d["rhythm"],
        pitch=d["pitch"],
        lift=d["lift"],
        articulation=d["articulation"],
        slur=d["slur"],
        position=d["position"],
    )


class HeadDecoder:
    """KV-cached incremental ONNX decode (head_memkv.onnx + head_step.onnx)."""

    def __init__(self, memkv_path: str, step_path: str, n_layer: int = 4):
        import onnxruntime as ort

        self.memkv = ort.InferenceSession(memkv_path, providers=["CPUExecutionProvider"])
        self.step_sess = ort.InferenceSession(step_path, providers=["CPUExecutionProvider"])
        self.n_layer = n_layer

    def decode(self, context: np.ndarray, max_len: int = 320) -> list[dict]:
        ctx = context.astype(np.float32)
        mem_outs = self.memkv.run(None, {"context": ctx})
        H, d = 8, 64
        self_kv = [np.zeros((1, H, 0, d), dtype=np.float32)
                   for _ in range(2 * self.n_layer)]
        cur = dict(BOS)
        symbols: list[dict] = []
        state = sh.DecodeState()
        branches = ["rhythm", "pitch", "lift", "position", "articulation", "slur"]
        for t in range(max_len):
            feeds = {
                "rhythms": np.array([cur["rhythm"]], dtype=np.int64),
                "pitchs": np.array([cur["pitch"]], dtype=np.int64),
                "lifts": np.array([cur["lift"]], dtype=np.int64),
                "articulations": np.array([cur["articulation"]], dtype=np.int64),
                "slurs": np.array([cur["slur"]], dtype=np.int64),
                "pos": np.array([t], dtype=np.int64),
            }
            for i in range(self.n_layer):
                feeds[f"mem_k{i}"] = mem_outs[2 * i]
                feeds[f"mem_v{i}"] = mem_outs[2 * i + 1]
                feeds[f"self_k{i}"] = self_kv[2 * i]
                feeds[f"self_v{i}"] = self_kv[2 * i + 1]
            outs = self.step_sess.run(None, feeds)
            self_kv = list(outs[6:])
            logits = outs[0][0].astype(np.float64).copy()
            allowed = [i for i, n in RHYTHM_ITEMS if state.rhythm_allowed(n)]
            maskv = np.full_like(logits, -1e9)
            maskv[allowed] = 0
            step = {"rhythm": int((logits + maskv).argmax())}
            if step["rhythm"] == EOS_RHYTHM:
                break
            rhythm_name = INV["rhythm"][step["rhythm"]]
            for i, b in enumerate(branches):
                if b == "rhythm":
                    continue
                logits = outs[i][0].astype(np.float64).copy()
                allowed = sh.branch_allowed(b, rhythm_name)
                if allowed is not None:
                    maskv = np.full_like(logits, -1e9)
                    maskv[allowed] = 0
                    logits = logits + maskv
                step[b] = int(logits.argmax())
            state.update(rhythm_name, INV["position"][step["position"]])
            symbols.append({
                "rhythm": rhythm_name,
                "pitch": INV["pitch"][step["pitch"]],
                "lift": INV["lift"][step["lift"]],
                "position": INV["position"][step["position"]],
                "articulation": INV["articulation"][step["articulation"]],
                "slur": INV["slur"][step["slur"]],
            })
            for b in INPUT_BRANCHES:
                cur[b] = step[b]
        return symbols


# ---------------------------------------------------------------------------
# Detection (replicates homr.main.detect_staffs_in_image, retaining barlines)
# ---------------------------------------------------------------------------

def detect_with_barlines(image_path: str, cfg: ProcessingConfig):
    predictions, debug, to_input_image = load_and_preprocess_predictions(
        image_path, cfg.enable_debug, cfg.enable_cache, cfg.segnet_use_gpu
    )
    symbols = predict_symbols(debug, predictions)
    symbols.staff_fragments = break_wide_fragments(symbols.staff_fragments)
    noteheads_with_stems = combine_noteheads_with_stems(symbols.noteheads, symbols.stems_rest)
    if len(noteheads_with_stems) > 0:
        average_note_head_height = float(
            np.median([notehead.notehead.size[1] for notehead in noteheads_with_stems])
        )
    else:
        unit_size = estimate_unit_size_from_clefs(symbols.staff_fragments, symbols.clefs_keys)
        if unit_size is None:
            raise Exception("No noteheads or clefs found")
        average_note_head_height = unit_size
    all_noteheads = [notehead.notehead for notehead in noteheads_with_stems]
    all_stems = [note.stem for note in noteheads_with_stems if note.stem is not None]
    bar_lines_or_rests = [
        line
        for line in symbols.bar_lines
        if not line.is_overlapping_with_any(all_noteheads)
        and not line.is_overlapping_with_any(all_stems)
    ]
    bar_line_boxes = detect_bar_lines(bar_lines_or_rests, average_note_head_height)
    staffs = detect_staff(
        debug,
        predictions.staff,
        symbols.staff_fragments,
        symbols.clefs_keys,
        bar_line_boxes,
        predictions.symbols,
    )
    if len(staffs) == 0:
        raise Exception("No staffs found")
    brace_dot_img = prepare_brace_dot_image(predictions.symbols, predictions.staff)
    brace_dot = create_rotated_bounding_boxes(brace_dot_img, skip_merging=True, max_size=(100, -1))
    add_notes_to_staffs(staffs, noteheads_with_stems, predictions.symbols, predictions.notehead)
    multi_staffs = find_braces_brackets_and_grand_staff_lines(debug, staffs, brace_dot)
    return multi_staffs, predictions.preprocessed, debug, to_input_image, bar_line_boxes


def _pitch_from_grid(staff, cx, cy):
    p = min(staff.grid, key=lambda p: abs(p.x - cx))
    ys = [float(v) for v in p.y]
    if len(ys) == 10:
        mid = (ys[4] + ys[5]) / 2
        if cy < mid:
            group, base, clef = ys[:5], 30, "G2"
        else:
            group, base, clef = ys[5:], 16, "F4"
    else:
        group, base, clef = ys, 30, "G2"
    spacing = float(np.median(np.diff(group)))
    steps = round((group[-1] - cy) / (spacing / 2))
    d = base + steps
    return f"{LETTERS[d % 7]}{d // 7}", clef


def _staff_y_range(staff, x):
    p = min(staff.grid, key=lambda p: abs(p.x - x))
    ys = [float(v) for v in p.y]
    return min(ys), max(ys)


def geo_staff_for(staff, bar_line_boxes) -> dict:
    """Geometric notehead pitches + barline measure segmentation for a staff."""
    notes = []
    for s in staff.symbols:
        if not isinstance(s, Note):
            continue
        cx, cy = float(s.center[0]), float(s.center[1])
        pitch, clef = _pitch_from_grid(staff, cx, cy)
        notes.append({"pitch": pitch, "x": cx, "y": cy, "clef": clef})
    notes.sort(key=lambda n: n["x"])
    dedup = []
    for n in notes:
        if dedup and abs(n["x"] - dedup[-1]["x"]) < 4 and n["pitch"] == dedup[-1]["pitch"] and n["clef"] == dedup[-1]["clef"]:
            continue
        dedup.append(n)
    notes = dedup
    bars = []
    for b in bar_line_boxes:
        bx, by = float(b.center[0]), float(b.center[1])
        if bx < staff.min_x - 5 or bx > staff.max_x + 5:
            continue
        y0, y1 = _staff_y_range(staff, bx)
        bh = float(b.size[1]) if len(b.size) > 1 else 0
        top, bot = by - bh / 2, by + bh / 2
        if bot < y0 - 2 or top > y1 + 2:
            continue
        bars.append(bx)
    bars = sorted(set(round(x) for x in bars))
    merged = []
    for x in bars:
        if merged and x - merged[-1] < 12:
            continue
        merged.append(x)
    bars = merged
    measures = []
    bounds = [float("-inf")] + bars + [float("inf")]
    for i in range(len(bounds) - 1):
        seg = [n for n in notes if bounds[i] <= n["x"] < bounds[i + 1]]
        measures.append(seg)
    while measures and not measures[0]:
        measures.pop(0)
    while measures and not measures[-1]:
        measures.pop()
    return {"is_grandstaff": bool(staff.is_grandstaff),
            "barlines": bars, "measures": measures, "notes": notes}


# ---------------------------------------------------------------------------
# Staff parsing with hybrid correction
# ---------------------------------------------------------------------------

def parse_staff_image_hybrid(debug, index, staff, image, regions, config,
                             model: Staff2Score, head: HeadDecoder | None,
                             geo_staff, is_last_staff,
                             page_to_input_image=identity):
    staff_image, transformed_staff, staff_to_page = prepare_staff_image(
        debug, index, staff, image, regions
    )
    # Run the HOMR encoder once and share its context between the HOMR
    # decoder and the sparse head (same computation as parse_staff_tromr).
    x = _transform(image=staff_image)
    context = model.encoder.generate(x)
    context_dtype = np.float16 if model.decoder.fp16 else np.float32
    dec_context = context.astype(context_dtype) if context.dtype != context_dtype else context
    homr_symbols = model.decoder.generate(
        np.array([[config.bos_token]]),
        np.array([[config.nonote_token]]),
        seq_len=config.max_seq_len,
        eos_token=config.eos_token,
        context=dec_context,
    )
    if not staff.is_grandstaff:
        homr_symbols = [r for r in homr_symbols if is_upper_or_has_no_position(r.position)]
    result = homr_symbols
    homr_dicts = [sym_to_dict(s) for s in homr_symbols]
    agree = None
    if head is not None and geo_staff is not None:
        try:
            agree = sh.staff_geo_agreement(homr_dicts, geo_staff)
            if agree < SKIP_AGREEMENT:
                head_dicts = head.decode(context.astype(np.float32))
                if not staff.is_grandstaff:
                    head_dicts = [d for d in head_dicts
                                  if is_upper_or_has_no_position(d["position"])]
                corrected, info = sh.hybrid_staff(
                    homr_dicts, head_dicts, geo_staff,
                    is_last_staff=is_last_staff)
                result = [dict_to_sym(d) for d in corrected]
                eprint(f"staff {index}: sparse hybrid agree={agree:.3f} {info}")
            else:
                eprint(f"staff {index}: HOMR kept (geo agreement {agree:.3f})")
        except Exception as exc:  # noqa: BLE001 - fall back to HOMR honestly
            eprint(f"staff {index}: sparse hybrid failed ({exc!r}); using HOMR output")
            result = homr_symbols
    for symbol in result:
        center = _get_symbol_center(symbol)
        if center is not None:
            symbol.image_coordinates = page_to_input_image(staff_to_page(center))
    record = {"homr": homr_dicts, "geo": geo_staff, "agree": agree}
    return result, record


def parse_staffs_hybrid(debug, staffs, image, config, model, head,
                        geo_by_id, last_staff_id,
                        selected_staff=-1, page_to_input_image=identity):
    parts = [tuple(range(len(row.staffs))) for row in staffs]
    if len({len(staff.staffs) for staff in staffs}) > 1:
        assigned = _assign_parts(staffs)
        if assigned is None:
            eprint("The layout changes on the page, reading every staff on its own")
            staffs = [single for staff in staffs for single in staff.break_apart()]
            parts = [(0,)] * len(staffs)
        else:
            parts = assigned
    number_of_voices = max(len(staff.staffs) for staff in staffs)
    layout = next(_layout(row) for row in staffs if len(row.staffs) == number_of_voices)
    i = 0
    results: dict[tuple[int, int], list[EncodedSymbol]] = {}
    records: dict[tuple[int, int], dict] = {}
    regions = StaffRegions(staffs)
    for voice in range(number_of_voices):
        for staff_index, row in enumerate(staffs):
            if voice not in parts[staff_index]:
                continue
            if selected_staff >= 0 and staff_index != selected_staff:
                i += 1
                continue
            staff = row.staffs[parts[staff_index].index(voice)]
            result_staff, record = parse_staff_image_hybrid(
                debug, i, staff, image, regions, config, model, head,
                geo_by_id.get(id(staff)), id(staff) == last_staff_id,
                page_to_input_image,
            )
            i += 1
            if len(result_staff) == 0:
                continue
            results[(staff_index, voice)] = result_staff
            records[(staff_index, voice)] = record
    # D014 post-pass: geo-led reconstruction for near-empty failing staffs
    # (HOMR ~empty, head unreliable, geometry holds the notes). Page fifths
    # comes from the most reliable (highest-agreement) staff: near-empty
    # fragments misread the key signature (Ellie p2: 0/1 sharps vs the
    # true 2 sharps on the healthy staff).
    if records:
        pfifths = sh.page_fifths([(sh.fifths_of(r["homr"]), r["agree"])
                                  for r in records.values()])
        for key, record in records.items():
            homr_dicts = record["homr"]
            geo = record["geo"]
            agree = record["agree"]
            if agree is None or geo is None or "error" in (geo or {}):
                continue
            if len(sh.onset_notes(homr_dicts)) > 3 or agree >= 0.5:
                continue
            if len(geo.get("notes", [])) < 4:
                continue
            h_head, _ = sh.split_measures(homr_dicts)
            rebuilt = h_head + sh.geo_reconstruct(geo, pfifths)
            results[key] = [dict_to_sym(d) for d in rebuilt]
            eprint(f"staff {key}: geo reconstruction (agree={agree:.3f}, fifths={pfifths})")
    voices = []
    for voice in range(number_of_voices):
        result_for_voice = []
        for staff_index, slots in enumerate(parts):
            symbols = results.get((staff_index, voice))
            shown = [results[(staff_index, v)] for v in slots if (staff_index, v) in results]
            if voice not in slots and len(shown) > 0:
                symbols = _measure_rests_like(shown[0], layout[voice])
            if symbols is None:
                continue
            result_for_voice.extend(symbols)
            result_for_voice.append(EncodedSymbol("newline"))
        voices.append(_clean_up_voice(result_for_voice))
    return voices


def process_image(image_path: str, head: HeadDecoder | None) -> str:
    cfg = ProcessingConfig(
        enable_debug=False,
        enable_cache=False,
        write_staff_positions=False,
        read_staff_positions=False,
        selected_staff=-1,
        transformer_use_gpu=False,
        segnet_use_gpu=False,
        coreml_encoder=False,
        title_detection=False,
    )
    multi_staffs, image, debug, to_input, bar_line_boxes = detect_with_barlines(
        image_path, cfg
    )
    multi_staffs = repair_systems(debug, multi_staffs)
    # D014: reading order for split system fragments (e.g. Ellie p2's top
    # system was detected as the right Coda fragment before the left
    # m46-47 fragment, so the scorer saw m48/m49 before m46/m47).
    descriptors = []
    for row in multi_staffs:
        ys = [(st.min_y, st.max_y) for st in row.staffs]
        xs = [st.min_x for st in row.staffs]
        descriptors.append((min(y[0] for y in ys), max(y[1] for y in ys), min(xs)))
    order = sh.sort_row_order(descriptors)
    if order != list(range(len(multi_staffs))):
        multi_staffs = [multi_staffs[i] for i in order]
        eprint(f"staff rows reordered for reading order: {order}")
    geo_by_id = {}
    flat = [st for row in multi_staffs for st in row.staffs]
    for st in flat:
        try:
            geo_by_id[id(st)] = geo_staff_for(st, bar_line_boxes)
        except Exception as exc:  # noqa: BLE001
            eprint(f"geo extraction failed for a staff ({exc!r}); HOMR only there")
    last_staff_id = id(flat[-1]) if flat else None
    tcfg = Config()
    tcfg.use_gpu_inference = False
    model = Staff2Score(tcfg)
    result_staffs = parse_staffs_hybrid(
        debug, multi_staffs, image, tcfg, model, head,
        geo_by_id, last_staff_id,
        page_to_input_image=to_input,
    )
    xml = generate_xml(XmlGeneratorArguments(), result_staffs, "")
    xml_file = str(Path(image_path).with_suffix(".musicxml"))
    ET.ElementTree(xml).write(xml_file, encoding="unicode", xml_declaration=True)
    return xml_file


def main() -> int:
    ap = argparse.ArgumentParser(prog="homr-sparse")
    ap.add_argument("--no-title", action="store_true",
                    help="disable title detection (accepted for homr CLI compatibility)")
    ap.add_argument("image", nargs="+")
    args = ap.parse_args()

    mode = os.environ.get("HOMR_SPARSE_MODE", "hybrid")
    head = None
    if mode != "homr":
        memkv_path = os.environ.get("HOMR_SPARSE_MEMKV", str(HERE / "head_memkv.onnx"))
        step_path = os.environ.get("HOMR_SPARSE_STEP", str(HERE / "head_step.onnx"))
        if Path(memkv_path).exists() and Path(step_path).exists():
            head = HeadDecoder(memkv_path, step_path)
        else:
            eprint("sparse head models not found; falling back to HOMR only")
    t0 = time.time()
    for img in args.image:
        out = process_image(img, head)
        eprint(f"Result was written to {out} ({time.time() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
