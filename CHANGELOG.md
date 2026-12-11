# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **Jianpu image performance optimization (stage-6 prerequisite ③)**: profiling showed ~98% of per-page time was Tesseract subprocess calls (IMG_5699: 813 calls/153.1s). Per-glyph recognition now runs as multi-page TIFF batches (psm10 → psm8 subset → relaxed-rescue subset) sharing the exact per-glyph adjudication logic; masked/raw dual-path short-circuits skip raw bands already covered by strong masked note lines or inside TAB mask regions; strong note-geometry rows skip lyric/header OCR (fallback still re-runs lyric OCR, and lyric-evidence rows still emit lyrics when note acceptance fails); CNN accept threshold lowered 0.60→0.50 (bar-like glyphs keep 0.60) with shared glyph normalization; strip-consensus and psm8 short-circuits; note-row acceptance prefilter; independent OCR jobs run on a thread pool (`SCORE_OCR_WORKERS`, default min(4, cpu), max 8). Real TAB photos: IMG_5699 145.4s→19.3s, IMG_5700 80.6s→18.4s, IMG_5701 31.2s→12.9s with per-page accuracy/coverage unchanged (0.844/1.000, 0.905/0.952, 0.975/1.000), digit sequences, measure counts and lyric lines identical to baseline; clean example 16.1s→5.1s at 1.000/1.000; IMG_5203 205.5s→16.5s (accuracy 0.413→0.423). Fully serial mode (`SCORE_OCR_WORKERS=1`) also meets ≤30s/page. Regression 216 tests passed (194 + 22 new performance/short-circuit tests). Details: `STAGE3_TEST_REPORT.md` §10 and `ENGINE_REPAIR_REPORT.md` performance section in the audit folder.

### Fixed
- **Stage-3 version testing fixes (T021)**: deskew now counter-rotates (same-direction rotation doubled page skew; rotated-photo benchmark 0%→100%); measure segmentation target beats derive from the header time signature instead of a hardcoded 4/4, with sparse-header re-read so key/time are recovered; note-row acceptance gates no longer assume 4/4 rows (2/4 pages were discarded as lyrics/meta); MusicXML importer reads every `<attributes>` element (split-attribute files lost their key signature); HOMR normalization splits merged measures by modal beat count and pads input images with a white border (edge-adjacent staff notes recovered); PDF/Word exporters accept `ScoreDocument` as well as dicts (previously crashed with 500). Stage-3 benchmark expanded to 31 cases (real photos, synthetic renders, photo simulations) with per-case 80%/90% gates: jianpu 13/16, staff 12/15; regression 194 tests passed. Full report: `STAGE3_TEST_REPORT.md` in the audit folder.


### Added
- **HOMR staff-notation OMR integration** (`app/omr/homr_engine.py`): HOMR 0.7.1 (checkpoint 509, pinned in `requirements-homr.txt`) runs as a separate subprocess (`homr --no-title`, RapidOCR title detection disabled) and is now the primary engine for staff-notation images in the `/api/tasks` pipeline, producing MusicXML that flows through the existing movable-do jianpu importer. Output normalization: empty-measure removal with attribute transplant, chord-note ordering (low→high), within-measure accidental carry, and key/time-signature inference (HOMR emits neither). Staff-score routing rewritten (line-spacing run detection + deskew) — the previous detector rejected all benchmark staff pages. Graceful degradation: missing/failed HOMR falls back to the in-house staff engine with honest warnings, and a confirmed staff score that both engines fail now fails the task instead of producing fake jianpu results. `/api/health` reports HOMR status; licensing in `THIRD_PARTY_LICENSES.md` (homr code and weights AGPL-3.0 per its LICENSE_FAQ; training-data legal review required before commercial distribution). Benchmark (7 cases): pitch correctness 91.6–100%, measure coverage 100% per case; jianpu end-to-end 74–100%; regression 187 tests passed; jianpu benchmark unchanged.

### Fixed
- **Jianpu image engine readiness repair**: removed the 35–70px band-height skip that discarded all digit rows on 1080px photos; lyric misclassification veto for digit rows; staff masking now erases line segments instead of whole bands; masked/raw dual-path line merging; per-glyph OCR uses stroke-only masks plus a multi-font template digit classifier; strip-level digit OCR aligned back to glyphs; note-line acceptance gates and duplicate suppression; page-border ink masking, tall-band splitting, and skew correction; key detection prefers the playing key (1=X) over the original key and recovers OCR "1=6" as G; `engineMode` now reports the engine that actually ran.
- Benchmark (6 manually annotated samples): printed-score average note accuracy 0.131 → 0.654, measure coverage 0.071 → 0.648; clean printed example 0.000/0.000 → 1.000/1.000.

