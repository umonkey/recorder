#!/usr/bin/env python3
"""Record meetings, transcribe audio, and generate summaries via OpenRouter."""

from __future__ import annotations

import argparse
import base64
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "google/gemini-3.8-flash"
MAX_OUTPUT_TOKENS = 65536
# Inline base64 inflates file size by ~33%; split larger files into chunks.
MAX_INLINE_AUDIO_BYTES = 10 * 1024 * 1024
CHUNK_DURATION_SECONDS = 900  # 15 minutes
SUB_SPLIT_FACTOR = 3
MIN_CHUNK_SECONDS = 60
MAX_SPLIT_DEPTH = 2
RECORDINGS_DIR = Path.home() / "Recordings"

# Formats accepted directly by OpenRouter/Gemini input_audio without conversion.
SUPPORTED_AUDIO_FORMATS = {
    ".ogg": "ogg",
    ".opus": "opus",
    ".mp3": "mp3",
    ".wav": "wav",
    ".flac": "flac",
    ".m4a": "m4a",
    ".aac": "aac",
    ".webm": "webm",
    ".aiff": "aiff",
    ".aif": "aiff",
}

TRANSCRIBE_PROMPT = (
    "Transcribe this audio recording verbatim. "
    "Label all dialogue clearly by speaker (e.g., Speaker 1, Speaker 2). "
    "Do not include timestamps."
)

SUMMARY_PROMPT_TEMPLATE = """You are summarizing a meeting transcript.

Instructions:
1. Identify the main subject of discussion. Skip any unrelated small talk (such as weather, greetings, technical setup checks, or casual chatter at the start/end of the call).
2. Write a concise Markdown document containing:
   - A heading (`# ...`) naming the main subject of the meeting.
   - A single high-level summary paragraph covering the main discussion and any decisions made.
   - An `## Action Items` section listing action items that were explicitly discussed or follow naturally from the discussion as bullet points. Do not necessarily attribute action items to specific speakers.

Transcript:
---
{transcript}
---
"""


def format_size(num_bytes: int) -> str:
    """Return a human-readable file size."""
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{num_bytes} B"


def print_file_entry(label: str, path: Path) -> None:
    resolved = path.resolve()
    size = format_size(resolved.stat().st_size)
    print(f"  {label}: {resolved} ({size})")


def get_api_key() -> str | None:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    return key or None


def get_model() -> str:
    return os.environ.get("OPENROUTER_MODEL", "").strip() or DEFAULT_MODEL


def stop_ffmpeg(proc: subprocess.Popen[bytes]) -> None:
    """Gracefully stop ffmpeg so the output container is properly finalized."""
    if proc.poll() is not None:
        return
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def record_meeting(output_path: Path) -> Path:
    """Record PulseAudio mic + monitor to output_path until the user presses Q."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed or not found in PATH.")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "ffmpeg",
        "-f",
        "pulse",
        "-i",
        "default",
        "-f",
        "pulse",
        "-i",
        "default.monitor",
        "-filter_complex",
        "amix=inputs=2:duration=longest",
        "-c:a",
        "libopus",
        "-b:a",
        "32k",
        str(output_path),
    ]

    print(f"Recording to: {output_path.resolve()}")
    print("Press 'q' to stop recording and save.\n")

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    fd: int | None = None
    old_settings = None
    if sys.stdin.isatty():
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        tty.setcbreak(fd)

    try:
        while proc.poll() is None:
            if fd is None:
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
                break

            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                ch = os.read(fd, 1)
                if ch in (b"q", b"Q"):
                    print("\nStopping recording...")
                    stop_ffmpeg(proc)
                    break
    except KeyboardInterrupt:
        print("\nInterrupted, finalizing recording...")
        stop_ffmpeg(proc)
    finally:
        if fd is not None and old_settings is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError(
            f"Recording failed (ffmpeg exit code {proc.returncode}): "
            f"no audio data saved to {output_path.resolve()}."
        )

    return output_path.resolve()


def extract_audio_to_ogg(input_path: Path, output_path: Path) -> Path:
    """Extract audio from a video or unsupported container into OGG Opus."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed or not found in PATH.")

    print(f"Extracting audio from {input_path.resolve()} to {output_path.resolve()}...")
    subprocess.run(
        [
            "ffmpeg",
            "-i",
            str(input_path),
            "-vn",
            "-c:a",
            "libopus",
            "-b:a",
            "32k",
            "-y",
            str(output_path),
        ],
        check=True,
    )
    return output_path.resolve()


