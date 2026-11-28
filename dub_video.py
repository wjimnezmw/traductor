#!/usr/bin/env python3
"""Generate Latin American Spanish dubbing synced to SRT timings and mux as 2nd audio."""

from __future__ import annotations

import argparse
import asyncio
import re
import shutil
import tempfile
from pathlib import Path

from srt_translate import parse_srt
from video_to_srt import ensure_ffmpeg_on_path
from winproc import hidden_run
from pathsafety import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, require_file

VOICES = {
    "mujer": "es-MX-DaliaNeural",
    "hombre": "es-MX-JorgeNeural",
}

SAMPLE_RATE = 16000


def srt_timestamp_to_seconds(value: str) -> float:
    hours, minutes, rest = value.split(":")
    seconds, millis = rest.split(",")
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(millis) / 1000.0
    )


def find_ffprobe(ffmpeg_exe: str) -> str:
    ffmpeg_path = Path(ffmpeg_exe)
    candidate = ffmpeg_path.with_name(
        ffmpeg_path.name.replace("ffmpeg", "ffprobe")
    )
    if candidate.exists():
        return str(candidate)
    which = shutil.which("ffprobe")
    if which:
        return which
    raise FileNotFoundError(
        "ffprobe not found. Install FFmpeg full build (includes ffprobe)."
    )


def run_cmd(cmd: list[str]) -> None:
    result = hidden_run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            "Command failed:\n"
            + " ".join(cmd)
            + "\n\n"
            + "\n".join(tail.splitlines()[-20:])
        )


def probe_duration(path: Path, ffprobe_exe: str) -> float:
    cmd = [
        ffprobe_exe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    result = hidden_run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {result.stderr.strip()}")
    return float(result.stdout.strip())


def make_silence(path: Path, duration: float, ffmpeg_exe: str) -> None:
    duration = max(duration, 0.01)
    run_cmd(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r={SAMPLE_RATE}:cl=mono",
            "-t",
            f"{duration:.3f}",
            "-acodec",
            "pcm_s16le",
            str(path),
        ]
    )


def atempo_filter(speed: float) -> str:
    """Build an atempo chain (each filter only accepts 0.5..2.0)."""
    if speed <= 0:
        raise ValueError("speed must be > 0")
    filters: list[str] = []
    remaining = speed
    # Speed up or slow down by chaining.
    while remaining > 2.0 + 1e-6:
        filters.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5 - 1e-6:
        filters.append("atempo=0.5")
        remaining /= 0.5
    filters.append(f"atempo={remaining:.5f}")
    return ",".join(filters)


def fit_wav_to_duration(
    src: Path,
    dst: Path,
    target_duration: float,
    ffmpeg_exe: str,
    ffprobe_exe: str,
    *,
    max_speed: float = 1.35,
    min_speed: float = 0.92,
) -> None:
    """Time-stretch / pad so output lasts target_duration without chopping speech.

    If the clip is longer than the window, speed up enough to fit the *whole*
    phrase when possible (instead of trimming the ending).
    """
    target_duration = max(target_duration, 0.05)
    actual = probe_duration(src, ffprobe_exe)
    if actual <= 0.01:
        make_silence(dst, target_duration, ffmpeg_exe)
        return

    ratio = actual / target_duration
    if 0.94 <= ratio <= 1.06:
        filter_complex = f"apad,atrim=0:{target_duration:.3f},asetpts=PTS-STARTPTS"
        run_cmd(
            [
                ffmpeg_exe,
                "-hide_banner",
                "-y",
                "-i",
                str(src),
                "-af",
                filter_complex,
                "-acodec",
                "pcm_s16le",
                "-ar",
                str(SAMPLE_RATE),
                "-ac",
                "1",
                str(dst),
            ]
        )
        return

    if ratio < 1.0:
        # Shorter than window: slow a bit, then pad.
        speed = max(min_speed, ratio)
        af = (
            f"{atempo_filter(speed)},"
            f"apad,atrim=0:{target_duration:.3f},asetpts=PTS-STARTPTS"
        )
    elif ratio <= max_speed:
        # Longer: speed up exactly to fit the full phrase (no cut).
        speed = ratio
        af = (
            f"{atempo_filter(speed)},"
            f"atrim=0:{target_duration:.3f},asetpts=PTS-STARTPTS"
        )
    else:
        # Extremely long: speed to max, then soft-fade/trim leftover.
        speed = max_speed
        af = (
            f"{atempo_filter(speed)},"
            f"afade=t=out:st={max(target_duration - 0.12, 0):.3f}:d=0.12,"
            f"apad,atrim=0:{target_duration:.3f},asetpts=PTS-STARTPTS"
        )

    run_cmd(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-i",
            str(src),
            "-af",
            af,
            "-acodec",
            "pcm_s16le",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            str(dst),
        ]
    )


