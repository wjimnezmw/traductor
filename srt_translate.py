#!/usr/bin/env python3
"""Translate SubRip (.srt) files to Latin American Spanish."""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from dataclasses import dataclass
from pathlib import Path

# Common European Spanish → Latin American Spanish lexical tweaks.
_LATAM_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bordena(?:dor|dores)\b", re.I), "computadora"),
    (re.compile(r"\bm[oó]vil(?:es)?\b", re.I), "celular"),
    (re.compile(r"\bcoche(?:s)?\b", re.I), "auto"),
    (re.compile(r"\bvosotros\b", re.I), "ustedes"),
    (re.compile(r"\bvosotras\b", re.I), "ustedes"),
    (re.compile(r"\bvuestro(?:s|as)?\b", re.I), "su"),
    (re.compile(r"\baparcamiento(?:s)?\b", re.I), "estacionamiento"),
    (re.compile(r"\bnevera(?:s)?\b", re.I), "refrigerador"),
    (re.compile(r"\bgafas\b", re.I), "lentes"),
    (re.compile(r"\bzum(?:os)?\b", re.I), "jugo"),
    (re.compile(r"\bpatata(?:s)?\b", re.I), "papa"),
]

_ERROR_MARKERS = (
    "error 500",
    "server error",
    "too many requests",
    "please try again later",
    "that's an error",
    "request exception",
    "connection error",
)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


@dataclass
class SrtCue:
    index: int
    start: str
    end: str
    text: str


_CUE_RE = re.compile(
    r"(\d+)\s*\n"
    r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})\s*\n"
    r"([\s\S]*?)(?=\n\n|\Z)",
    re.MULTILINE,
)


def parse_srt(content: str) -> list[SrtCue]:
    cues: list[SrtCue] = []
    for match in _CUE_RE.finditer(content.strip() + "\n\n"):
        cues.append(
            SrtCue(
                index=int(match.group(1)),
                start=match.group(2),
                end=match.group(3),
                text=match.group(4).strip(),
            )
        )
    if not cues:
        raise ValueError("No se encontraron entradas en el archivo .srt")
    return cues


def format_srt(cues: list[SrtCue]) -> str:
    blocks = [
        f"{cue.index}\n{cue.start} --> {cue.end}\n{cue.text}\n" for cue in cues
    ]
    return "\n".join(blocks).rstrip() + "\n"


def apply_latam_style(text: str) -> str:
    result = text
    for pattern, replacement in _LATAM_REPLACEMENTS:
        result = pattern.sub(replacement, result)
    return result


def _looks_like_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _ERROR_MARKERS)


def _translate_with_openai(texts: list[str], log=print) -> list[str] | None:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    try:
        from openai import OpenAI
    except ImportError:
        log("OPENAI_API_KEY está definida, pero falta el paquete openai. Usando traductor gratis.")
        return None

    client = OpenAI(api_key=api_key)
    translated: list[str] = []
    batch_size = 20
    log("Traduciendo con OpenAI a español latinoamericano...")

    system = (
        "Eres un traductor profesional. Traduce al español latinoamericano natural "
        "(neutro, claro, estilo LatAm: ustedes, computadora, celular, etc.). "
        "Conserva el significado, el tono y los saltos de línea del texto original. "
        "No agregues explicaciones ni comillas. Si el texto ya está en español, "
        "adaptalo a español latinoamericano."
    )

    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        numbered = "\n".join(
            f"{i + 1}. {t.replace(chr(10), ' ⏎ ')}" for i, t in enumerate(batch)
        )
        response = client.chat.completions.create(
            model=os.environ.get("OPENAI_TRANSLATE_MODEL", "gpt-4o-mini"),
            temperature=0.2,
            messages=[
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": (
                        "Traduce cada línea numerada. Devuelve SOLO el mismo número de líneas, "
                        "con el mismo prefijo 'N. ':\n\n"
                        f"{numbered}"
                    ),
                },
            ],
        )
        content = (response.choices[0].message.content or "").strip()
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        parsed: list[str] = []
        for line in lines:
            cleaned = re.sub(r"^\d+\.\s*", "", line).replace(" ⏎ ", "\n").strip()
            parsed.append(cleaned)
        if len(parsed) != len(batch):
            parsed = []
            for text in batch:
                one = client.chat.completions.create(
                    model=os.environ.get("OPENAI_TRANSLATE_MODEL", "gpt-4o-mini"),
                    temperature=0.2,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": text},
                    ],
                )
                parsed.append((one.choices[0].message.content or "").strip())
        translated.extend(parsed[: len(batch)])
    return translated


def _google_gtx_translate(text: str, target: str = "es", timeout_s: float = 15.0) -> str:
    """Translate via Google's public gtx endpoint (no API key)."""
    params = urllib.parse.urlencode(
        {
            "client": "gtx",
            "sl": "auto",
            "tl": target,
            "dt": "t",
            "q": text,
        }
    )
    url = "https://translate.googleapis.com/translate_a/single?" + params
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        raw = response.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not data or not data[0]:
        raise RuntimeError("Respuesta vacía de Google Translate")
    out = "".join(part[0] for part in data[0] if part and part[0])
    if not out.strip():
        raise RuntimeError("Traducción vacía de Google Translate")
    if _looks_like_error(out):
        raise RuntimeError("Google Translate devolvió una página de error")
    return out