def prepare_audio(input_path: Path) -> tuple[Path, str]:
    """Return (audio_path, openrouter_format), converting only if necessary."""
    suffix = input_path.suffix.lower()
    if suffix in SUPPORTED_AUDIO_FORMATS:
        audio_format = SUPPORTED_AUDIO_FORMATS[suffix]
        return input_path.resolve(), audio_format

    output_path = input_path.with_suffix(".ogg")
    extracted = extract_audio_to_ogg(input_path, output_path)
    return extracted, "ogg"


def _extract_message_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


class _StatusTicker:
    """Display an in-place elapsed timer while a blocking API call runs."""

    _FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

    def __init__(self, message: str) -> None:
        self.message = message
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._start = 0.0
        self._is_tty = sys.stdout.isatty()

    def _run(self) -> None:
        idx = 0
        while not self._stop.wait(0.2):
            elapsed = time.monotonic() - self._start
            frame = self._FRAMES[idx % len(self._FRAMES)]
            sys.stdout.write(f"\r{frame} {self.message} ({elapsed:.0f}s)")
            sys.stdout.flush()
            idx += 1

    def __enter__(self) -> _StatusTicker:
        self._start = time.monotonic()
        if self._is_tty:
            sys.stdout.write(f"{self._FRAMES[0]} {self.message} (0s)")
            sys.stdout.flush()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        else:
            print(f"{self.message}...", flush=True)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        elapsed = time.monotonic() - self._start
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=1.0)
            status = "✗" if exc_type else "✓"
            sys.stdout.write(f"\r\033[K{status} {self.message} ({elapsed:.1f}s)\n")
            sys.stdout.flush()
        elif exc_type is None:
            print(f"Done ({elapsed:.1f}s).", flush=True)


def format_cost(amount_usd: float) -> str:
    """Format a USD cost with enough precision for small API calls."""
    if 0 < amount_usd < 0.0001:
        return f"${amount_usd:.6f}"
    return f"${amount_usd:.4f}"


class _CostTracker:
    """Accumulate OpenRouter usage.cost across API calls."""

    def __init__(self) -> None:
        self.total_usd = 0.0
        self.total_calls = 0
        self.reported_calls = 0
        self.cached_chunks = 0

    def record(self, usage: object) -> None:
        self.total_calls += 1
        if isinstance(usage, dict):
            cost = usage.get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                self.total_usd += float(cost)
                self.reported_calls += 1

    def summary(self) -> str | None:
        if self.reported_calls == 0:
            return None
        label = "Total cost (this run)" if self.cached_chunks else "Total cost"
        text = f"{label}: {format_cost(self.total_usd)}"
        if self.reported_calls < self.total_calls:
            text += f" ({self.reported_calls}/{self.total_calls} calls reported cost)"
        return text


class _EmptyResponseError(RuntimeError):
    """Raised when OpenRouter returns a choice with no extractable message text."""

    def __init__(
        self,
        message: str,
        *,
        finish_reason: str | None = None,
        native_finish_reason: str | None = None,
        reasoning_tokens: int | None = None,
    ) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason
        self.native_finish_reason = native_finish_reason
        self.reasoning_tokens = reasoning_tokens

    @property
    def is_content_filter(self) -> bool:
        return (
            self.finish_reason == "content_filter"
            or str(self.native_finish_reason or "").upper() == "SAFETY"
        )


