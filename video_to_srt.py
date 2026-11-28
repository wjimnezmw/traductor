#!/usr/bin/env python3
"""
Transcribe a video to SubRip (.srt) using openai-whisper.

Looks for a video in the script folder if none is passed as argument.
Requires FFmpeg (system PATH or the imageio-ffmpeg package).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from shutil import which

import whisper
from whisper.utils import get_writer

from winproc import hidden_run
from pathsafety import require_dir, require_file

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".wmv", ".flv"}
SCRIPT_DIR = Path(__file__).resolve().parent


def find_ffmpeg() -> str:
    """Return an FFmpeg executable path (system or imageio-ffmpeg)."""
    system = which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001
        raise FileNotFoundError(
            "FFmpeg not found. Install it on PATH or: pip install imageio-ffmpeg"
        ) from exc


def ensure_ffmpeg_on_path() -> str:
    """Expose an executable named ffmpeg so Whisper's subprocess can find it."""
    ffmpeg_exe = Path(find_ffmpeg()).resolve()
    if ffmpeg_exe.name.lower() in {"ffmpeg", "ffmpeg.exe"}:
        shim_dir = ffmpeg_exe.parent
        usable = ffmpeg_exe
    else:
        shim_dir = SCRIPT_DIR / ".ffmpeg_shim"
        shim_dir.mkdir(exist_ok=True)
        usable = shim_dir / "ffmpeg.exe"
        if not usable.exists() or usable.stat().st_size != ffmpeg_exe.stat().st_size:
            try:
                if usable.exists():
                    usable.unlink()
                os.link(ffmpeg_exe, usable)
            except OSError:
                shutil.copy2(ffmpeg_exe, usable)

    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    shim_dir_str = str(shim_dir)
    if shim_dir_str not in path_parts:
        os.environ["PATH"] = shim_dir_str + os.pathsep + os.environ.get("PATH", "")
    return str(usable)


def find_videos_in_folder(folder: Path, *, recursive: bool = False) -> list[Path]:
    """Return sorted video files inside a folder."""
    folder = require_dir(folder)

    if recursive:
        candidates = folder.rglob("*")
    else:
        candidates = folder.iterdir()

    videos = sorted(
        p for p in candidates if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    )
    return videos


def find_video_in_folder(folder: Path) -> Path:
    videos = find_videos_in_folder(folder)
    if not videos:
        raise FileNotFoundError(f"No video found in: {folder}")
    if len(videos) > 1:
        names = ", ".join(v.name for v in videos)
        print(f"Several videos found; using the first: {videos[0].name}")
        print(f"  ({names})")
    return videos[0]


def extract_audio(video_path: Path, audio_path: Path, ffmpeg_exe: str) -> None:
    """Extract mono 16 kHz WAV from video with FFmpeg.

    Tries several strategies because some videos have damaged AAC frames or
    unusual channel layouts (e.g. misreported multi-channel audio) that break
    a plain ``-ac 1`` rematrix.
    """
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    common_head = [
        ffmpeg_exe,
        "-hide_banner",
        "-y",
        "-fflags",
        "+discardcorrupt+genpts",
        "-err_detect",
        "ignore_err",
        "-i",
        str(video_path),
        "-vn",
        "-map",
        "0:a:0?",
    ]
    common_tail = [
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        str(audio_path),
    ]

    # Ordered from preferred to last-resort.
    strategies: list[tuple[str, list[str]]] = [
        (
            "pan first channel to mono",
            [*common_head, "-af", "pan=mono|c0=c0", *common_tail],
        ),
        (
            "aformat mono layout",
            [
                *common_head,
                "-af",
                "aformat=sample_fmts=s16:channel_layouts=mono",
                *common_tail,
            ],
        ),
        (
            "force stereo then mono",
            [*common_head, "-ac", "2", "-af", "pan=mono|c0=0.5*c0+0.5*c1", *common_tail],
        ),
        (
            "any audio stream, first channel",
            [
                ffmpeg_exe,
                "-hide_banner",
                "-y",
                "-fflags",
                "+discardcorrupt+genpts",
                "-err_detect",
                "ignore_err",
                "-i",
                str(video_path),
                "-vn",
                "-af",
                "pan=mono|c0=c0",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                str(audio_path),
            ],
        ),
    ]

    errors: list[str] = []
    for name, cmd in strategies:
        if audio_path.exists():
            audio_path.unlink()
        result = hidden_run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and audio_path.exists() and audio_path.stat().st_size > 0:
            return
        detail = (result.stderr or result.stdout or "").strip()
        # Keep the most relevant lines only.
        tail = "\n".join(detail.splitlines()[-12:]) if detail else "(empty)"
        errors.append(f"[{name}] exit={result.returncode}\n{tail}")

    raise RuntimeError(
        "FFmpeg failed to extract audio after several strategies.\n"
        "Common causes: corrupted AAC track or unusual channel layout.\n\n"
        + "\n\n".join(errors)
    )


