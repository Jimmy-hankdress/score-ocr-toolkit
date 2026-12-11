"""版面分析：OCR 行 → 和弦／簡譜／歌詞分類 → 小節（規劃書 8.1 第三階段）。

分類規則：
* 簡譜行：以 0-7、升降記號、八度點、延長線與小節線為主。
* 和弦行：token 幾乎都符合和弦文法（C、Am7、F#m、G/B…）。
* 歌詞行：其餘含中文或拉丁字母的行。
分組：依垂直順序把「和弦 → 簡譜 → 歌詞」視為一組譜行；缺任一列仍可成立。
"""
from __future__ import annotations

import re

from ..models import ScoreBeat, ScoreMeasure, split_lyrics
from .engine import CHORD_TOKEN, CJK, OcrLine

NOTE_CLEAN = re.compile(r"[^0-7#b'’,._|\-\s\u2014\u2013]")
# OCR 常把相鄰數字黏成一團（1235），因此以 token 正則掃描而非只靠空白切分
NOTE_TOKEN_SCAN = re.compile(r"[#b]*[0-7]['’,]*_*\.*|[-\u2014\u2013]|\|")
META_LINE = re.compile(r"(1\s*=\s*[A-G])|(\d\s*/\s*\d)|([♩J]\s*=\s*\d)|(=\s*\d{2,3})")
META_KEY = re.compile(r"1\s*=\s*([A-G][#b]?)")
META_TIME = re.compile(r"\b(\d{1,2}\s*/\s*\d{1,2})\b")
META_TEMPO = re.compile(r"(?:♩|J)\s*=\s*(\d{2,3})")
LYRICIST = re.compile(r"(?:作詞|作词|詞|填詞)\s*[:：]?\s*([^\s：:]{1,20})")
COMPOSER = re.compile(r"(?:作曲|曲)\s*[:：]?\s*([^\s：:]{1,20})")


def is_meta_line(text: str) -> bool:
    """判斷是否為調號／拍號／速度等標頭行。"""
    return bool(META_LINE.search(text)) and len(text) <= 40


def classify_line(line: OcrLine) -> str:
    text = line.text.strip()
    if not text:
        return "blank"
    tokens = [t for t in re.split(r"\s+", text) if t]
    if not tokens:
        return "blank"
    # 調號／拍號／速度等標頭行不可當成簡譜行，否則會多出假小節
    if is_meta_line(text):
        return "meta"

    digits = len(re.findall(r"[0-7]", text))
    letters = len(re.findall(r"[A-Za-z]", text))
    cjk = len(CJK.findall(text))
    noise = len(NOTE_CLEAN.sub("", text))

    chord_hits = sum(1 for t in tokens if CHORD_TOKEN.match(t.strip("|")))
    if chord_hits >= max(1, len(tokens) * 0.6) and cjk == 0 and digits <= letters:
        return "chord"
    if digits >= 2 and cjk == 0 and digits >= letters and noise >= len(text) * 0.5:
        return "note"
    if cjk or letters:
        return "lyric"
    return "other"


def extract_metadata(lines: list[OcrLine]) -> dict:
    """從前幾行抓歌名、作詞、作曲、調號、拍號、速度。"""
    meta: dict = {}
    head = lines[: min(8, len(lines))]
    # 調號優先序：頁首「1=X」為演奏調；「原調1=X／Capo」是原調資訊，
    # 不可覆蓋演奏調（Last Dance 譜面同時有 1=G 與原調1=A Capo=2，
    # 且兩者可能被 OCR 併入同一行）。逐一檢查每個 1=X 命中，
    # 跳過緊鄰「原調/原调」前綴者；OCR 把 G 誤讀為 6 時以 1=6→G 補救。
    key_candidates: list[tuple[bool, str]] = []  # (is_original_key, key)
    for line in lines:
        text = line.text.strip()
        for m in re.finditer(r"1\s*=\s*([A-G][#b]?|6\b)", text):
            prefix = text[max(0, m.start() - 8) : m.start()].replace(" ", "")
            is_original = "原調" in prefix or "原调" in prefix
            key_candidates.append((is_original, "G" if m.group(1) == "6" else m.group(1)))
    for is_original, key in key_candidates:
        if not is_original:
            meta["key"] = key
            break
    if "key" not in meta and key_candidates:
        meta["key"] = key_candidates[0][1]
    for line in head:
        text = line.text.strip()
        if (m := META_TIME.search(text)) and "timeSignature" not in meta:
            meta["timeSignature"] = m.group(1).replace(" ", "")
        if (m := META_TEMPO.search(text)) and "tempo" not in meta:
            meta["tempo"] = int(m.group(1))
        if (m := LYRICIST.search(text)) and "lyricist" not in meta:
            meta["lyricist"] = m.group(1)
        if (m := COMPOSER.search(text)) and "composer" not in meta:
            meta["composer"] = m.group(1)
    for line in head:
        text = line.text.strip()
        if (
            "title" not in meta
            and classify_line(line) == "lyric"
            and 1 <= len(text) <= 30
            and not LYRICIST.search(text)
            and not COMPOSER.search(text)
            and not META_KEY.search(text)
            and _plausible_title(text)
            and (CJK.search(text) or line.confidence >= 0.50)
        ):
            meta["title"] = text
            break
    return meta