def _format_empty_response_details(
    data: dict[str, object],
    choice: dict[str, object],
    message: dict[str, object],
) -> tuple[str, int | None]:
    finish_reason = choice.get("finish_reason")
    native_reason = choice.get("native_finish_reason")
    details = [f"finish_reason={finish_reason!r}"]
    if native_reason is not None:
        details.append(f"native_finish_reason={native_reason!r}")
    provider = data.get("provider")
    if provider:
        details.append(f"provider={provider!r}")
    gen_id = data.get("id")
    if gen_id:
        details.append(f"id={gen_id!r}")

    reasoning_tokens: int | None = None
    usage = data.get("usage")
    if isinstance(usage, dict):
        usage_parts = [
            f"prompt={usage.get('prompt_tokens')}",
            f"completion={usage.get('completion_tokens')}",
        ]
        comp_details = usage.get("completion_tokens_details")
        if isinstance(comp_details, dict) and comp_details.get("reasoning_tokens") is not None:
            rt = comp_details.get("reasoning_tokens")
            if isinstance(rt, int):
                reasoning_tokens = rt
            usage_parts.append(f"reasoning={rt}")
        details.append(f"usage=({', '.join(usage_parts)})")

    if message:
        details.append(f"message_keys={sorted(message.keys())!r}")
        raw_content = message.get("content")
        if isinstance(raw_content, list):
            details.append(f"content_type=list(len={len(raw_content)})")
        elif raw_content is not None and raw_content != "":
            details.append(f"content_type={type(raw_content).__name__}")
        for key in ("reasoning", "reasoning_content"):
            val = message.get(key)
            if isinstance(val, str) and val:
                details.append(f"{key}_len={len(val)}")
        reasoning_details = message.get("reasoning_details")
        if isinstance(reasoning_details, list) and reasoning_details:
            details.append(f"reasoning_details=list(len={len(reasoning_details)})")

    return ", ".join(details), reasoning_tokens


def call_openrouter(
    api_key: str,
    model: str,
    messages: list[dict[str, object]],
    max_tokens: int = MAX_OUTPUT_TOKENS,
    reasoning: dict[str, object] | None = None,
    cost_tracker: _CostTracker | None = None,
) -> str:
    """Send a chat completion request to OpenRouter and return the generated text."""
    payload: dict[str, object] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if reasoning is not None:
        payload["reasoning"] = reasoning
    req = urllib.request.Request(
        OPENROUTER_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Title": "record-meeting",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        detail = raw
        try:
            err_json = json.loads(raw)
            if isinstance(err_json, dict) and "error" in err_json:
                err_obj = err_json["error"]
                if isinstance(err_obj, dict):
                    detail = err_obj.get("message", raw)
                else:
                    detail = str(err_obj)
        except json.JSONDecodeError:
            pass
        raise RuntimeError(f"OpenRouter API error (HTTP {exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to reach OpenRouter API: {exc.reason}") from exc

    if isinstance(data, dict) and data.get("error"):
        err_obj = data["error"]
        detail = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
        raise RuntimeError(f"OpenRouter API error: {detail}")

    if cost_tracker is not None and isinstance(data, dict):
        cost_tracker.record(data.get("usage"))

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("OpenRouter returned an empty response with no choices.")

    choice = choices[0]
    message = choice.get("message") or {}
    text = _extract_message_text(message.get("content")).strip()
    finish_reason = choice.get("finish_reason")

    if finish_reason == "length":
        warning = "OpenRouter stopped early because the response exceeded the max_tokens limit."
        if text:
            print(f"Warning: {warning}", file=sys.stderr)
            return text
        raise RuntimeError(warning)

    if not text:
        native_reason = choice.get("native_finish_reason")
        summary, reasoning_tokens = _format_empty_response_details(data, choice, message)
        raise _EmptyResponseError(
            f"OpenRouter returned empty text ({summary}).",
            finish_reason=finish_reason if isinstance(finish_reason, str) else None,
            native_finish_reason=native_reason if isinstance(native_reason, str) else None,
            reasoning_tokens=reasoning_tokens,
        )

    return text


def split_audio_chunks(audio_path: Path, out_dir: Path, segment_seconds: int = CHUNK_DURATION_SECONDS) -> list[Path]:
    """Split an audio file into stream-copied chunks without re-encoding."""
    pattern = out_dir / f"chunk_%03d{audio_path.suffix.lower()}"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            str(audio_path),
            "-f",
            "segment",
            "-segment_time",
            str(segment_seconds),
            "-c",
            "copy",
            str(pattern),
        ],
        check=True,
    )
    chunks = sorted(out_dir.glob(f"chunk_*{audio_path.suffix.lower()}"))
    return [c for c in chunks if c.stat().st_size > 0]