def estimate_rate_percent(text: str, target_duration: float) -> int:
    """Keep Edge-TTS near natural pace; only tiny rate tweaks."""
    chars = max(len(re.sub(r"\s+", " ", text.strip())), 1)
    natural = chars / 12.5
    if target_duration <= 0.05:
        return 0
    speed = natural / target_duration
    rate = int(round((speed - 1.0) * 100))
    return max(-10, min(15, rate))


def sanitize_tts_text(text: str) -> str:
    """Clean subtitle text so Edge-TTS accepts it more reliably."""
    cleaned = " ".join(text.replace("\u00a0", " ").split())
    cleaned = re.sub(r"[<>{}[\]|\\^~]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def soften_punctuation_for_tts(text: str) -> str:
    """Reduce long Edge-TTS pauses at commas/periods so phrases can finish.

    Neural voices treat ``,`` / ``.`` as heavy prosody breaks; in short subtitle
    windows that makes speech overrun and get cut off by the next cue.
    """
    t = sanitize_tts_text(text)
    if not t:
        return t

    t = t.replace("...", " ").replace("…", " ")
    t = t.replace("—", " ").replace("–", " ").replace("-", " ")
    # Protect decimals like 3.5
    t = re.sub(r"(?<=\d)\.(?=\d)", "DECIMALDOT", t)
    # Commas / colons / semicolons: keep flow, no full pause.
    t = re.sub(r"\s*[,:;]+\s*", " ", t)
    # Sentence enders become a short space instead of a long stop.
    t = re.sub(r"[.!?¡¿]+", " ", t)
    t = t.replace("DECIMALDOT", ".")
    # Quotes / brackets also add hesitation in some voices.
    t = re.sub(r"[\"'«»“”‘’\(\)\[\]{}]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,.;:!?")
    return t


async def _edge_save(text: str, voice: str, out_mp3: Path, rate_percent: int) -> None:
    import edge_tts

    if out_mp3.exists():
        out_mp3.unlink()
    rate = f"{rate_percent:+d}%"
    communicate = edge_tts.Communicate(text, voice, rate=rate)
    await communicate.save(str(out_mp3))
    if not out_mp3.exists() or out_mp3.stat().st_size < 64:
        raise RuntimeError("No audio was received. Please verify that your parameters are correct.")


async def synth_cue_edge(
    text: str,
    voice: str,
    out_mp3: Path,
    rate_percent: int,
    log=print,
) -> bool:
    """Synthesize one cue with retries and safer rate fallbacks.

    Returns True on success, False if all attempts failed.
    """
    text = sanitize_tts_text(text)
    if not text:
        return False

    # Prefer natural rate first; only tiny alternatives if Edge rejects it.
    candidates: list[int] = []
    for value in (0, rate_percent, 5, -5, 10):
        value = max(-10, min(15, int(value)))
        if value not in candidates:
            candidates.append(value)

    last_error: Exception | None = None
    for attempt, rate in enumerate(candidates, start=1):
        try:
            await _edge_save(text, voice, out_mp3, rate)
            return True
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            msg = str(exc)
            log(f"    TTS intento {attempt}/{len(candidates)} (rate {rate:+d}%) fallo: {msg}")
            # Back off: Edge rate-limits during long dubbing jobs.
            await asyncio.sleep(min(1.0 * attempt, 4.0))

    if last_error is not None:
        log(f"    TTS agoto reintentos: {last_error}")
    return False


def mp3_to_wav(mp3: Path, wav: Path, ffmpeg_exe: str) -> None:
    run_cmd(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-i",
            str(mp3),
            "-acodec",
            "pcm_s16le",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            str(wav),
        ]
    )