def _plausible_title(text: str) -> bool:
    """標題必須看起來像標題，不能是 OCR 雜訊。

    未安裝中文語言包時，漢字標題會被英文模型讀成類似
    `A¥ JRL HSU BE aoe EY` 的一堆碎片。這種字串寫進標題比空白更糟，
    因此寧可留空（上層會回退用檔名）。
    """
    if CJK.search(text):
        return True
    words = text.split()
    if len(words) >= 3 and sum(1 for w in words if len(w) <= 2) >= len(words) * 0.5:
        return False  # 一堆一到兩字碎片 → 雜訊
    letters = [c for c in text if c.isalnum()]
    if not letters:
        return False
    # 全大寫碎片混在正常字詞裡（例如 `SEW YE Pag AIT`）→ 雜訊。
    caps = [w for w in words if len(w) >= 2 and w.isupper()]
    if caps and not text.isupper() and len(caps) >= max(1, len(words) * 0.34):
        return False
    odd = sum(1 for c in text if not (c.isalnum() or c.isspace() or c in "-'’.,()、（）"))
    return odd <= len(text) * 0.15


def _clean_note_text(text: str) -> str:
    """正規化 OCR 常見誤判字元，並把黏在一起的數字拆成獨立 token。"""
    text = text.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    text = NOTE_CLEAN.sub(" ", text)
    tokens: list[str] = []
    for raw in re.split(r"\s+", text.strip()):
        if not raw:
            continue
        found = NOTE_TOKEN_SCAN.findall(raw)
        tokens.extend(found if found else [])
    return " ".join(tokens).strip()


def _is_bar_only(line: OcrLine) -> bool:
    """判斷是否為「純小節線」行：token 過半是 |"""
    tokens = [t for t in re.split(r"\s+", line.text.strip()) if t]
    if not tokens:
        return False
    bar_count = sum(1 for t in tokens if t == "|")
    return bar_count >= len(tokens) * 0.5


def group_lines(lines: list[OcrLine]) -> list[dict]:
    """把 OCR 行組成譜行 (chord/note/lyric) 三元組。"""
    # 先合併「純小節線」行到相鄰的 note 行：把 | 併入上方或下方的 note text
    merged: list[OcrLine] = []
    for line in lines:
        if _is_bar_only(line):
            if merged and classify_line(merged[-1]) == "note":
                merged[-1] = OcrLine(
                    text=(merged[-1].text + " " + line.text).strip(),
                    confidence=max(merged[-1].confidence, line.confidence),
                    top=merged[-1].top,
                    left=merged[-1].left,
                    height=merged[-1].height,
                )
            elif merged:
                # 暫存到下一行 note 會處理
                merged.append(line)
            else:
                merged.append(line)
        else:
            merged.append(line)

    # 同一譜行內的重複音符列去重：歌詞列/TAB 殘片常在真數字列下方
    # 30px 內產出假音符列；垂直距離 <45px 的兩條音符列只保留信心高者。
    deduped: list[OcrLine] = []
    for line in merged:
        if classify_line(line) == "note":
            dup_idx = None
            for idx, kept in enumerate(deduped):
                if classify_line(kept) == "note" and abs(kept.top - line.top) < 45:
                    dup_idx = idx
                    break
            if dup_idx is not None:
                if line.confidence > deduped[dup_idx].confidence:
                    deduped[dup_idx] = line
                continue
        deduped.append(line)
    merged = deduped

    tagged = [(classify_line(l), l) for l in merged]
    groups: list[dict] = []
    i = 0
    while i < len(tagged):
        kind, line = tagged[i]
        if kind != "note":
            i += 1
            continue
        # 跳過低信心垃圾音符行，避免產生空白／雜訊小節
        if line.confidence < 0.20:
            i += 1
            continue
        # 未辨識字形不少於已辨識數字者多為 TAB 殘片/譜線碎片列，跳過
        # （真實譜行即使讀得差，? 占比也遠低於數字數）
        _ndig = len(re.findall(r"[0-7]", line.text))
        _nq = line.text.count("?")
        if _nq >= max(3, _ndig):
            i += 1
            continue
        # ? 占比 ≥35% 的列多為和弦圖/TAB 殘片（《十年》p3 實測
        # 「6 6 0 4 ? | ? ? 6 6 ?」產生假小節）；真譜行 ? 占比低。
        if _nq >= 3 and _nq >= 0.35 * max(1, _ndig):
            i += 1
            continue
        # 小節線密度異常（線數接近數字數）且含 ? 者為譜線碎片列
        # （《十年》p3「0 | 0 | | 6 | 0 | ? 4 0 6 4 ?」實測）；
        # 真譜行小節線數約為數字數的 1/8–1/2。
        _nbar = line.text.count("|")
        if _nq >= 2 and _nbar >= 5 and _nbar >= 0.8 * max(1, _ndig):
            i += 1
            continue
        # 無小節線且數字太少的行多為 TAB/和弦方格殘片，不生成小節
        if "|" not in line.text and len(re.findall(r"[0-7]", line.text)) < 4:
            i += 1
            continue
        chord = None
        if i > 0 and tagged[i - 1][0] == "chord":
            chord = tagged[i - 1][1]
        lyric = None
        if i + 1 < len(tagged) and tagged[i + 1][0] == "lyric":
            lyric = tagged[i + 1][1]
        groups.append({"chord": chord, "note": line, "lyric": lyric})
        i += 2 if lyric else 1
    return groups