def _chunk_cache_dir(audio_path: Path) -> Path:
    return audio_path.parent / f".{audio_path.stem}-chunks"


def _prepare_cache_dir(cache_dir: Path, audio_path: Path, segment_seconds: int) -> None:
    stat = audio_path.stat()
    expected = {
        "source_size": stat.st_size,
        "source_mtime_ns": stat.st_mtime_ns,
        "segment_seconds": segment_seconds,
    }
    meta_path = cache_dir / "meta.json"
    if cache_dir.is_dir() and meta_path.is_file():
        try:
            existing = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
        if existing == expected:
            return
    if cache_dir.is_dir():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")


def _write_text_atomic(path: Path, text: str) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(path)


def _transcribe_single(
    audio_path: Path,
    audio_format: str,
    api_key: str,
    model: str,
    label: str | None = None,
    cost_tracker: _CostTracker | None = None,
) -> str:
    audio_b64 = base64.b64encode(audio_path.read_bytes()).decode("ascii")
    payload_bytes = len(audio_b64)
    target = label or str(audio_path.resolve())
    messages: list[dict[str, object]] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": TRANSCRIBE_PROMPT},
                {
                    "type": "input_audio",
                    "input_audio": {
                        "data": audio_b64,
                        "format": audio_format,
                    },
                },
            ],
        }
    ]
    status = f"Uploading & processing {target} ({format_size(payload_bytes)} payload) with {model}"
    try:
        with _StatusTicker(status):
            return call_openrouter(
                api_key=api_key,
                model=model,
                messages=messages,
                cost_tracker=cost_tracker,
            )
    except _EmptyResponseError as exc:
        if exc.is_content_filter or exc.finish_reason != "stop":
            raise
        print(
            f"Warning: {exc}\n"
            f"Retrying {target} with reasoning disabled...",
            file=sys.stderr,
        )
        retry_status = f"Retrying {target} (reasoning disabled) with {model}"
        try:
            with _StatusTicker(retry_status):
                return call_openrouter(
                    api_key=api_key,
                    model=model,
                    messages=messages,
                    reasoning={"enabled": False},
                    cost_tracker=cost_tracker,
                )
        except _EmptyResponseError:
            raise
        except RuntimeError as retry_exc:
            print(
                f"Warning: retry with reasoning disabled failed ({retry_exc}).",
                file=sys.stderr,
            )
            raise exc from retry_exc