def concat_wavs(parts: list[Path], output: Path, ffmpeg_exe: str, work: Path) -> None:
    list_file = work / "concat.txt"
    lines = []
    for part in parts:
        # ffmpeg concat demuxer needs escaped single quotes on Windows paths.
        escaped = str(part.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run_cmd(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-acodec",
            "pcm_s16le",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            str(output),
        ]
    )


def find_latam_srt(video_path: Path) -> Path:
    """Prefer Spanish LatAm SRT next to the video."""
    stem = video_path.with_suffix("")
    candidates = [
        video_path.with_suffix(".srt"),
        Path(f"{stem}.es-LATAM.srt"),
        Path(f"{stem}.es.srt"),
    ]
    for path in candidates:
        if path.is_file():
            # Skip obvious original-only English dumps if .original exists and
            # this file is named .original.srt
            if path.name.endswith(".original.srt"):
                continue
            return path
    raise FileNotFoundError(
        f"No se encontró subtítulo LatAm para: {video_path.name}\n"
        f"Busqué: {', '.join(p.name for p in candidates)}"
    )


def mux_second_audio(
    video_path: Path,
    dub_wav: Path,
    output_path: Path,
    ffmpeg_exe: str,
) -> None:
    """Keep original video+audio and add dubbing as a second audio track."""
    try:
        run_cmd(
            [
                ffmpeg_exe,
                "-hide_banner",
                "-y",
                "-i",
                str(video_path),
                "-i",
                str(dub_wav),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a:0",
                "copy",
                "-c:a:1",
                "aac",
                "-b:a:1",
                "192k",
                "-metadata:s:a:0",
                "language=und",
                "-metadata:s:a:0",
                "title=Original",
                "-metadata:s:a:1",
                "language=spa",
                "-metadata:s:a:1",
                "title=Español LatAm",
                "-shortest",
                str(output_path),
            ]
        )
    except RuntimeError as exc:
        msg = str(exc).lower()
        if any(
            token in msg
            for token in (
                "permission denied",
                "access is denied",
                "being used by another",
                "cannot open",
                "error opening output",
                "permission",
            )
        ):
            raise RuntimeError(
                "No se pudo escribir el video de salida (¿está abierto en un "
                "reproductor?). Ciérralo y usa el botón "
                "'Insertar audio al video'."
            ) from exc
        raise


def find_dub_wav(video_path: Path, voice_gender: str | None = None) -> Path:
    """Find an existing LatAm dub WAV next to the video."""
    video_path = video_path.resolve()
    stem = video_path.stem
    ordered: list[Path] = []
    if voice_gender:
        gender = voice_gender.lower().strip()
        ordered.append(video_path.with_name(f"{stem}.latam_{gender}.wav"))
    ordered.extend(
        [
            video_path.with_name(f"{stem}.latam_mujer.wav"),
            video_path.with_name(f"{stem}.latam_hombre.wav"),
        ]
    )
    seen: set[Path] = set()
    for path in ordered:
        if path in seen:
            continue
        seen.add(path)
        if path.is_file() and path.stat().st_size > 0:
            return path
    raise FileNotFoundError(
        f"No se encontró audio de doblaje para: {video_path.name}\n"
        f"Busqué archivos como: {stem}.latam_mujer.wav / {stem}.latam_hombre.wav"
    )


