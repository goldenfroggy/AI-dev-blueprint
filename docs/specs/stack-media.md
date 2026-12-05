---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/stacks/media.py
  - engine/src/ai_guard/stacks/__init__.py
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/core/verify.py
  - engine/src/ai_guard/cli.py
  - engine/src/ai_guard/doctor.py
  - +engine/tests/test_media.py
  - +engine/tests/fixtures/media/*.json
  - engine/tests/test_verify.py
  - engine/tests/test_doctor.py
  - engine/tests/test_policy.py
  - engine/tests/test_cli.py
  - copier.yml
  - template/.blueprint.json.jinja
  - template/README.md.jinja
  - docs/specs/template.md
  - docs/specs/verify-attestation.md
  - docs/specs/engine-cli.md
  - docs/ARCHITECTURE.md
---

# Spec: Media automation stack preset and verify --runtime

## 1. Scope / Out of scope

**In scope:** `ai-guard verify --runtime` CLI flag (`cli.py`, `verify.py`); `Check.runtime: bool = False` and `include_runtime` filtering in `stacks/__init__.py`; `"media"` stack (`engine/src/ai_guard/stacks/media.py`, stdlib `subprocess` + `json` only) registered in `STACK_REGISTRY`; optional backward-compatible `"media"` configuration block in `.blueprint.json` (`policy.py`, `schema_version` remains `1`) with convention default `.verify/media/**`; `ffprobe` metadata validation (streams, duration, resolution, codecs) and `ffmpeg` full-stream decode check (`ffmpeg -v error -xerror -i <file> -f null -`); actionable `fix:` hints and exit 3 (`ToolMissingError`) for missing `ffprobe`/`ffmpeg`; `## Media evidence` markdown table appended to `.verify/REPORT.md` (visible in `.verify/REVIEW_BUNDLE.md`); local `doctor` checks for `ffprobe` and `ffmpeg` (omitted in `doctor --ci`); Copier template `media` stack preset (`copier.yml`, `template/.blueprint.json.jinja`, `template/README.md.jinja`); `ffprobe` JSON fixture unit tests (`engine/tests/fixtures/media/*.json`) and template smoke verification; doc sync (`template.md`, `verify-attestation.md`, `engine-cli.md`, `ARCHITECTURE.md`).

**Out of scope:** Installing or bundling FFmpeg binaries in the engine or project CI (`ai-guard.yml.jinja`); running runtime media checks during plain `ai-guard verify`, `ai-guard check --staged`, or `ai-guard ci`; invoking user render pipelines automatically; perceptual quality metrics (SSIM/PSNR/VMAF) or non-FFmpeg tools; changing `.blueprint.json` `schema_version` (remains `1`).

## 2. Data contracts

### 2.1 `Check.runtime` & stack registry (`stacks/__init__.py`, `stacks/media.py`)

- Extend frozen `Check` dataclass in `engine/src/ai_guard/stacks/__init__.py` with `runtime: bool = False`.
- Extend `get_stack_checks(stacks: Sequence[str], *, fast_only: bool = False, include_runtime: bool = False) -> tuple[Check, ...]`:
  - Skip checks where `check.runtime and not include_runtime`.
  - Skip checks where `fast_only and not check.fast`.
- Register `"media": MEDIA_CHECKS` in `STACK_REGISTRY` (`KNOWN_STACKS` automatically includes `"media"`).
- Ordered `MEDIA_CHECKS: list[Check]` in `engine/src/ai_guard/stacks/media.py`:

| name | mechanism | fast | runtime |
| :--- | :--- | :--- | :--- |
| `media-probe` | in-process `ffprobe` JSON metadata & constraint check | `False` | `True` |
| `media-decode` | in-process `ffmpeg` full-stream decode check | `False` | `True` |

- Both checks execute via the existing `CommandRunner` interface (`Callable[[Sequence[str], Path], tuple[int, str]]`), reusing `verify.py:_default_runner` (`shutil.which` resolution without `shell=True`, combined stdout+stderr, and `ToolMissingError` on missing binaries) so Windows `.exe` resolution and unit-test runner injection work uniformly.

### 2.2 Optional `.blueprint.json` `"media"` config (`policy.py`)

- Add `"media"` to `_OPTIONAL_KEYS` in `engine/src/ai_guard/core/policy.py` (keeps `schema_version: 1`; `.blueprint.json` remains in `protected_files`).
- Frozen `MediaConfig` dataclass attached to `Policy` (`media: MediaConfig = MediaConfig()`):

| Key | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `paths` | `list[glob]` | `[".verify/media/**"]` | Non-empty list of non-empty globs; `\` normalized to `/` |
| `require_video` | `bool` | `false` | Strict `bool` |
| `require_audio` | `bool` | `false` | Strict `bool` |
| `min_duration` | `number \| null` | `None` | Positive finite `int \| float` (not `bool`, `> 0`), seconds |
| `max_duration` | `number \| null` | `None` | Positive finite `int \| float` (not `bool`, `> 0`), seconds; requires `min_duration <= max_duration` when both set |
| `min_width` | `int \| null` | `None` | Strict `int >= 1` |
| `min_height` | `int \| null` | `None` | Strict `int >= 1` |
| `allowed_video_codecs` | `list[str] \| null` | `None` | Non-empty strings; matched case-insensitively against `codec_name` |
| `allowed_audio_codecs` | `list[str] \| null` | `None` | Non-empty strings; matched case-insensitively against `codec_name` |

- Unknown sub-keys or invalid types/ranges inside `"media"` raise `PolicyError` (exit 3) naming the offending field.

### 2.3 File discovery, `ffprobe` metadata check (`media-probe`) & `ffmpeg` decode check (`media-decode`)

- Supported media extensions (case-insensitive):
  - Video: `.mp4`, `.mkv`, `.mov`, `.webm`, `.avi`, `.m4v`, `.ts`
  - Audio: `.mp3`, `.wav`, `.flac`, `.aac`, `.m4a`, `.ogg`, `.opus`
  - Non-media files (for example `.gitkeep`, sidecar `.json`, thumbnails) are ignored.
- File discovery: walk `repo_root`, match files against `policy.media.paths` (`core/globs.py` `match_any`), filter to supported extensions, and sort by normalized POSIX repo-relative path.
- Zero discovered media files: fail `media-probe` (exit 1) naming the configured `paths` globs with an actionable `fix:` hint to place rendered media outputs in `.verify/media/` (or update `media.paths` in `.blueprint.json` after `ai-guard unlock`).
- `media-probe` command per file:
  - `["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(abs_path)]`
  - Missing `ffprobe` raises `ToolMissingError` (exit 3): `"ffprobe not found on PATH; install FFmpeg (https://ffmpeg.org/download.html) to run media runtime checks"`.
- Validation rules per file:
  1. Non-zero exit code or invalid JSON output fails `media-probe` naming the file and trailing output.
  2. Stream discovery: partition `streams` into video (`codec_type == "video"` and `disposition.attached_pic != 1`) and audio (`codec_type == "audio"`). At least one video or audio stream must be present.
  3. Duration: parse `format.duration` as float, falling back to max positive `stream.duration` across video/audio streams; must be finite and `> 0`, and satisfy `min_duration` / `max_duration` when configured.
  4. Video streams: non-empty `codec_name`, strict positive `width > 0` and `height > 0`, and satisfy `min_width` / `min_height` and `allowed_video_codecs` when configured.
  5. Audio streams: non-empty `codec_name`, positive `sample_rate > 0`, positive `channels > 0`, and satisfy `allowed_audio_codecs` when configured.
  6. Stream presence: enforce `require_video` and `require_audio` when enabled.
- `media-decode` command per file:
  - `["ffmpeg", "-v", "error", "-xerror", "-i", str(abs_path), "-f", "null", "-"]`
  - Missing `ffmpeg` raises `ToolMissingError` (exit 3): `"ffmpeg not found on PATH; install FFmpeg (https://ffmpeg.org/download.html) to run media runtime checks"`.
  - Passes iff `returncode == 0` and combined output is empty (`output.strip() == ""`); otherwise fails naming the file and trailing decode error lines.

### 2.4 CLI (`cli.py`), `verify` pipeline & `REPORT.md` metadata evidence (`verify.py`)

- CLI surface: `ai-guard verify [--fast] [--runtime] [--no-report]`.
- Combining `--fast` and `--runtime` returns exit 2 (`EXIT_USAGE`) with `"ai-guard verify: cannot combine --fast and --runtime"`.
- Default `verify` (`runtime=False`), `check --staged`, and `ai-guard ci` call `get_stack_checks` / `run_stack_checks` with `include_runtime=False` so runtime checks never run unless `--runtime` is explicitly passed.
- `_STACK_FIX_HINTS` in `engine/src/ai_guard/core/verify.py`:
  - `"media-probe"`: `"Render valid media output into .verify/media/ (or check media constraints in .blueprint.json) and re-run 'ai-guard verify --runtime'."`
  - `"media-decode"`: `"Fix the corrupt stream or encoding pipeline reported by ffmpeg above and re-run 'ai-guard verify --runtime'."`
- Evidence structure:
  - Frozen `MediaFileEvidence(path: str, duration_s: float, video: str, audio: str, decode: str)` carried on `StackRunResult.media_evidence: tuple[MediaFileEvidence, ...] = ()`.
- `REPORT.md`:
  - Front-matter schema stays unchanged (`frontmatter.py` untouched); `checks:` lists `media-probe` and `media-decode` when `--runtime` ran.
  - When `media_evidence` is non-empty, `write_report` appends a `## Media evidence` markdown table after the check timing table:
    - Columns: `| file | duration_s | video | audio | decode |`
  - Because `write_review_bundle` embeds `.verify/REPORT.md`, `[Reviewer]` automatically sees media metadata and decode evidence in `.verify/REVIEW_BUNDLE.md`.
- Any failure (including `ToolMissingError`) deletes stale `.verify/REPORT.md`.

### 2.5 Doctor diagnostics (`doctor.py`)

When `policy is not None and "media" in policy.stacks` and `not ci` (local mode only, using `probes.which` for deterministic testing):

| Check | Mode | Pass (`ok`) | Failure (`fail`) & `fix:` |
| :--- | :--- | :--- | :--- |
| `ffprobe` | Local only | Path returned by `which("ffprobe")` | `ffprobe not found on PATH` — `fix: Install FFmpeg (https://ffmpeg.org/download.html) and ensure 'ffprobe' is on PATH.` |
| `ffmpeg` | Local only | Path returned by `which("ffmpeg")` | `ffmpeg not found on PATH` — `fix: Install FFmpeg (https://ffmpeg.org/download.html) and ensure 'ffmpeg' is on PATH.` |

- In `--ci` mode, both checks are omitted (consistent with `node-modules` in `typescript`) because `ai-guard ci` runs static checks only.
- When `"media"` is not in `policy.stacks`, both checks are omitted.

### 2.6 Copier template preset (`copier.yml`, `template/`)

- `copier.yml`:
  - `stacks.choices: [python, typescript, media]`, `default: [python]`.
  - Composable with `python`, `typescript`, or standalone `["media"]`; no new `_tasks`.
- `template/.blueprint.json.jinja`:
  - When `'media' in stacks`, emit `"media": {"paths": [".verify/media/**"]}`.
- `template/README.md.jinja`:
  - When `'media' in stacks`, document the FFmpeg (`ffprobe`/`ffmpeg`) prerequisite and `ai-guard verify --runtime` usage for rendered files under `.verify/media/`.
- `template/.gitignore.jinja` already ignores `.verify/` (covering `.verify/media/`); `template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja` is unchanged.

## 3. Edge cases

- Attached album art in audio files (`disposition.attached_pic == 1`): excluded from video stream validation so `.mp3`/`.m4a` cover art does not fail video codec or resolution checks or falsely satisfy `require_video`.
- Missing `format.duration`: falls back to the maximum positive `stream.duration` across video and audio streams before rejecting zero/missing duration.
- Non-media helper files inside `.verify/media/` (for example `.gitkeep` or sidecar `.json`): ignored during discovery.
- Empty or missing `.verify/media/` when running `ai-guard verify --runtime`: fails `media-probe` with an explicit `fix:` hint instead of silently passing on 0 files.
- Plain `ai-guard verify`, `ai-guard check --staged`, and `ai-guard ci`: skip `runtime=True` checks (`include_runtime=False`) even when `"media"` is in `stacks`.
- `ai-guard verify --fast --runtime`: exits 2 (`EXIT_USAGE`) with `"ai-guard verify: cannot combine --fast and --runtime"`.
- `ai-guard verify --runtime` in a project without `"media"` in `stacks`: runs static checks normally with 0 runtime checks.
- Missing `ffprobe` or `ffmpeg` during `verify --runtime`: deletes stale `.verify/REPORT.md` and exits 3 (`ToolMissingError`) with FFmpeg install instructions.
- Windows executable resolution: `_default_runner` resolves `"ffprobe"` and `"ffmpeg"` via `shutil.which` without `shell=True` (handling `.exe` paths cleanly).
- Custom `media.paths` outside `.verify/`: projects configuring output directories outside `.verify/` must gitignore generated media artifacts so tree fingerprint and task-mode `task-staged` stay clean.
- `ffmpeg -v error -xerror -i <file> -f null -`: fails on either non-zero exit code or non-empty error output.
- Invalid `media` config in `.blueprint.json` (unknown key, boolean as number, `min_duration > max_duration`, non-positive `min_width`/`min_height`, empty `paths`): exits 3 (`PolicyError`) naming the invalid field.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** `policy.py`, **when** `.blueprint.json` enables `"media"` in `stacks` with or without optional `"media"` constraints, **then** `schema_version: 1` loads cleanly (`paths` defaults to `[".verify/media/**"]`); **when** `"media"` has unknown sub-keys or invalid ranges (e.g. `min_duration > max_duration`), **then** `PolicyError` (exit 3) is raised naming the field.
- **Given** `Check.runtime` and `get_stack_checks`, **when** `include_runtime=False` (plain `verify`, `check --staged`, `ci`), **then** `"media"` runtime checks are omitted; **when** `verify --runtime` runs, **then** `media-probe` and `media-decode` execute in order; **when** `--fast --runtime` are combined, **then** `cli.py` exits 2.
- **Given** `ffprobe` JSON fixtures (`engine/tests/fixtures/media/*.json`) and stubbed `CommandRunner`, **when** testing valid video+audio, audio with `attached_pic`, zero duration, codec/resolution mismatch, missing required stream, empty directory, invalid JSON, and missing `ffprobe`, **then** valid cases pass and invalid cases fail with actionable `fix:` hints (or exit 3 `ToolMissingError` on missing binary).
- **Given** `media-decode`, **when** `ffmpeg -v error -xerror -i <file> -f null -` returns exit 0 with empty output, **then** decode passes; **when** exit code is non-zero or output is non-empty, **then** decode fails naming the file and trailing error lines; **when** `ffmpeg` is missing, **then** `ToolMissingError` (exit 3) is raised.
- **Given** `ai-guard verify --runtime` passing on media files, **when** `.verify/REPORT.md` is written, **then** `read_report` parses front-matter cleanly, `checks:` includes `media-probe` and `media-decode`, `## Media evidence` lists each file's duration, video, audio, and decode status, and `write_review_bundle` includes it in `.verify/REVIEW_BUNDLE.md`.
- **Given** `doctor.py` with `"media"` in `policy.stacks`, **when** `ffprobe` or `ffmpeg` is missing locally, **then** `doctor` emits `[fail]` with FFmpeg install `fix:`; **when** both exist locally, **then** both emit `[ok]`; **when** `--ci` is passed or `"media"` is not in `stacks`, **then** `ffprobe` and `ffmpeg` checks are omitted.
- **Given** `copier copy` with `stacks='["python", "media"]'` and standalone `stacks='["media"]'`, **then** `.blueprint.json` includes `"media": {"paths": [".verify/media/**"]}`, `README.md` documents FFmpeg and `ai-guard verify --runtime`, plain `ai-guard verify` passes out of the box, and `ai-guard verify --runtime` fails with actionable `fix:` when `.verify/media/` is empty and passes when valid media exists.

## 6. Atomic TDD steps

1. **S6.14 (Engine):**
   - Extend `engine/src/ai_guard/stacks/__init__.py` (`Check.runtime`, `include_runtime`) and `engine/src/ai_guard/core/policy.py` (`MediaConfig`, optional `"media"` key validation).
   - Add `engine/src/ai_guard/stacks/media.py` (`MEDIA_CHECKS`, `MediaFileEvidence`, file discovery, `ffprobe` metadata/constraint validation, `ffmpeg` decode check) and register `"media"` in `STACK_REGISTRY`.
   - Wire `runtime` flag and `Media evidence` table into `engine/src/ai_guard/core/verify.py` and `engine/src/ai_guard/cli.py`, and add local `ffprobe`/`ffmpeg` checks to `engine/src/ai_guard/doctor.py`.
   - Add `ffprobe` JSON fixtures (`engine/tests/fixtures/media/*.json`) and unit tests across `test_media.py`, `test_verify.py`, `test_doctor.py`, `test_policy.py`, and `test_cli.py`.
2. **S6.15 (Template & docs):**
   - Update `copier.yml` (`stacks.choices` includes `media`), `template/.blueprint.json.jinja`, and `template/README.md.jinja`.
   - Sync `docs/specs/template.md`, `docs/specs/verify-attestation.md`, `docs/specs/engine-cli.md`, and `docs/ARCHITECTURE.md`.
   - Run Copier smoke verification for `["python", "media"]` and standalone `["media"]`.