### Added
- **MusicXML import**: `.musicxml`/`.mxl` uploads are parsed and converted to movable-do jianpu (first part melody, chords and lyrics preserved), completing the staff-file → jianpu end-to-end path.
- **CNN jianpu digit classifier** (`models/jianpu_digit_cnn.onnx`, `app/omr/digit_cnn.py`): small ONNX CNN (digits 0–7 + reject class) trained on open-font synthetic renders plus benchmark glyphs; `recognize_digit` now tries CNN first (≥0.60 accepted, short-circuiting per-glyph Tesseract), with suspect-reject gating and CNN rescue of empty results. Strip-OCR alignment now inserts glyph-missed digits (e.g. merged "11"). Layout: genuine all-rest measure runs are kept, merged measures are split by beat count, and fragment measures merge into neighbors. `_strip_line_rows` no longer strips digit 7's top bar. Benchmark: printed average accuracy 0.654 → 0.745, coverage 0.648 → 0.803; clean example stays 1.000/1.000; TAB pages 0.657–0.813 / 0.619–0.875 (80%/90% gate not yet met — bottleneck is barline detection and measure segmentation). Training scripts and data provenance in `models/training/` and `models/README.md`.

## [3.0.0] - 2026-10-26

### Added
- **Full SheetMusicOMR v3.00 Integration** (`app/`, `web/`): Multi-stage OMR task pipeline, SQLite project & self-learning store, ChordPro bidirectional sync, guitar/ukulele chord diagram libraries, URL score import (`POST /api/import-url`), and multi-format export (MusicXML, MIDI, PDF, Word, Sola321, TXT).
- **Score Studio Professional Editor** (`app/scorestudio/`, `web/score-studio/`): Event-driven structured score editor with Command Stack undo/redo, real-time measure validation, chord track alignment, and multi-line lyrics editing.
- **Default Professional Edit Mode**: Automatically opens `Score Studio` (`#sola321-pane` / `/editor/studio/{doc_id}`) by default on startup and loads the target or latest project.
- **One-Click SQLite Project Import (`POST /api/import-from-canvas`)**: Converts recognized symbols into `ScoreDocument` measures, saves directly to the main SQLite project list, and returns Score Studio links.

### Changed
- **Removed Deprecated Canvas Visual Proofreader**: Removed the standalone `/canvas-editor` (`static/index.html`) UI and topbar navigation links in favor of the unified SheetMusicOMR v3.00 workbench and Score Studio professional editor.
- **Fixed Windows `run.bat` Launcher**: Enforced CRLF line endings via `.gitattributes` and pure-ASCII batch syntax to prevent CMD encoding parse errors when double-clicking `run.bat`.

## [1.1.0] - 2026-10-24

### Added
- **Configuration Management** (`src/ocr/config.py`): Centralized `AppConfig` dataclass with environment variable support via Pydantic Settings
- **Structured Logging** (`src/ocr/logging_config.py`): JSON formatter, configurable log levels, replaces all `print()` statements
- **File Upload Validation**: 50MB size limit, extension whitelist (PDF, DOCX, TXT, JSON, BMP, PNG, JPG, WebP, TIFF), path traversal protection
- **Pydantic Request Models**: All endpoints use `BaseModel` with `field_validator` for input validation
- **Standardized Error Responses**: Consistent format with `error_type`, `friendly_error`, `suggestion`, `status_code`
- **Async HOMR Recognizer**: Non-blocking `asyncio.to_thread` with 120s timeout, fallback CLI detection
- **MusicXML Double Accidentals Support**: `##` → `alter=2`, `bb` → `alter=-2` via unified `parse_pitch()`
- **Module-Level Parser Reference**: `import src.ocr.jianpu_converter as jianpu_converter` prevents stale binding after hot-reload
- **MusicXML Divisions=8**: Quarter note = 8, 32nd note = 1 (minimum unit), supports all standard durations
- **Comprehensive Test Suite** (150 tests):
  - Unit tests: 128 tests (`test_jianpu_converter.py` 75, `test_musicxml_builder.py` 31, `test_format_importer.py` 22)
  - Integration tests: 22 API endpoint tests via `httpx.ASGITransport`