def insert_dub_audio(
    video_path: Path,
    *,
    wav_path: Path | None = None,
    voice_gender: str | None = None,
    output_path: Path | None = None,
    modify_original: bool = False,
    log=print,
) -> Path:
    """Mux an already generated dub WAV into the video as second audio track.

    If modify_original=True, writes the 2-track video back onto the original
    file name after creating a ``.bak`` backup.
    """
    video_path = require_file(video_path, allowed_suffixes=VIDEO_EXTENSIONS)
    wav_path = (wav_path or find_dub_wav(video_path, voice_gender))
    wav_path = require_file(wav_path, allowed_suffixes=AUDIO_EXTENSIONS)

    gender = (voice_gender or "mujer").lower().strip()
    name = wav_path.name.lower()
    if "latam_hombre" in name:
        gender = "hombre"
    elif "latam_mujer" in name:
        gender = "mujer"

    ffmpeg_exe = ensure_ffmpeg_on_path()

    if modify_original:
        backup = video_path.with_name(f"{video_path.stem}.bak{video_path.suffix}")
        if not backup.exists():
            shutil.copy2(video_path, backup)
            log(f"Respaldo del original: {backup.name}")
        else:
            log(f"Usando respaldo existente: {backup.name}")
        source_video = backup
        output_path = video_path
    else:
        source_video = video_path
        if output_path is None:
            output_path = video_path.with_name(f"{video_path.stem}.latam_{gender}.mp4")
        else:
            output_path = output_path.resolve()

    temp_out = output_path.with_name(f"{output_path.stem}.tmp{output_path.suffix}")

    log(f"Video fuente: {source_video.name}")
    log(f"Audio: {wav_path.name}")
    log(f"Salida: {output_path.name}")
    log("Insertando audio como segunda pista...")

    if temp_out.exists():
        try:
            temp_out.unlink()
        except OSError:
            pass

    mux_second_audio(source_video, wav_path, temp_out, ffmpeg_exe)

    try:
        if output_path.exists() and output_path.resolve() != temp_out.resolve():
            # On Windows, replacing an open file fails; try unlink first.
            try:
                output_path.unlink()
            except OSError:
                pass
        temp_out.replace(output_path)
        final_path = output_path
    except OSError:
        log(
            f"No se pudo reemplazar {output_path.name} (probablemente está abierto)."
        )
        log(f"El video doblado quedó como: {temp_out.name}")
        final_path = temp_out

    log(f"Listo: {final_path}")
    return final_path