def _deep_translator_fallback(text: str) -> str:
    from deep_translator import GoogleTranslator, MyMemoryTranslator

    providers = [
        lambda: GoogleTranslator(source="auto", target="es").translate(text),
        lambda: MyMemoryTranslator(source="english", target="spanish").translate(text),
    ]
    last_error: Exception | None = None
    for provider in providers:
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(provider)
                result = future.result(timeout=12)
            if result and not _looks_like_error(result):
                return result
            last_error = RuntimeError("Respuesta inválida")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise RuntimeError(f"Fallback deep-translator falló: {last_error}")


def _translate_line(line: str, log=print) -> str:
    last_error: Exception | None = None
    for attempt in range(1, 5):
        try:
            return _google_gtx_translate(line, timeout_s=10.0 + attempt * 2)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, FuturesTimeout, Exception) as exc:
            last_error = exc
            time.sleep(min(1.2 * attempt, 5.0))
    # Last chance: deep-translator scrapers.
    try:
        return _deep_translator_fallback(line)
    except Exception as exc:  # noqa: BLE001
        last_error = exc
    raise RuntimeError(
        f"No se pudo traducir el texto tras varios intentos: {line!r}. "
        f"Detalle: {last_error}"
    )


def _translate_with_free_services(
    texts: list[str],
    log=print,
    *,
    keep_going_on_error: bool = True,
) -> list[str]:
    translated: list[str] = []
    failed_indexes: list[int] = []
    total = len(texts)
    log(f"Traduciendo {total} segmentos a español latinoamericano...")
    log("(Motor: Google gtx + reintentos; si uno falla, continúa.)")

    for i, text in enumerate(texts, start=1):
        if not text.strip():
            translated.append(text)
            continue
        lines = text.split("\n")
        out_lines: list[str] = []
        line_failed = False
        for line in lines:
            if not line.strip():
                out_lines.append(line)
                continue
            try:
                out_lines.append(_translate_line(line, log=log))
            except Exception as exc:  # noqa: BLE001
                line_failed = True
                log(f"  Aviso segmento {i}: {exc}")
                if keep_going_on_error:
                    out_lines.append(line)
                else:
                    raise
        translated.append("\n".join(out_lines))
        if line_failed:
            failed_indexes.append(i - 1)
        if i % 10 == 0 or i == total:
            log(f"  Progreso traducción: {i}/{total}")
        time.sleep(0.08)

    if failed_indexes:
        log(f"Reintento final de {len(failed_indexes)} segmento(s) fallidos...")
        time.sleep(2.0)
        for idx in list(failed_indexes):
            text = texts[idx]
            try:
                lines = text.split("\n")
                out_lines = [
                    line if not line.strip() else _translate_line(line, log=log)
                    for line in lines
                ]
                translated[idx] = "\n".join(out_lines)
                failed_indexes.remove(idx)
                log(f"  Recuperado segmento {idx + 1}")
            except Exception as exc:  # noqa: BLE001
                log(f"  Segmento {idx + 1} sigue sin traducir: {exc}")
            time.sleep(0.2)

    if failed_indexes:
        log(
            f"Aviso: {len(failed_indexes)} segmento(s) quedaron en idioma original. "
            "Usa 'Reanudar traducción' para intentar otra vez."
        )
    return translated


def translate_texts_to_latam(texts: list[str], log=print) -> list[str]:
    translated = _translate_with_openai(texts, log=log)
    if translated is None:
        translated = _translate_with_free_services(texts, log=log)
    return [apply_latam_style(t) for t in translated]


def translate_srt_to_latam(
    srt_path: Path,
    *,
    output: Path | None = None,
    log=print,
) -> Path:
    """Translate an .srt file to Latin American Spanish. Returns output path."""
    srt_path = srt_path.resolve()
    content = srt_path.read_text(encoding="utf-8")
    cues = parse_srt(content)
    texts = [cue.text for cue in cues]
    translated_texts = translate_texts_to_latam(texts, log=log)

    out_cues = [
        SrtCue(index=cue.index, start=cue.start, end=cue.end, text=new_text)
        for cue, new_text in zip(cues, translated_texts)
    ]

    if output is None:
        if srt_path.name.endswith(".original.srt"):
            output = srt_path.with_name(srt_path.name.replace(".original.srt", ".srt"))
        else:
            output = srt_path.with_name(f"{srt_path.stem}.es-LATAM.srt")
    else:
        output = output.resolve()

    output.write_text(format_srt(out_cues), encoding="utf-8")
    log(f"Subtítulos en español latinoamericano: {output}")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Traduce un .srt a español latinoamericano (útil para reanudar)."
    )
    parser.add_argument("srt", type=Path, help="Ruta al .srt (idealmente *.original.srt)")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Salida .srt")
    args = parser.parse_args()
    try:
        translate_srt_to_latam(args.srt, output=args.output)
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