- **GitHub Actions CI Pipeline** (`.github/workflows/ci.yml`): 5 jobs (lint → type-check → unit-test → integration-test → build → docker)
- **Docker Multi-Stage Build** (`Dockerfile`): builder → runtime/dev/test targets
- **Docker Compose Profiles** (`docker-compose.yml`): dev (hot reload), test, prod (with nginx)
- **Production Nginx Config** (`nginx.conf`): SSL, static caching, security headers, rate limiting
- **Pre-commit Hooks** (`.pre-commit-config.yaml`): ruff, mypy, bandit, trailing-whitespace, end-of-file-fixer
- **pyproject.toml**: Unified tool config for pytest, ruff, mypy, coverage
- **Package Exports** (`src/ocr/__init__.py`): Public API exports for `Symbol`, `AppConfig`, `get_logger`, etc.
- **README Overhaul**: Architecture diagram, Docker deployment, CI/CD badge, config docs, API examples, jianpu format tables

### Changed
- **app.py Complete Rewrite**: Lifespan management, async HOMR, Pydantic models, error handling, file validation
- **homr_recognizer.py**: Migrated to async, timeout handling, config-driven, structured logging
- **musicxml_builder.py**: Rewritten with module-level parser, divisions=8, double sharp/flat support
- **jianpu_converter.py**: Extended `PITCH_SEMITONES` and `SEMITONE_TO_JIANPU` for double accidentals
- **note_extractor.py**: Integrated structured logging
- **requirements.txt**: Added pytest, pytest-asyncio, httpx, pytest-cov, ruff, mypy, python-json-logger

### Fixed
- **Double Sharp/Flat Parsing**: `F##5` → alter=2/octave=5, `Dbb2` → alter=-2/octave=2 (was producing invalid octave strings)
- **Module Caching**: Hot-reload fixes now apply immediately via module import pattern
- **Mypy Type Errors**: Added type hints, `type: ignore` for missing stubs (pypdfium2, pythonjsonlogger), fixed indentation
- **Pydantic v2 Migration**: `@validator` → `@field_validator` + `@classmethod`, `min_items` → `min_length`
- **Return Type Annotations**: Removed conflicting `response_model` from union return endpoints
- **Ruff Import Order**: Consolidated all imports at module top, removed duplicates
- **Async Fixture RuntimeError**: Added `pytest_asyncio` and `asyncio_mode = auto`

### Security
- File upload size limit (50MB default, configurable via `SCOREOCR_MAX_UPLOAD_MB`)
- Extension whitelist prevents executable uploads
- Path traversal protection on download endpoint (regex sanitization)
- Error responses exclude stack traces from client

## [1.0.0] - 2026-10-20

### Added
- **FastAPI Server** with OpenCV preprocessing pipeline
- **Pluggable OMR Interface** with external HOMR subprocess isolation (AGPL-3.0 contained)
- **Notehead Contour Extraction** with coordinate pairing
- **HTML5 Canvas Visual Editor**: pan, zoom, drag note boxes, resize corners
- **Multi-format Input**: PDF (pypdfium2), DOCX (image extraction), TXT, JSON, BMP, PNG, JPG
- **Jianpu Engine**: Transposition (1=C/D/G/F/Bb), octave dots, time signature auto-measure lines
- **Canvas Jianpu Badges**: Green numbered notation labels on noteheads
- **Virtual Piano Keyboard**: CDEFGAB, accidentals, duration switches, add/delete notes
- **Dual Export**: MusicXML 4.0 (MuseScore/Finale compatible) + plain text jianpu
- **Favicon & Error Handling**: Eliminated 404/422 errors for non-staff scores
- **End-to-End Tests**: All HTTP endpoints returning 200 OK

### Architecture Decisions
- **MIT License** for core project (commercial-friendly)
- **HOMR AGPL-3.0** isolated via subprocess (no license infection)
- **Local-first**: No external API dependencies for core functionality

## [Unreleased]

### Planned (Roadmap)
- Multi-page PDF batch processing with page navigation
- Tone.js / MIDI real-time playback with cursor following
- RapidOCR lyrics recognition with X-axis note alignment
- SVG/PDF vector jianpu export for print-quality output

---

## Version History

| Version | Date | Commit | Description |
|---------|------|--------|-------------|
| 1.1.0 | 2026-10-24 | `1fbe576` | Phase 2+3: Tests, CI/CD, Docker, Docs |
| 1.0.0 | 2026-10-20 | `e6a7bcb` | MVP: Complete OMR + Jianpu pipeline |

## Release Process

```bash
# 1. Update version in pyproject.toml
# 2. Update CHANGELOG.md with release notes
# 3. Commit: git commit -m "chore: release vX.Y.Z"
# 4. Tag: git tag -a vX.Y.Z -m "Release vX.Y.Z"
# 5. Push: git push origin main --tags
# 6. GitHub Actions builds Docker image automatically
```