def build_dubbed_video(
    video_path: Path,
    *,
    srt_path: Path | None = None,
    voice_gender: str = "mujer",
    output_path: Path | None = None,
    modify_original: bool = False,
    log=print,
) -> Path:
    """Create LatAm TTS dubbing synced to SRT and mux as second audio track."""
    video_path = require_file(video_path, allowed_suffixes=VIDEO_EXTENSIONS)

    gender = voice_gender.lower().strip()
    if gender not in VOICES:
        raise ValueError(f"voice_gender must be one of: {', '.join(VOICES)}")

    voice = VOICES[gender]
    srt_path = (srt_path or find_latam_srt(video_path)).resolve()
    cues = parse_srt(srt_path.read_text(encoding="utf-8"))
    if output_path is None and not modify_original:
        output_path = video_path.with_name(f"{video_path.stem}.latam_{gender}.mp4")
    elif output_path is not None:
        output_path = output_path.resolve()

    ffmpeg_exe = ensure_ffmpeg_on_path()
    ffprobe_exe = find_ffprobe(ffmpeg_exe)
    video_duration = probe_duration(video_path, ffprobe_exe)

    # Pre-compute next cue starts so we can borrow silence gaps instead of rushing.
    starts = [srt_timestamp_to_seconds(c.start) for c in cues]
    ends = [srt_timestamp_to_seconds(c.end) for c in cues]

    log(f"Video: {video_path.name} ({video_duration:.1f}s)")
    log(f"SRT: {srt_path.name} ({len(cues)} cues)")
    log(f"Voz: {gender} ({voice})")
    log("Modo tiempo: voz natural (acelera poco; usa silencios entre frases)")

    with tempfile.TemporaryDirectory(prefix="dub_") as tmp:
        work = Path(tmp)
        parts: list[Path] = []
        cursor = 0.0
        failed_cues = 0

        async def process_cues() -> None:
            nonlocal cursor, failed_cues

            for i, cue in enumerate(cues):
                idx = i + 1
                text = soften_punctuation_for_tts(cue.text)
                start = starts[i]
                end = ends[i]
                next_start = starts[i + 1] if i + 1 < len(starts) else video_duration
                if end <= start or not text:
                    continue
                if start < cursor:
                    start = cursor
                if end <= start:
                    continue

                gap = start - cursor
                if gap > 0.001:
                    silence_path = work / f"silence_{idx:04d}.wav"
                    make_silence(silence_path, gap, ffmpeg_exe)
                    parts.append(silence_path)

                cue_window = max(end - start, 0.05)
                # Leave a tiny cushion so the next cue can start cleanly.
                max_window = max(next_start - start - 0.06, cue_window)

                mp3_path = work / f"tts_{idx:04d}.mp3"
                raw_wav = work / f"tts_{idx:04d}_raw.wav"
                fitted_wav = work / f"tts_{idx:04d}_fit.wav"

                log(
                    f"  [{idx}/{len(cues)}] {cue.start} -> {cue.end} "
                    f"(ventana {cue_window:.2f}s, max {max_window:.2f}s)"
                )

                # Natural pace + softened punctuation (fewer comma/period pauses).
                ok = await synth_cue_edge(text, voice, mp3_path, 0, log=log)
                if not ok:
                    failed_cues += 1
                    log("    aviso: silencio en este cue")
                    make_silence(fitted_wav, cue_window, ffmpeg_exe)
                    parts.append(fitted_wav)
                    cursor = start + cue_window
                    if idx % 5 == 0 or idx == len(cues):
                        log(f"  Progreso doblaje: {idx}/{len(cues)}")
                    await asyncio.sleep(0.2)
                    continue

                mp3_to_wav(mp3_path, raw_wav, ffmpeg_exe)
                actual = probe_duration(raw_wav, ffprobe_exe)

                # If punctuation pauses still made it too long, retry a bit faster.
                if actual > max_window * 1.05:
                    need_rate = int(round((actual / max_window - 1.0) * 100))
                    need_rate = max(5, min(20, need_rate))
                    log(
                        f"    re-sintesis fluida rate {need_rate:+d}% "
                        f"(era {actual:.2f}s > {max_window:.2f}s)"
                    )
                    ok2 = await synth_cue_edge(
                        text, voice, mp3_path, need_rate, log=log
                    )
                    if ok2:
                        mp3_to_wav(mp3_path, raw_wav, ffmpeg_exe)
                        actual = probe_duration(raw_wav, ffprobe_exe)

                if actual <= cue_window * 1.05:
                    fit_to = cue_window
                    note = "natural+pad"
                elif actual <= max_window:
                    fit_to = min(actual, max_window)
                    note = "natural+gap"
                else:
                    fit_to = max_window
                    note = "ajuste para terminar frase"
                log(f"    TTS {actual:.2f}s -> usa {fit_to:.2f}s ({note})")

                fit_wav_to_duration(
                    raw_wav,
                    fitted_wav,
                    fit_to,
                    ffmpeg_exe,
                    ffprobe_exe,
                    max_speed=1.35,
                    min_speed=0.92,
                )
                parts.append(fitted_wav)
                cursor = start + fit_to

                if idx % 5 == 0 or idx == len(cues):
                    log(f"  Progreso doblaje: {idx}/{len(cues)}")
                await asyncio.sleep(0.12)

        asyncio.run(process_cues())

        if cursor < video_duration - 0.01:
            tail = work / "silence_tail.wav"
            make_silence(tail, video_duration - cursor, ffmpeg_exe)
            parts.append(tail)

        if not parts:
            raise RuntimeError("No se generó audio de doblaje (SRT vacío?).")

        if failed_cues:
            log(f"Aviso: {failed_cues} cue(s) sin voz (reemplazados por silencio).")

        dub_wav = work / "dub_full.wav"
        log("Montando pista de doblaje...")
        concat_wavs(parts, dub_wav, ffmpeg_exe, work)

        dub_copy = video_path.with_name(f"{video_path.stem}.latam_{gender}.wav")
        shutil.copy2(dub_wav, dub_copy)
        log(f"Pista WAV: {dub_copy.name}")

        try:
            final_path = insert_dub_audio(
                video_path,
                wav_path=dub_copy,
                voice_gender=gender,
                output_path=output_path,
                modify_original=modify_original,
                log=log,
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"{exc}\n\n"
                f"El audio ya está guardado en:\n{dub_copy}\n\n"
                "Cierra el video/reproductor y usa el botón "
                "'Insertar audio al video'."
            ) from exc

    log(f"Video con doblaje: {final_path}")
    return final_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dub a video to LatAm Spanish TTS synced to an .srt timeline."
    )
    parser.add_argument("video", type=Path, help="Input video path")
    parser.add_argument(
        "--srt",
        type=Path,
        default=None,
        help="LatAm .srt path (default: auto-detect next to video)",
    )
    parser.add_argument(
        "--voice",
        choices=sorted(VOICES.keys()),
        default="mujer",
        help="TTS voice gender (default: mujer)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output video path",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        build_dubbed_video(
            args.video,
            srt_path=args.srt,
            voice_gender=args.voice,
            output_path=args.output,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