def _transcribe_chunk_with_fallback(
    chunk_path: Path,
    audio_format: str,
    api_key: str,
    model: str,
    cache_dir: Path,
    cache_key: str,
    label: str,
    segment_seconds: int,
    depth: int = 0,
    cost_tracker: _CostTracker | None = None,
) -> str:
    cache_file = cache_dir / f"{cache_key}.txt"
    if cache_file.is_file():
        cached = cache_file.read_text(encoding="utf-8").strip()
        if cached:
            if cost_tracker is not None:
                cost_tracker.cached_chunks += 1
            print(f"• Skipping {label} (cached)")
            return cached

    try:
        text = _transcribe_single(
            chunk_path,
            audio_format,
            api_key,
            model,
            label=label,
            cost_tracker=cost_tracker,
        )
    except _EmptyResponseError as exc:
        next_seconds = max(MIN_CHUNK_SECONDS, segment_seconds // SUB_SPLIT_FACTOR)
        if not exc.is_content_filter or depth >= MAX_SPLIT_DEPTH or next_seconds >= segment_seconds:
            raise
        print(
            f"Warning: {label} was blocked by the content filter; "
            f"retrying as {next_seconds // 60}m{next_seconds % 60:02d}s sub-chunks...",
            file=sys.stderr,
        )
        with tempfile.TemporaryDirectory(prefix="recorder-subchunks-") as sub_dir:
            sub_chunks = split_audio_chunks(chunk_path, Path(sub_dir), segment_seconds=next_seconds)
            if len(sub_chunks) <= 1:
                raise
            sub_parts: list[str] = []
            for sub_idx, sub_chunk in enumerate(sub_chunks, start=1):
                sub_key = f"{cache_key}_{sub_idx:02d}"
                sub_label = f"{label} part {sub_idx}/{len(sub_chunks)} ({format_size(sub_chunk.stat().st_size)})"
                sub_parts.append(
                    _transcribe_chunk_with_fallback(
                        sub_chunk,
                        audio_format,
                        api_key,
                        model,
                        cache_dir,
                        sub_key,
                        sub_label,
                        next_seconds,
                        depth=depth + 1,
                        cost_tracker=cost_tracker,
                    )
                )
            text = "\n\n".join(sub_parts)

    _write_text_atomic(cache_file, text + "\n")
    return text


def transcribe_audio(
    audio_path: Path,
    audio_format: str,
    api_key: str,
    model: str,
    cost_tracker: _CostTracker | None = None,
) -> str:
    """Transcribe an audio file using OpenRouter, chunking large files automatically."""
    size_bytes = audio_path.stat().st_size
    if size_bytes > MAX_INLINE_AUDIO_BYTES:
        if shutil.which("ffmpeg"):
            print(
                f"Audio is {format_size(size_bytes)} (> {format_size(MAX_INLINE_AUDIO_BYTES)}); "
                f"splitting into {CHUNK_DURATION_SECONDS // 60}-minute chunks..."
            )
            cache_dir = _chunk_cache_dir(audio_path)
            _prepare_cache_dir(cache_dir, audio_path, CHUNK_DURATION_SECONDS)
            with tempfile.TemporaryDirectory(prefix="recorder-chunks-") as tmp_dir:
                chunks = split_audio_chunks(audio_path, Path(tmp_dir))
                if len(chunks) > 1:
                    parts: list[str] = []
                    try:
                        for idx, chunk in enumerate(chunks, start=1):
                            chunk_label = f"chunk {idx}/{len(chunks)} ({format_size(chunk.stat().st_size)})"
                            parts.append(
                                _transcribe_chunk_with_fallback(
                                    chunk,
                                    audio_format,
                                    api_key,
                                    model,
                                    cache_dir,
                                    f"chunk_{idx:03d}",
                                    chunk_label,
                                    CHUNK_DURATION_SECONDS,
                                    cost_tracker=cost_tracker,
                                )
                            )
                    except RuntimeError:
                        print(
                            f"Completed chunks are cached in {cache_dir}. "
                            "Re-run the command (or set OPENROUTER_MODEL) to resume.",
                            file=sys.stderr,
                        )
                        raise
                    shutil.rmtree(cache_dir, ignore_errors=True)
                    return "\n\n".join(parts)
            shutil.rmtree(cache_dir, ignore_errors=True)
        else:
            print(
                f"Warning: audio is {format_size(size_bytes)} and ffmpeg is unavailable for chunking; "
                "sending as a single request.",
                file=sys.stderr,
            )

    return _transcribe_single(
        audio_path,
        audio_format,
        api_key,
        model,
        cost_tracker=cost_tracker,
    )


def summarize_transcript(
    transcript: str,
    api_key: str,
    model: str,
    cost_tracker: _CostTracker | None = None,
) -> str:
    """Generate a focused markdown summary and action items from a transcript."""
    messages: list[dict[str, object]] = [
        {
            "role": "user",
            "content": SUMMARY_PROMPT_TEMPLATE.format(transcript=transcript),
        }
    ]
    with _StatusTicker(f"Generating summary with {model}"):
        return call_openrouter(
            api_key=api_key,
            model=model,
            messages=messages,
            cost_tracker=cost_tracker,
        )


def commit_and_push_outputs(original_name: str, text_files: list[Path]) -> None:
    """If the output folder is inside a git repo, commit text outputs and try to push."""
    if not text_files or not shutil.which("git"):
        return

    output_dir = text_files[0].resolve().parent
    probe = subprocess.run(
        ["git", "-C", str(output_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        return

    repo_root = Path(probe.stdout.strip())
    file_args = [str(path.resolve()) for path in text_files]

    add_proc = subprocess.run(
        ["git", "-C", str(repo_root), "add", "--", *file_args],
        capture_output=True,
        text=True,
    )
    if add_proc.returncode != 0:
        detail = (add_proc.stderr or add_proc.stdout).strip()
        print(f"Warning: git add failed ({detail}).", file=sys.stderr)
        return

    diff_proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--cached", "--quiet", "--", *file_args],
        capture_output=True,
        text=True,
    )
    if diff_proc.returncode == 0:
        return

    commit_msg = f"added {original_name}"
    commit_proc = subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-m", commit_msg, "--", *file_args],
        capture_output=True,
        text=True,
    )
    if commit_proc.returncode != 0:
        detail = (commit_proc.stderr or commit_proc.stdout).strip()
        print(f"Warning: git commit failed ({detail}).", file=sys.stderr)
        return

    push_proc = subprocess.run(
        ["git", "-C", str(repo_root), "push"],
        capture_output=True,
        text=True,
    )
    if push_proc.returncode == 0:
        print(f"\nCommitted and pushed: {commit_msg}")
    else:
        print(f"\nCommitted: {commit_msg}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Record a meeting, transcribe it with OpenRouter, and generate a summary."
    )
    parser.add_argument(
        "--transcribe",
        "-t",
        metavar="FILE",
        help="Skip recording and transcribe/summarize an existing audio or video file.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = get_api_key()
    model = get_model()

    if args.transcribe:
        input_path = Path(args.transcribe).expanduser().resolve()
        if not input_path.is_file():
            print(f"Error: File not found: {input_path}", file=sys.stderr)
            return 1
        if not api_key:
            print(
                "Error: OPENROUTER_API_KEY environment variable is not set. "
                "Cannot transcribe.",
                file=sys.stderr,
            )
            return 1
        audio_path, audio_format = prepare_audio(input_path)
        original_name = input_path.name
    else:
        if not api_key:
            print(
                "Warning: OPENROUTER_API_KEY is not set. "
                "Recording will proceed, but transcription will be skipped afterward.",
                file=sys.stderr,
            )
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output_path = RECORDINGS_DIR / f"{timestamp}-meeting.ogg"
        try:
            audio_path = record_meeting(output_path)
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        print(f"\nSaved recording: {audio_path}")
        if not api_key:
            print(
                "\nError: OPENROUTER_API_KEY environment variable is not set; "
                "skipping transcription and summary.",
                file=sys.stderr,
            )
            print(
                f"To transcribe later, run: record --transcribe {audio_path}",
                file=sys.stderr,
            )
            return 1
        audio_format = "ogg"
        original_name = audio_path.name

    transcript_path = audio_path.with_suffix(".txt")
    summary_path = audio_path.with_name(f"{audio_path.stem}-summary.md")

    cost_tracker = _CostTracker()
    try:
        transcript = transcribe_audio(audio_path, audio_format, api_key, model, cost_tracker=cost_tracker)
        transcript_path.write_text(transcript + "\n", encoding="utf-8")
        print(f"Saved transcript: {transcript_path.resolve()}")

        summary = summarize_transcript(transcript, api_key, model, cost_tracker=cost_tracker)
        summary_path.write_text(summary + "\n", encoding="utf-8")
        print(f"Saved summary: {summary_path.resolve()}")
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        cost_summary = cost_tracker.summary()
        if cost_summary:
            print(cost_summary, file=sys.stderr)
        return 1

    print("\nFiles created:")
    print_file_entry("Recording", audio_path)
    print_file_entry("Transcript", transcript_path)
    print_file_entry("Summary", summary_path)
    cost_summary = cost_tracker.summary()
    if cost_summary:
        print(f"\n{cost_summary}")
    commit_and_push_outputs(original_name, [transcript_path, summary_path])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