def beats_target_from_lines(lines: list[OcrLine]) -> float:
    """由標頭拍號推導每小節拍數（四分音符為單位）；無拍號時預設 4。

    階段三實測：拍數寫死 4 會把 2/4 譜的小節兩兩合併、3/4 與 6/8
    切分偏離。6/8 → 3.0（6 個八分＝3 個四分）。
    """
    ts = extract_metadata(lines).get("timeSignature", "")
    m = re.match(r"(\d{1,2})/(\d{1,2})", ts or "")
    if m:
        beats, beat_type = int(m.group(1)), int(m.group(2))
        if 1 <= beats <= 12 and beat_type in (2, 4, 8, 16):
            return max(1.0, min(6.0, beats * 4.0 / beat_type))
    return 4.0


def group_to_measures(group: dict, page: int, beats_per_measure: float = 4.0) -> list[ScoreMeasure]:
    note_line: OcrLine = group["note"]
    note_text = _clean_note_text(note_line.text)
    if not note_text:
        return []
    chord_line: OcrLine | None = group.get("chord")
    lyric_line: OcrLine | None = group.get("lyric")

    note_cells = _split_cells(
        note_text, beats_per_measure=beats_per_measure, weak_bars=note_line.weak_bars
    )
    lyric_cells = _split_lyric_cells(lyric_line.text if lyric_line else "", len(note_cells), note_cells)
    chord_cells = _distribute_chords(chord_line.text if chord_line else "", len(note_cells), beats_per_measure)

    measures: list[ScoreMeasure] = []
    for idx, cell in enumerate(note_cells):
        measure = ScoreMeasure(
            number=idx + 1,
            noteText=cell,
            lyricText=lyric_cells[idx] if idx < len(lyric_cells) else "",
            chordText=chord_cells[idx] if idx < len(chord_cells) else "",
            sourcePage=page,
        )
        confidences = [note_line.confidence]
        if lyric_line and measure.lyricText:
            confidences.append(lyric_line.confidence)
        if chord_line and measure.chordText:
            confidences.append(chord_line.confidence)
        measure.expand_beats(min_confidence=round(min(confidences), 3))
        measures.append(measure)
    return measures


def _distribute_chords(text: str, measure_count: int, beats_per_measure: float = 4.0) -> list[str]:
    """和弦行分配：有小節線就照切；token 數等於小節數則一對一；否則按 4 拍分組。"""
    text = (text or "").strip()
    if not text or measure_count <= 0:
        return []
    if "|" in text:
        cells = [c.strip() for c in text.split("|") if c.strip()]
        if len(cells) == measure_count:
            return cells
    tokens = [t for t in re.split(r"[\s|]+", text) if t]
    if len(tokens) == measure_count:
        return tokens
    return _split_cells(text, beats_per_measure=beats_per_measure)


def _token_beats(token: str) -> float:
    """簡譜 token 拍數：數字 1 拍、每條減時線減半、附點 ×1.5、延音線 +1 拍。"""
    if token in ("-", "—", "–"):
        return 1.0
    m = re.match(r"^[#b]*[0-7]", token)
    if not m:
        return 0.0
    unders = token.count("_")
    beats = 1.0 / (2**unders)
    if token.endswith("."):
        beats *= 1.5
    return beats