def create_subtitles(
    video_path: Path,
    *,
    output: Path | None = None,
    model_name: str = "base",
    language: str | None = None,
    keep_audio: bool = False,
    device: str | None = None,
    translate_latam: bool = True,
    keep_original: bool = True,
    model=None,
    log=print,
) -> Path:
    """Extract audio from a video and write an .srt file.

    When translate_latam is True, also writes a Latin American Spanish .srt and
    returns that path as the primary result.
    """
    from srt_translate import translate_srt_to_latam

    video_path = require_file(video_path, allowed_suffixes=VIDEO_EXTENSIONS)

    output_srt = (output.resolve() if output is not None else video_path.with_suffix(".srt"))
    output_srt.parent.mkdir(parents=True, exist_ok=True)

    audio_path = video_path.with_suffix(".wav")
    log(f"Video: {video_path.name}")
    log(f"Extracting audio -> {audio_path.name}")
    ffmpeg_exe = ensure_ffmpeg_on_path()
    extract_audio(video_path, audio_path, ffmpeg_exe)

    if model is None:
        log(f"Loading Whisper model '{model_name}'...")
        model = whisper.load_model(model_name, device=device)

    log(f"Transcribing {audio_path.name}...")
    result = model.transcribe(
        str(audio_path),
        language=language,
        verbose=False,
    )

    writer = get_writer("srt", str(output_srt.parent))
    writer(
        result,
        str(audio_path),
        {
            "max_line_width": None,
            "max_line_count": None,
            "highlight_words": False,
        },
    )

    written = output_srt.parent / f"{audio_path.stem}.srt"
    if written != output_srt and written.exists():
        written.replace(output_srt)

    if not keep_audio and audio_path.exists():
        audio_path.unlink()

    log(f"Subtítulos originales: {output_srt}")

    if not translate_latam:
        return output_srt

    if keep_original:
        original_path = output_srt.with_name(f"{output_srt.stem}.original.srt")
        output_srt.replace(original_path)
        log(f"Copia original guardada: {original_path}")
        source_for_translation = original_path
        latam_output = output_srt
    else:
        source_for_translation = output_srt
        latam_output = output_srt.with_name(f"{output_srt.stem}.es-LATAM.srt")

    return translate_srt_to_latam(
        source_for_translation,
        output=latam_output,
        log=log,
    )


def create_subtitles_batch(
    folder: Path,
    *,
    model_name: str = "base",
    language: str | None = None,
    keep_audio: bool = False,
    device: str | None = None,
    translate_latam: bool = True,
    keep_original: bool = True,
    recursive: bool = False,
    log=print,
    on_progress=None,
) -> list[tuple[Path, Path | None, Exception | None]]:
    """Process every video in a folder.

    Returns a list of (video_path, srt_path_or_None, error_or_None).
    on_progress(index, total, video_path) is called before each video.
    """
    videos = find_videos_in_folder(folder, recursive=recursive)
    if not videos:
        raise FileNotFoundError(f"No videos found in: {folder}")

    log(f"Carpeta: {folder}")
    log(f"Videos encontrados: {len(videos)}")
    for video in videos:
        log(f"  - {video.name}")

    log(f"Loading Whisper model '{model_name}' (una sola vez)...")
    model = whisper.load_model(model_name, device=device)

    results: list[tuple[Path, Path | None, Exception | None]] = []
    total = len(videos)
    for index, video_path in enumerate(videos, start=1):
        log("")
        log(f"===== [{index}/{total}] {video_path.name} =====")
        try:
            srt_path = create_subtitles(
                video_path,
                model_name=model_name,
                language=language,
                keep_audio=keep_audio,
                device=device,
                translate_latam=translate_latam,
                keep_original=keep_original,
                model=model,
                log=log,
            )
            results.append((video_path, srt_path, None))
            log(f"OK: {srt_path.name}")
        except Exception as exc:  # noqa: BLE001
            results.append((video_path, None, exc))
            log(f"ERROR en {video_path.name}: {exc}")
        if on_progress is not None:
            on_progress(index, total, video_path)

    ok = sum(1 for _, srt, err in results if err is None and srt is not None)
    log("")
    log(f"Resumen: {ok}/{total} videos procesados correctamente.")
    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract audio from a video and generate an .srt transcript with Whisper."
    )
    parser.add_argument(
        "video",
        nargs="?",
        type=Path,
        default=None,
        help="Path to the input video (default: first video in this folder)",
    )
    parser.add_argument(
        "--folder",
        type=Path,
        default=None,
        help="Process every video inside this folder",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="With --folder, also search videos in subfolders",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .srt path (default: same name as the video)",
    )
    parser.add_argument(
        "-m",
        "--model",
        default="base",
        choices=["tiny", "base", "small", "medium", "large", "large-v2", "large-v3"],
        help="Whisper model size (default: base)",
    )
    parser.add_argument(
        "-l",
        "--language",
        default=None,
        help="Language code (e.g. es, en). Auto-detect if omitted.",
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep the extracted .wav next to the video",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Torch device, e.g. cuda or cpu (default: auto)",
    )
    parser.add_argument(
        "--no-translate",
        action="store_true",
        help="Do not translate to Latin American Spanish",
    )
    parser.add_argument(
        "--no-keep-original",
        action="store_true",
        help="Do not keep a separate .original.srt file",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        common = dict(
            model_name=args.model,
            language=args.language,
            keep_audio=args.keep_audio,
            device=args.device,
            translate_latam=not args.no_translate,
            keep_original=not args.no_keep_original,
        )
        if args.folder is not None:
            create_subtitles_batch(
                args.folder.resolve(),
                recursive=args.recursive,
                **common,
            )
        else:
            video_path = (
                args.video.resolve()
                if args.video is not None
                else find_video_in_folder(SCRIPT_DIR)
            )
            create_subtitles(
                video_path,
                output=args.output,
                **common,
            )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