def _segment_measures_dp(
    tokens: list[str],
    bar_before: list[bool],
    beats_per_measure: int,
    bar_weak: list[bool] | None = None,
) -> list[str]:
    """拍數約束＋小節線候選的動態規劃聯合切分。

    小節線漏檢造成合併小節、誤檢造成碎片小節，兩者是同一問題的兩面：
    切分點集合選錯。以 DP 在整列 token 序列上聯合最佳化：
    - 小節拍數偏離拍號的懲罰（超拍比欠拍重；列首/列尾小節允許不完整，
      欠拍懲罰打折，對應弱起與跨行小節）；
    - 切在偵測到的小節線處給獎勵，切在無小節線處給懲罰；
    - 碎片小節（≤1 token 且拍數 < 半小節）額外懲罰。
    減時線漏檢會高估拍數，故拍數懲罰權重低於小節線獎勵的總和，
    讓有小節線證據的切分優先；無小節線時退化為純拍數切分。
    """
    n = len(tokens)
    if n == 0:
        return []
    target = float(beats_per_measure)
    # 未辨識 token（?）拍數未知：以八分音符 0.5 估計，避免高估拍數
    # 把正確小節撐爆；其餘無拍數 token 以 1 拍計。
    beats = [(_token_beats(t) or (0.5 if t.startswith("?") else 1.0)) for t in tokens]
    # 拍數校準：減時線系統性過檢（TAB 混排頁的符桿/連音線被誤讀為
    # 減時線）使整列拍數被低估 3–5 倍，合併小節估計拍數反貼近拍號、
    # 切分後兩半皆「欠拍」，DP 寧可合併（《十年》p2 末列 m18+m19
    # 合併段 12 token 估計 2.94 拍實測）。以小節線切分段的拍數中
    # 位數校準：≥3 段且中位拍數 <0.55×拍號時，等比放大拍數使
    # 中位段貼近拍號（上限 3 倍，避免真短小節列被誤放大）。
    _seg_beats: list[float] = []
    _seg_toks: list[int] = []
    _run_b, _run_t = 0.0, 0
    for i in range(n):
        if i > 0 and bar_before[i]:
            _seg_beats.append(_run_b)
            _seg_toks.append(_run_t)
            _run_b, _run_t = 0.0, 0
        _run_b += beats[i]
        _run_t += 1
    _seg_beats.append(_run_b)
    _seg_toks.append(_run_t)
    _solid = sorted(b for b, t in zip(_seg_beats, _seg_toks) if t >= 3)
    # 觸發守衛：僅當存在「token 明顯超長但拍數未滿」的合併段時才
    # 校準（無此段的列拍數估計可信，校準反而碎片化真小節，
    # upload-p2 其他列與 IMG_5699 實測）。
    _has_merged = any(
        t >= 8 and b < target * 0.8 for b, t in zip(_seg_beats, _seg_toks)
    )
    if _has_merged and len(_solid) >= 3:
        _med = _solid[len(_solid) // 2]
        if 0 < _med < target * 0.55:
            _scale = min(3.0, target / _med)
            beats = [b * _scale for b in beats]
    prefix = [0.0]
    for b in beats:
        prefix.append(prefix[-1] + b)
    if prefix[-1] <= 0:
        return [" ".join(tokens)]

    # 典型小節 token 數：有足夠小節線切分時取其 token 數中位數。
    # 減時線漏檢使拍數高估（8 個八分音符被算成 8 拍），單看拍數會把
    # 正確的小節誤拆；token 數先驗可區分「8 token 的真小節」與
    # 「16 token 的合併小節」。
    bar_seg_lens: list[int] = []
    run = 0
    for i in range(n):
        if i > 0 and bar_before[i]:
            bar_seg_lens.append(run)
            run = 0
        run += 1
    bar_seg_lens.append(run)
    # 碎片切分（1–2 token）多為誤檢小節線，不納入典型 token 數估計，
    # 否則中位數被碎片拉低、正確小節反被懲罰。
    solid_lens = [l for l in bar_seg_lens if l >= 3]
    if len(solid_lens) >= 3:
        srt = sorted(solid_lens)
        typical_tokens = float(srt[len(srt) // 2])
    elif len(bar_seg_lens) >= 3:
        srt = sorted(bar_seg_lens)
        typical_tokens = float(srt[len(srt) // 2])
    else:
        typical_tokens = 0.0
    # 誤檢小節線會把 bar 切分中位數拉低（真小節 8 token 被切成 4+5），
    # 與拍數估計（總拍數/拍號）取大者，避免正確小節被 token 先驗懲罰。
    # 但減時線條數誤讀會低估總拍數、灌水 est 典型值，反過來懲罰
    # 真短小節（《十年》p2 實測典型值 8.7 vs 真小節 5 token）；
    # 有足夠 bar 切分證據時，拍數估計僅能把典型值上修 30%。
    est_measures = max(1, round(prefix[-1] / target))
    if len(solid_lens) >= 3:
        typical_tokens = max(
            typical_tokens, min(n / est_measures, typical_tokens * 1.3), 1.0
        )
    else:
        typical_tokens = max(typical_tokens, n / est_measures, 1.0)

    def seg_cost(j: int, i: int) -> float:
        b = prefix[i] - prefix[j]
        if b > target:
            # 超拍不設死區：6 拍合併段與 2+4 拍正確切分的差距
            # 必須由超拍懲罰拉開（《十年》p1 m7/m8 印刷無小節線、
            # 僅能靠拍數切分，實測死區使合併勝出）。
            dev = b - target
            cost = 1.3 * dev + (2.0 * (b - 2 * target) if b > 2 * target else 0.0)
        else:
            dev = max(0.0, abs(b - target) - 0.3 * target)
            cost = 1.0 * dev
            if j == 0 or i == n:
                cost *= 0.7
        # 死區內仍保留微小精確度偏好，避免「4.0 拍」與「4.5 拍」同分
        # 時切分點被浮點誤差決定。
        cost += 0.15 * abs(b - target)
        cost += 0.6 * abs((i - j) - typical_tokens) / typical_tokens
        # 超長小節懲罰：減時線過檢使合併小節的估計拍數恰貼近拍號
        # （《月亮》m6+m7 合併段 8 token 估計 3.75 拍、《十年》p2
        # m18+m19 合併段），拍數證據失效；token 數達典型值 1.6 倍
        # 以上者幾乎必為合併小節，額外懲罰迫使 DP 在小節線處切分。
        if typical_tokens > 0 and (i - j) > typical_tokens * 1.5:
            cost += 3.0 * ((i - j) / typical_tokens - 1.5)
        # 兩端皆有小節線界定的片段：減時線條數誤讀（__ vs _）會使
        # 真小節拍數被低估一半，碎片懲罰須打折，否則 DP 寧可跨
        # 小節線合併（《十年》p2 實測覆蓋率因此腰斬）。
        bar_bounded = (j == 0 or bar_before[j]) and (i == n or bar_before[i])
        # 強小節線界定的短片段（≤2 token）：印刷小節線界定的短
        # 小節（全音符/弱起/第一結尾）是真小節，拍數低估多源於
        # 減時線誤讀，欠拍成本打折，否則 DP 跨線合併（《十年》
        # p3 m2「4」小節實測）。
        strong_bounded = (
            (j == 0 or (bar_before[j] and not (bar_weak and bar_weak[j])))
            and (i == n or (bar_before[i] and not (bar_weak and bar_weak[i])))
        )
        if strong_bounded and i - j <= 2 and b < target * 0.55 and b <= target:
            dev_cost = cost - 0.6 * abs((i - j) - typical_tokens) / typical_tokens
            cost = dev_cost * 0.25 + 0.6 * abs((i - j) - typical_tokens) / typical_tokens
        elif strong_bounded and i - j >= 3 and 1.0 <= b < target * 0.45:
            # 強小節線界定的多 token 短段：減時線過檢使拍數被低估
            # （《月亮》m6「3_ 5__ 0_ 5__」估計 1.5 拍），欠拍成本
            # 打折，否則 DP 跨強小節線合併兩真小節（m6+m7 合併段
            # 估計拍數恰貼近拍號，覆蓋率因此損失）。弱小節線（TAB
            # 符桿欄）不適用，避免碎片化。門檻 0.45×拍號：半小節
            # （2.0 拍）多為滿小節內假小節線切出的半段，拍數證據
            # 應勝出合併（迴歸測試 test_dp_ignores_spurious_bar）。
            dev_cost = cost - 0.6 * abs((i - j) - typical_tokens) / typical_tokens
            cost = dev_cost * 0.3 + 0.6 * abs((i - j) - typical_tokens) / typical_tokens
        elif bar_bounded and i - j <= 3 and 1.0 <= b < target * 0.55:
            # 弱小節線界定的短段（TAB 對齊真短小節，如《十年》p2
            # m3「4」）：拍數低估同樣多源於減時線誤讀，欠拍成本
            # 打折，否則 DP 把短段併入前小節。僅當左右相鄰區間
            # 皆為實質小節（左 ≥1.0 拍、右 ≥2.0 拍）時打折；
            # 相鄰區間本身亦短者多為碎片鏈（《月亮》「7,」實測）。
            _pj = j - 1
            while _pj > 0 and not bar_before[_pj]:
                _pj -= 1
            _ni = min(i + 1, n)
            while _ni < n and not (
                bar_before[_ni] and not (bar_weak and bar_weak[_ni])
            ):
                _ni += 1
            if (j == 0 or prefix[j] - prefix[_pj] >= 1.0) and prefix[
                _ni
            ] - prefix[i] >= 2.0:
                dev_cost = cost - 0.6 * abs((i - j) - typical_tokens) / typical_tokens
                cost = dev_cost * 0.25 + 0.6 * abs((i - j) - typical_tokens) / typical_tokens
        if i - j <= 1 and b < target * 0.5 and n > 2:
            # 兩端小節線界定的單音小節（全音符/長音小節）是真小節，
            # 碎片懲罰打折（《十年》p3 m13/m17/m21 實測）。單音拍數
            # ≥1.0（完整一拍以上）者多為真短小節而非符桿碎片
            # （碎片拍數多 <1.0），弱小節線界定亦同等打折。
            frag = 0.3 if strong_bounded or (bar_bounded and b >= 1.0) else (
                0.8 if bar_bounded else 2.5
            )
            if strong_bounded and b >= 1.0:
                # 強小節線界定的單音片段仍可能是誤檢小節線切出的
                # 碎片：與相鄰小節線區間合併後拍數恰成滿小節、且
                # 該相鄰區間本身未滿拍者應合併（迴歸測試實例）；
                # 相鄰區間已滿拍者為真短小節，保留。
                pj = j - 1
                while pj > 0 and not bar_before[pj]:
                    pj -= 1
                ni = min(i + 1, n)
                while ni < n and not bar_before[ni]:
                    ni += 1
                for nb in (prefix[j] - prefix[pj], prefix[ni] - prefix[i]):
                    if nb < target * 0.9 and target * 0.85 <= nb + b <= target * 1.2:
                        frag = 2.5
                        break
            cost += frag
        elif b < target * 0.5 and j > 0 and i < n and n > 2:
            # 中段半小節以下的碎片（多為誤檢小節線切出）額外懲罰
            cost += 0.4 if bar_bounded else 1.2
        return cost

    # 小節線切分區間：減時線漏檢時拍數被高估一倍，DP 會想在無小節線
    # 處把「8 token 真小節」切成兩個 4 拍段；若該區間 token 數接近
    # 典型值，額外懲罰區間內切分，信任小節線證據。合併小節（區間
    # 明顯長於典型值）不受此保護，仍可被拍數切開。
    bar_spans: list[tuple[int, int]] = []
    span_start = 0
    for i in range(1, n + 1):
        if i == n or bar_before[i]:
            bar_spans.append((span_start, i))
            span_start = i

    def _inside_trusted_span(j: int) -> bool:
        # 信任區間判準：token 數接近典型值且（拍數合理，或 token
        # 數明顯偏多＝密集小節減時線漏檢使拍數高估）。漏檢小節線
        # 的合併區間 token 數普通但拍數超標（《十年》p1 m7/m8
        # 印刷無小節線、8 token/6 拍），不可受保護。
        return any(
            s < j < e
            and (e - s) <= typical_tokens * 1.45
            and (
                (prefix[e] - prefix[s]) <= target * 1.3
                or (e - s) >= typical_tokens * 0.85
            )
            for s, e in bar_spans
        )

    INF = float("inf")
    dp = [INF] * (n + 1)
    dp[0] = 0.0
    back = [0] * (n + 1)
    for i in range(1, n + 1):
        for j in range(max(0, i - 24), i):
            if dp[j] == INF:
                continue
            # 小節線獎勵依後段拍數分級：減時線條數誤讀使拍數估計
            # 不可靠（合併兩真小節的估計拍數可恰為 4.0），小節線
            # 幾何證據比拍數更可信；但誤檢小節線（TAB 符桿）把滿
            # 小節切成 2+2.5 拍時，兩半皆接近半小節以上、合併拍數
            # 貼近拍號，拍數證據應勝出（IMG_5699 實例，迴歸測試）。
            # 後段拍數 <0.55×拍號（真短小節被減時線誤讀低估）給
            # 強獎勵 -4.0，否則弱獎勵 -1.6。
            if j == 0:
                boundary = 0.0
            elif bar_before[j]:
                seg_beats = prefix[i] - prefix[j]
                if bar_weak is not None and bar_weak[j]:
                    # 弱小節線（TAB 欄補入）：以兩側強小節線區間的
                    # token 數/拍數裁決——真邊界兩側皆為完整小節
                    # （token 數或拍數足夠）；TAB 符桿欄誤入小節
                    # 中段時，至少一側明顯不足（《十年》p3 m8 實測
                    # 符桿欄切出單音尾段）。連續弱小節線逐段拍數皆
                    # 短，須以強小節線區間為單位裁決。
                    prv = j
                    while prv > 0 and not (
                        bar_before[prv] and not bar_weak[prv]
                    ):
                        prv -= 1
                    nxt = j + 1
                    while nxt < n and not (bar_before[nxt] and not bar_weak[nxt]):
                        nxt += 1
                    left_ok = (j - prv >= 3) or (prefix[j] - prefix[prv] >= 1.8)
                    right_ok = (nxt - j >= 3) or (prefix[nxt] - prefix[j] >= 2.2)
                    # 左側為短小節（token ≥2 且拍數 ≥0.9）且右側
                    # token ≥4 者亦切分（《十年》p3 m2「45」第一
                    # 結尾短小節實測）。
                    short_left = (
                        j - prv >= 2
                        and prefix[j] - prefix[prv] >= 0.9
                        and nxt - j >= 4
                    ) or (
                        # 單音真小節（全音符「1」）：左段 1 token 但
                        # 拍數 ≥1.0 且右側為完整小節者切分（《十年》
                        # p3 m13/m17 弱小節線實測；TAB 符桿欄左段
                        # 拍數多 <1.0，不受影響）。
                        j - prv == 1
                        and prefix[j] - prefix[prv] >= 1.0
                        and nxt - j >= 4
                    )
                    boundary = (
                        -4.0
                        if (j - prv >= 4 or short_left or (left_ok and right_ok))
                        else 0.8
                    )
                    # 連續弱小節線防碎片：前一小節線亦為弱線且其後
                    # 片段拍數 <1.0 且 token <2 者，該弱線多為 TAB
                    # 符桿欄而非真邊界（《十年》p3 m14「0_. 7___ 2」
                    # 內弱線實測），不給切分獎勵。
                    if boundary < 0:
                        pb = j - 1
                        while pb > 0 and not bar_before[pb]:
                            pb -= 1
                        if (
                            bar_before[pb]
                            and bar_weak is not None
                            and bar_weak[pb]
                            and j - pb <= 3
                            and prefix[j] - prefix[pb] < 1.0
                        ):
                            boundary = 0.8
                        # 左段為多 token 但拍數 <1.5 的弱線多為 TAB
                        # 符桿欄（《十年》p2 m20「6__. 5____ 4__」
                        # 1.06 拍實測）；單音短段由 short_left 處理，
                        # 不在此列。
                        if boundary < 0 and j - pb >= 2 and prefix[j] - prefix[pb] < 1.15:
                            boundary = 0.8
                else:
                    # 強小節線：後段拍數不足（真短小節被減時線誤讀
                    # 低估）給強獎勵；左段為短小節（token ≤3 且拍
                    # 數 ≥1.0）且後段拍數充足者亦強獎勵（《十年》
                    # p3 m19「17」左段 2 token/1.5 拍實測）。左段
                    # token ≥4 的滿小節內假小節線維持弱獎勵。
                    prvb = j - 1
                    while prvb > 0 and not bar_before[prvb]:
                        prvb -= 1
                    left_tokens = j - prvb
                    left_beats = prefix[j] - prefix[prvb]
                    short_left = (
                        left_tokens <= 3 and left_beats >= 1.0 and seg_beats >= 2.5
                    )
                    # 兩側皆為實質片段（token ≥3、拍數 ≥1.0）的強小
                    # 節線應信任：減時線過檢使兩真小節合併段的估計
                    # 拍數恰貼近拍號（《月亮》m6+m7：1.5+2.25=3.75
                    # 拍），拍數證據失效，強小節線幾何證據勝出。守衛：
                    # 合併拍數超標（>1.3×拍號）時拍數證據仍有效，
                    # 不給強獎勵——減時線漏檢的真長小節（IMG_5699
                    # m15 合併估計 5.75 拍）內假小節線不得切碎它；
                    # 且合併 token 數須達典型值 1.5 倍（合併小節特徵）。
                    # 守衛二：兩側每 token 平均拍數須有一側 <0.4
                    # （減時線過檢使拍數被低估的特徵）；兩側皆為
                    # 正常八分音符密度（0.5/token）時，合併段拍
                    # 數證據可信，滿小節內假小節線不得切碎
                    # （迴歸測試 test_dp_ignores_spurious_bar 實例）。
                    _l_density = left_beats / max(1, left_tokens)
                    _r_density = seg_beats / max(1, i - j)
                    substantive_both = (
                        left_tokens >= 3
                        and left_beats >= 1.0
                        and seg_beats >= 1.0
                        and left_beats + seg_beats <= target * 1.3
                        and typical_tokens > 0
                        and (left_tokens + (i - j)) > typical_tokens * 1.5
                        and min(_l_density, _r_density) < 0.4
                    )
                    boundary = (
                        -4.0
                        if (
                            seg_beats < target * 0.55
                            or short_left
                            or substantive_both
                        )
                        else -0.6
                    )
                    # 單音碎片合併裁決：本線後段（或左段）為單音
                    # 且與相鄰區間合併恰成滿小節、相鄰區間未滿拍
                    # 者，該線為誤檢小節線，不給切分獎勵（迴歸測
                    # 試實例）；真短小節相鄰區間已滿拍，不受影響。
                    if boundary < 0:
                        _nxt = j + 1
                        while _nxt < n and not bar_before[_nxt]:
                            _nxt += 1
                        _seg_tok = _nxt - j
                        _seg_b = prefix[_nxt] - prefix[j]
                        _mergeable = False
                        # 碎片合併僅適用兩端皆強小節線者：弱線界定
                        # 的單音段多為 TAB 對齊的真短小節（《十年》
                        # p3 m13 右線為弱線實測）。
                        _right_strong = not (
                            bar_weak is not None
                            and _nxt < n
                            and bar_weak[_nxt]
                        )
                        if _seg_tok == 1 and _seg_b >= 1.0 and _right_strong:
                            _rn = min(_nxt + 1, n)
                            while _rn < n and not bar_before[_rn]:
                                _rn += 1
                            for _nb in (left_beats, prefix[_rn] - prefix[_nxt]):
                                if (
                                    _nb < target * 0.9
                                    and target * 0.85 <= _nb + _seg_b <= target * 1.2
                                ):
                                    _mergeable = True
                        if left_tokens == 1 and left_beats >= 1.0:
                            if (
                                seg_beats < target * 0.9
                                and target * 0.85 <= seg_beats + left_beats <= target * 1.2
                            ):
                                _mergeable = True
                        if _mergeable:
                            boundary = 0.8
            else:
                boundary = 1.6 + (4.0 if _inside_trusted_span(j) else 0.0)
            c = dp[j] + boundary + seg_cost(j, i)
            if c < dp[i]:
                dp[i] = c
                back[i] = j
    cells: list[str] = []
    i = n
    while i > 0:
        j = back[i]
        cells.append(" ".join(tokens[j:i]))
        i = j
    cells.reverse()
    return cells or [" ".join(tokens)]


def _resegment_by_beats(cells: list[str], beats_per_measure: int) -> list[str]:
    """相容舊介面：cells 已切分時還原 token 序列與小節線位置後做 DP 切分。"""
    tokens: list[str] = []
    bar_before: list[bool] = []
    for ci, cell in enumerate(cells):
        for tok in cell.split():
            tokens.append(tok)
            bar_before.append(ci > 0 and len(bar_before) == len(tokens) - 1)
    return _segment_measures_dp(tokens, bar_before, beats_per_measure)


def _split_cells(
    text: str, beats_per_measure: int = 4, weak_bars: list[int] | None = None
) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    tokens: list[str] = []
    bar_before: list[bool] = []
    bar_weak: list[bool] = []
    weak_set = set(weak_bars or [])
    bar_ordinal = -1
    pending_bar = False
    pending_weak = False
    for tok in text.split():
        if tok == "|":
            bar_ordinal += 1
            pending_bar = True
            pending_weak = bar_ordinal in weak_set
            continue
        tokens.append(tok)
        bar_before.append(pending_bar)
        bar_weak.append(pending_weak)
        pending_bar = False
        pending_weak = False
    if not tokens:
        return []
    cells = _segment_measures_dp(tokens, bar_before, beats_per_measure, bar_weak)
    # 過濾純 0 (全休止符) 的小節 — 雜訊帶常見單一假 0 小節；但真實樂譜
    # 確有連續整小節休止（實測 Last Dance p2 前奏 5 小節 0000），
    # 故僅在整行只有 1 個純 0 小節時過濾，≥2 個視為真實休止段保留。
    # 含 ≥2 個 0 的純休止小節（如《十年》p3 m8「100」尾段「0 0」）
    # 是真實休止，不在此列，僅過濾單一 0 的假小節。
    zero_cells = [
        c
        for c in cells
        if len(c.split()) == 1
        and not any(t for t in c.split() if t and t[0] not in ("0", "_"))
    ]
    if len(zero_cells) <= 1:
        cells = [c for c in cells if c not in zero_cells]
    return cells


def _split_lyric_cells(text: str, measure_count: int, note_cells: list[str]) -> list[str]:
    """歌詞依各小節音符數分配，避免整行擠進第一小節。

    當音符數識別不準（常有漏字）時，改以「音節總數 ⇢ 各小節均分＋餘數順序分配」，
    這樣簡譜與歌詞不會因某小節漏音符而整體錯位。
    """
    text = (text or "").strip()
    if not text or measure_count == 0:
        return []
    if "|" in text:
        cells = [c.strip() for c in text.split("|") if c.strip()]
        if len(cells) == measure_count:
            return cells
    syllables = split_lyrics(text)
    total = len(syllables)
    if total == 0:
        return [""] * measure_count
    # 若自然切分（按音符數）能與小節數匹配，優先使用，較貼近原譜
    note_counts = [
        len([t for t in re.split(r"\s+", c) if t and t not in {"-", "0"}])
        for c in note_cells
    ]
    sum_counts = sum(note_counts) or 1
    if sum_counts >= measure_count:
        out: list[str] = []
        cursor = 0
        for cnt in note_counts:
            take = max(1, round(total * cnt / sum_counts))
            chunk = syllables[cursor : cursor + take]
            cursor += take
            out.append(
                "".join(chunk)
                if chunk and CJK.search("".join(chunk))
                else " ".join(chunk)
            )
        if cursor < total and out:
            remainder = syllables[cursor:]
            joiner = "" if CJK.search("".join(remainder)) else " "
            out[-1] = (out[-1] + joiner + joiner.join(remainder)).strip()
        return out
    # 備援：依小節數均分＋餘數順序
    base = total // measure_count
    rem = total % measure_count
    out = []
    cursor = 0
    for i in range(measure_count):
        take = base + (1 if i < rem else 0)
        chunk = syllables[cursor : cursor + take]
        cursor += take
        out.append("".join(chunk) if chunk and CJK.search("".join(chunk)) else " ".join(chunk))
    return out


def lines_to_measures(lines: list[OcrLine], page: int) -> list[ScoreMeasure]:
    beats_target = beats_target_from_lines(lines)
    measures: list[ScoreMeasure] = []
    for group in group_lines(lines):
        measures.extend(group_to_measures(group, page, beats_target))
    return measures
