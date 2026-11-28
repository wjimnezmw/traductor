#!/usr/bin/env python3
"""GUI to create .srt subtitles from one video or a whole folder."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

# Hide noisy progress bars from libraries; we show our own UI progress.
os.environ.setdefault("TQDM_DISABLE", "1")

from dub_video import VOICES, build_dubbed_video, find_dub_wav, insert_dub_audio
from srt_translate import translate_srt_to_latam
from video_to_srt import (
    SCRIPT_DIR,
    VIDEO_EXTENSIONS,
    create_subtitles,
    create_subtitles_batch,
    find_videos_in_folder,
)
from winproc import patch_subprocess_no_console
from pathsafety import user_facing_error

# After imports: hide FFmpeg/Whisper console flashes under pythonw.
patch_subprocess_no_console()

MODELS = ("tiny", "base", "small", "medium", "large", "large-v2", "large-v3")
LANGUAGES = {
    "Auto-detect": None,
    "Español (es)": "es",
    "English (en)": "en",
    "Português (pt)": "pt",
    "Français (fr)": "fr",
    "Deutsch (de)": "de",
    "Italiano (it)": "it",
}

_DUB_PROGRESS_RE = re.compile(r"Progreso doblaje:\s*(\d+)/(\d+)")
_CUE_PROGRESS_RE = re.compile(r"^\s*\[(\d+)/(\d+)\]")
_CONFIG_PATH = SCRIPT_DIR / ".subtitle_creator.json"


def _load_ui_config() -> dict:
    try:
        if _CONFIG_PATH.is_file():
            data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_ui_config(data: dict) -> None:
    try:
        existing = _load_ui_config()
        existing.update(data)
        _CONFIG_PATH.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        pass


class GuiLogWriter:
    """Redirect stdout/stderr text into the GUI log panel."""

    def __init__(self, app: "SubtitleCreatorApp") -> None:
        self._app = app
        self._buffer = ""

    def write(self, data: str) -> int:
        if not data:
            return 0
        self._buffer += data.replace("\r\n", "\n").replace("\r", "\n")
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            text = line.rstrip()
            if text:
                self._app.after(0, self._app._append_log, text)
        return len(data)

    def flush(self) -> None:
        if self._buffer.strip():
            text = self._buffer.rstrip()
            self._buffer = ""
            self._app.after(0, self._app._append_log, text)


class SubtitleCreatorApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Subtitle Creator")
        self.minsize(700, 680)
        self.geometry("780x720")
        self.resizable(True, True)
        self.protocol("WM_DELETE_WINDOW", self._on_exit)

        self._ui_config = _load_ui_config()
        last_dir = self._ui_config.get("last_dir") or str(SCRIPT_DIR)
        last_folder = self._ui_config.get("last_folder") or last_dir
        last_video = self._ui_config.get("last_video") or ""
        if not Path(last_folder).is_dir():
            last_folder = last_dir if Path(last_dir).is_dir() else str(SCRIPT_DIR)
        if last_video and not Path(last_video).is_file():
            last_video = ""

        self.mode_var = tk.StringVar(value=self._ui_config.get("last_mode") or "folder")
        self.folder_var = tk.StringVar(value=last_folder)
        self.video_var = tk.StringVar(value=last_video)
        self.last_browse_dir = last_dir if Path(last_dir).is_dir() else str(SCRIPT_DIR)
        self.model_var = tk.StringVar(value="base")
        self.language_var = tk.StringVar(value="Auto-detect")
        self.translate_var = tk.BooleanVar(value=True)
        self.recursive_var = tk.BooleanVar(value=False)
        self.dub_var = tk.BooleanVar(value=False)
        self.voice_var = tk.StringVar(value="mujer")
        self.modify_original_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Elige una carpeta con videos y pulsa Generar.")
        self.progress_text_var = tk.StringVar(value="0%")
        self._busy = False
        self._videos: list[Path] = []
        self._progress_value = 0.0
        self._progress_maximum = 100.0

        self._build_ui()
        self._apply_mode()
        self._refresh_video_list()
        self._install_stdio_redirect()

    def _install_stdio_redirect(self) -> None:
        writer = GuiLogWriter(self)
        sys.stdout = writer  # type: ignore[assignment]
        sys.stderr = writer  # type: ignore[assignment]

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=16)
        root.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(root)
        header.pack(fill=tk.X, padx=4, pady=(0, 4))
        ttk.Label(header, text="Subtitle Creator", font=("Segoe UI", 16, "bold")).pack(
            side=tk.LEFT
        )
        self.exit_btn = ttk.Button(header, text="Salir", command=self._on_exit, width=10)
        self.exit_btn.pack(side=tk.RIGHT)

        ttk.Label(
            root,
            text=(
                "Elige una carpeta (o un video). Crea subtítulos LatAm y, si quieres, "
                "un doblaje TTS (hombre/mujer) como segunda pista de audio."
            ),
            wraplength=720,
        ).pack(anchor=tk.W, padx=4, pady=(0, 10))

        mode_row = ttk.Frame(root)
        mode_row.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(mode_row, text="Modo:").pack(side=tk.LEFT)
        ttk.Radiobutton(
            mode_row,
            text="Carpeta (varios videos)",
            variable=self.mode_var,
            value="folder",
            command=self._apply_mode,
        ).pack(side=tk.LEFT, padx=(10, 8))
        ttk.Radiobutton(
            mode_row,
            text="Un solo video",
            variable=self.mode_var,
            value="file",
            command=self._apply_mode,
        ).pack(side=tk.LEFT)

        self.path_host = ttk.Frame(root)
        self.path_host.pack(fill=tk.X, padx=4, pady=4)

        self.folder_frame = ttk.Frame(self.path_host)
        ttk.Label(self.folder_frame, text="Carpeta:").pack(side=tk.LEFT)
        ttk.Entry(self.folder_frame, textvariable=self.folder_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 8)
        )
        ttk.Button(self.folder_frame, text="Elegir…", command=self._browse_folder).pack(
            side=tk.RIGHT
        )

        self.file_frame = ttk.Frame(self.path_host)
        ttk.Label(self.file_frame, text="Video:").pack(side=tk.LEFT)
        ttk.Entry(self.file_frame, textvariable=self.video_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 8)
        )
        ttk.Button(self.file_frame, text="Examinar…", command=self._browse_video).pack(
            side=tk.RIGHT
        )

        opts = ttk.Frame(root)
        opts.pack(fill=tk.X, padx=4, pady=6)

        ttk.Label(opts, text="Modelo:").grid(row=0, column=0, sticky=tk.W)
        ttk.Combobox(
            opts, textvariable=self.model_var, values=MODELS, state="readonly", width=14
        ).grid(row=0, column=1, sticky=tk.W, padx=(8, 24))

        ttk.Label(opts, text="Idioma del audio:").grid(row=0, column=2, sticky=tk.W)
        ttk.Combobox(
            opts,
            textvariable=self.language_var,
            values=list(LANGUAGES.keys()),
            state="readonly",
            width=16,
        ).grid(row=0, column=3, sticky=tk.W, padx=(8, 0))

        ttk.Checkbutton(
            opts,
            text="Traducir a español latinoamericano",
            variable=self.translate_var,
        ).grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(10, 0))

        self.recursive_check = ttk.Checkbutton(
            opts,
            text="Incluir subcarpetas",
            variable=self.recursive_var,
            command=self._refresh_video_list,
        )
        self.recursive_check.grid(row=1, column=2, columnspan=2, sticky=tk.W, pady=(10, 0))

        dub_row = ttk.Frame(root)
        dub_row.pack(fill=tk.X, padx=4, pady=(4, 2))
        ttk.Checkbutton(
            dub_row,
            text="Generar doblaje TTS y añadirlo como 2.ª pista de audio",
            variable=self.dub_var,
        ).pack(side=tk.LEFT)
        ttk.Label(dub_row, text="Voz:").pack(side=tk.LEFT, padx=(16, 4))
        ttk.Combobox(
            dub_row,
            textvariable=self.voice_var,
            values=list(VOICES.keys()),
            state="readonly",
            width=10,
        ).pack(side=tk.LEFT)

        ttk.Checkbutton(
            root,
            text="Insertar en el video original (crea respaldo .bak; si no, crea archivo nuevo)",
            variable=self.modify_original_var,
        ).pack(anchor=tk.W, padx=4, pady=(2, 4))

        list_header = ttk.Frame(root)
        list_header.pack(fill=tk.X, padx=4, pady=(10, 0))
        ttk.Label(list_header, text="Videos detectados:").pack(side=tk.LEFT)
        ttk.Button(
            list_header, text="Actualizar lista", command=self._refresh_video_list
        ).pack(side=tk.RIGHT)

        list_frame = ttk.Frame(root)
        list_frame.pack(fill=tk.BOTH, expand=False, padx=4, pady=(4, 8))
        self.video_list = tk.Listbox(list_frame, height=5, activestyle="dotbox")
        scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.video_list.yview)
        self.video_list.configure(yscrollcommand=scroll.set)
        self.video_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        btn_row = ttk.Frame(root)
        btn_row.pack(fill=tk.X, padx=4, pady=(8, 4))
        self.generate_btn = ttk.Button(
            btn_row, text="Generar subtítulos", command=self._on_generate
        )
        self.generate_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 6))
        self.dub_btn = ttk.Button(
            btn_row, text="Probar doblaje (usa .srt existente)", command=self._on_dub_only
        )
        self.dub_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(6, 0))

        btn_row2 = ttk.Frame(root)
        btn_row2.pack(fill=tk.X, padx=4, pady=(4, 8))
        self.resume_btn = ttk.Button(
            btn_row2,
            text="Reanudar traducción (usa .original.srt)",
            command=self._on_resume_translation,
        )
        self.resume_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 6))
        self.mux_btn = ttk.Button(
            btn_row2,
            text="Insertar audio al video (usa .wav existente)",
            command=self._on_insert_audio,
        )
        self.mux_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(6, 0))

        progress_row = ttk.Frame(root)
        progress_row.pack(fill=tk.X, padx=4, pady=(0, 4))
        self.progress = ttk.Progressbar(
            progress_row, mode="determinate", maximum=100, value=0
        )
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Label(progress_row, textvariable=self.progress_text_var, width=8).pack(
            side=tk.RIGHT
        )

        ttk.Label(root, text="Registro de actividad:").pack(anchor=tk.W, padx=4)
        self.log = tk.Text(root, height=11, wrap=tk.WORD, state=tk.DISABLED)
        self.log.pack(fill=tk.BOTH, expand=True, padx=4, pady=(4, 8))

        ttk.Label(root, textvariable=self.status_var).pack(anchor=tk.W, padx=4)

    def _on_exit(self) -> None:
        if self._busy:
            if not messagebox.askyesno(
                "Salir",
                "Hay un proceso en curso. ¿Seguro que quieres salir?",
            ):
                return
        self.destroy()

    def _apply_mode(self) -> None:
        for child in self.path_host.winfo_children():
            child.pack_forget()

        if self.mode_var.get() == "folder":
            self.folder_frame.pack(fill=tk.X)
            self.recursive_check.configure(state=tk.NORMAL)
            self._refresh_video_list()
        else:
            self.file_frame.pack(fill=tk.X)
            self.recursive_check.configure(state=tk.DISABLED)
            path_text = self.video_var.get().strip()
            if path_text and Path(path_text).is_file():
                self._videos = [Path(path_text)]
            else:
                self._videos = []
            self._fill_list(self._videos)
            self.status_var.set("Elige un video y pulsa Generar.")

    def _remember_browse_dir(self, path: str | Path, *, kind: str | None = None) -> None:
        path_obj = Path(path)
        directory = path_obj if path_obj.is_dir() else path_obj.parent
        if not directory.is_dir():
            return
        self.last_browse_dir = str(directory.resolve())
        payload: dict = {"last_dir": self.last_browse_dir}
        if kind == "folder":
            payload["last_folder"] = self.last_browse_dir
            payload["last_mode"] = "folder"
        elif kind == "file":
            payload["last_video"] = str(path_obj.resolve())
            payload["last_mode"] = "file"
        _save_ui_config(payload)

    def _browse_start_dir(self) -> str:
        candidates = [
            self.last_browse_dir,
            self.folder_var.get().strip(),
            str(Path(self.video_var.get().strip()).parent)
            if self.video_var.get().strip()
            else "",
            str(SCRIPT_DIR),
        ]
        for candidate in candidates:
            if candidate and Path(candidate).is_dir():
                return str(Path(candidate).resolve())
        return str(SCRIPT_DIR)

    def _browse_folder(self) -> None:
        path = filedialog.askdirectory(
            title="Seleccionar carpeta con videos",
            initialdir=self._browse_start_dir(),
        )
        if path:
            self.folder_var.set(path)
            self.mode_var.set("folder")
            self._remember_browse_dir(path, kind="folder")
            self._apply_mode()

    def _browse_video(self) -> None:
        path = filedialog.askopenfilename(
            title="Seleccionar video",
            initialdir=self._browse_start_dir(),
            filetypes=[
                ("Videos", " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS))),
                ("Todos", "*.*"),
            ],
        )
        if path:
            self.video_var.set(path)
            self.mode_var.set("file")
            self._remember_browse_dir(path, kind="file")
            self._apply_mode()

    def _refresh_video_list(self) -> None:
        if self.mode_var.get() != "folder":
            return
        folder = Path(self.folder_var.get().strip() or ".")
        try:
            self._videos = find_videos_in_folder(
                folder, recursive=self.recursive_var.get()
            )
        except FileNotFoundError:
            self._videos = []
        self._fill_list(self._videos)
        if self._videos:
            self.status_var.set(f"{len(self._videos)} video(s) en la carpeta.")
        else:
            self.status_var.set("No se encontraron videos en esa carpeta.")

    def _fill_list(self, videos: list[Path]) -> None:
        self.video_list.delete(0, tk.END)
        folder = Path(self.folder_var.get().strip() or ".")
        for video in videos:
            try:
                label = str(video.relative_to(folder))
            except ValueError:
                label = video.name
            self.video_list.insert(tk.END, label)

    def _append_log(self, message: str) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, message + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)
        self._maybe_update_progress_from_log(message)

    def _maybe_update_progress_from_log(self, message: str) -> None:
        """Refine progress during dubbing using cue counters in log lines."""
        match = _DUB_PROGRESS_RE.search(message) or _CUE_PROGRESS_RE.search(message)
        if not match:
            return
        current = int(match.group(1))
        total = max(int(match.group(2)), 1)
        # Map cue progress into the current overall range reserved for dubbing
        # when _progress_maximum represents absolute steps.
        # Here we only update if maximum looks like cue-count mode (dub-only).
        if self._progress_maximum <= total + 1:
            self._set_progress(current, total)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        self.generate_btn.configure(state=state)
        self.dub_btn.configure(state=state)
        self.resume_btn.configure(state=state)
        self.mux_btn.configure(state=state)

    def _set_progress(self, value: float, maximum: float = 100.0) -> None:
        maximum = max(float(maximum), 1.0)
        value = max(0.0, min(float(value), maximum))
        self._progress_value = value
        self._progress_maximum = maximum
        self.progress.configure(mode="determinate", maximum=maximum, value=value)
        pct = int(round(100.0 * value / maximum))
        self.progress_text_var.set(f"{pct}%")
        self.progress.update_idletasks()

    def _resolve_videos(self) -> list[Path] | None:
        mode = self.mode_var.get()
        if mode == "folder":
            folder = Path(self.folder_var.get().strip() or ".")
            if not folder.is_dir():
                messagebox.showerror("Carpeta no válida", f"No existe:\n{folder}")
                return None
            try:
                videos = find_videos_in_folder(
                    folder, recursive=self.recursive_var.get()
                )
            except FileNotFoundError as exc:
                messagebox.showerror("Sin videos", str(exc))
                return None
            if not videos:
                messagebox.showwarning(
                    "Sin videos",
                    "No hay videos en la carpeta seleccionada.",
                )
                return None
            return videos

        video = self.video_var.get().strip()
        if not video:
            messagebox.showwarning("Falta el video", "Selecciona un archivo de video.")
            return None
        video_path = Path(video)
        if not video_path.is_file():
            messagebox.showerror("Video no encontrado", f"No existe:\n{video_path}")
            return None
        return [video_path]

    def _clear_log(self) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    def _on_generate(self) -> None:
        if self._busy:
            return

        videos = self._resolve_videos()
        if not videos:
            return

        language = LANGUAGES.get(self.language_var.get())
        model_name = self.model_var.get()
        translate_latam = self.translate_var.get()
        do_dub = self.dub_var.get()
        voice = self.voice_var.get()
        modify_original = self.modify_original_var.get()
        mode = self.mode_var.get()
        folder = (
            Path(self.folder_var.get().strip() or ".")
            if mode == "folder"
            else videos[0].parent
        )

        # One step per video for subtitles + one per video for optional dubbing.
        total_steps = len(videos) * (2 if do_dub else 1)

        self._clear_log()
        self._set_busy(True)
        self._set_progress(0, total_steps)
        self.status_var.set(f"Procesando 0/{len(videos)}…")
        self._append_log(f"Inicio: {len(videos)} video(s). Pasos totales: {total_steps}")

        def worker() -> None:
            done_steps = {"n": 0}

            def bump(status: str) -> None:
                done_steps["n"] += 1
                n = done_steps["n"]
                self.after(0, self._set_progress, n, total_steps)
                self.after(0, self.status_var.set, status)

            def log(msg: str) -> None:
                self.after(0, self._append_log, msg)

            def on_video_progress(index: int, total: int, video_path: Path) -> None:
                bump(f"Subtítulos {index}/{total}: {video_path.name}")

            try:
                if mode == "folder":
                    results = create_subtitles_batch(
                        folder,
                        model_name=model_name,
                        language=language,
                        translate_latam=translate_latam,
                        recursive=self.recursive_var.get(),
                        log=log,
                        on_progress=on_video_progress,
                    )
                else:
                    self.after(
                        0,
                        self.status_var.set,
                        f"Subtítulos 1/1: {videos[0].name}",
                    )
                    srt_path = create_subtitles(
                        videos[0],
                        model_name=model_name,
                        language=language,
                        translate_latam=translate_latam,
                        log=log,
                    )
                    results = [(videos[0], srt_path, None)]
                    bump(f"Subtítulos listos: {videos[0].name}")

                dubbed: list[str] = []
                if do_dub:
                    log("")
                    log("===== Doblaje TTS =====")
                    for video_path, srt_path, err in results:
                        if err is not None or srt_path is None:
                            bump(f"Doblaje omitido: {video_path.name}")
                            continue
                        try:
                            self.after(
                                0,
                                self.status_var.set,
                                f"Doblaje: {video_path.name}",
                            )
                            out = build_dubbed_video(
                                video_path,
                                srt_path=srt_path,
                                voice_gender=voice,
                                modify_original=modify_original,
                                log=log,
                            )
                            dubbed.append(out.name)
                            bump(f"Doblaje listo: {out.name}")
                        except Exception as dub_exc:  # noqa: BLE001
                            log(f"ERROR doblaje {video_path.name}: {dub_exc}")
                            bump(f"Error doblaje: {video_path.name}")

                def on_ok() -> None:
                    self._set_busy(False)
                    self._set_progress(total_steps, total_steps)
                    ok = sum(
                        1 for _, srt, err in results if err is None and srt is not None
                    )
                    failed = len(results) - ok
                    self.status_var.set(f"Listo: {ok} ok, {failed} con error.")
                    lines = []
                    for video_path, srt_path, err in results:
                        if err is None and srt_path is not None:
                            lines.append(f"OK {video_path.name} -> {srt_path.name}")
                        else:
                            lines.append(f"ERROR {video_path.name}: {err}")
                    if dubbed:
                        lines.append("")
                        lines.append("Doblaje:")
                        lines.extend(f"OK {name}" for name in dubbed)
                    messagebox.showinfo(
                        "Proceso terminado",
                        f"Completados: {ok}/{len(results)}\n\n" + "\n".join(lines[:40]),
                    )

                self.after(0, on_ok)
            except Exception as exc:  # noqa: BLE001
                err_msg = user_facing_error(exc)

                def on_err(message: str = err_msg) -> None:
                    self._set_busy(False)
                    self.status_var.set("Error al generar subtítulos.")
                    self._append_log(f"Error: {message}")
                    messagebox.showerror("Error", message)

                self.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _on_dub_only(self) -> None:
        if self._busy:
            return

        voice = self.voice_var.get()
        video_path = self._pick_target_video("Prueba de doblaje")
        if video_path is None:
            return
        modify_original = self.modify_original_var.get()

        self._clear_log()
        self._set_busy(True)
        # Cue-level progress will refine this once dubbing starts.
        self._set_progress(0, 100)
        self.status_var.set("Generando doblaje de prueba…")
        self._append_log(f"Doblaje de prueba: {video_path.name} (voz: {voice})")
        self._append_log(
            "Salida: video original (+ .bak)"
            if modify_original
            else "Salida: archivo nuevo .latam_*.mp4"
        )

        def worker() -> None:
            def log(msg: str) -> None:
                self.after(0, self._append_log, msg)

            try:
                out = build_dubbed_video(
                    video_path,
                    voice_gender=voice,
                    modify_original=modify_original,
                    log=log,
                )

                def on_ok() -> None:
                    self._set_busy(False)
                    self._set_progress(100, 100)
                    self.status_var.set(f"Doblaje listo: {out.name}")
                    messagebox.showinfo(
                        "Doblaje listo",
                        "Se creó el video con 2 pistas de audio:\n"
                        f"{out}\n\n"
                        "En el reproductor elige la pista "
                        "'Español LatAm'.",
                    )

                self.after(0, on_ok)
            except Exception as exc:  # noqa: BLE001
                err_msg = user_facing_error(exc)

                def on_err(message: str = err_msg) -> None:
                    self._set_busy(False)
                    self.status_var.set("Error en el doblaje.")
                    self._append_log(f"Error: {message}")
                    messagebox.showerror("Error", message)

                self.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _pick_target_video(self, prompt_title: str) -> Path | None:
        videos = self._resolve_videos()
        if not videos:
            return None

        selected = self.video_list.curselection()
        if self.mode_var.get() == "folder" and selected:
            return self._videos[selected[0]]
        if len(videos) > 1:
            messagebox.showinfo(
                prompt_title,
                f"Se usará:\n{videos[0].name}\n\n"
                "(Selecciona otro en la lista si quieres cambiar.)",
            )
        return videos[0]

    def _find_original_srt(self, video_path: Path) -> Path | None:
        candidates = [
            video_path.with_name(f"{video_path.stem}.original.srt"),
            video_path.with_suffix(".original.srt"),
            video_path.with_suffix(".srt"),
        ]
        for path in candidates:
            if path.is_file():
                return path
        return None

    def _on_resume_translation(self) -> None:
        if self._busy:
            return

        video_path = self._pick_target_video("Reanudar traducción")
        if video_path is None:
            return

        srt_path = self._find_original_srt(video_path)
        if srt_path is None:
            chosen = filedialog.askopenfilename(
                title="Seleccionar .srt a traducir",
                initialdir=self._browse_start_dir(),
                filetypes=[("Subtítulos", "*.srt"), ("Todos", "*.*")],
            )
            if not chosen:
                messagebox.showerror(
                    "Sin subtítulos",
                    "No se encontró un .original.srt junto al video.",
                )
                return
            srt_path = Path(chosen)

        output = (
            srt_path.with_name(srt_path.name.replace(".original.srt", ".srt"))
            if srt_path.name.endswith(".original.srt")
            else srt_path.with_name(f"{srt_path.stem}.es-LATAM.srt")
        )

        self._clear_log()
        self._set_busy(True)
        self._set_progress(0, 100)
        self.status_var.set("Reanudando traducción LatAm…")
        self._append_log(f"Traduciendo: {srt_path.name}")
        self._append_log(f"Salida: {output.name}")

        def worker() -> None:
            def log(msg: str) -> None:
                self.after(0, self._append_log, msg)

            try:
                out = translate_srt_to_latam(srt_path, output=output, log=log)

                def on_ok() -> None:
                    self._set_busy(False)
                    self._set_progress(100, 100)
                    self.status_var.set(f"Traducción lista: {out.name}")
                    messagebox.showinfo(
                        "Traducción lista",
                        f"Se generó:\n{out}",
                    )

                self.after(0, on_ok)
            except Exception as exc:  # noqa: BLE001
                err_msg = user_facing_error(exc)

                def on_err(message: str = err_msg) -> None:
                    self._set_busy(False)
                    self.status_var.set("Error al traducir.")
                    self._append_log(f"Error: {message}")
                    messagebox.showerror("Error", message)

                self.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _on_insert_audio(self) -> None:
        if self._busy:
            return

        video_path = self._pick_target_video("Insertar audio")
        if video_path is None:
            return

        voice = self.voice_var.get()
        modify_original = self.modify_original_var.get()
        try:
            wav_path = find_dub_wav(video_path, voice)
        except FileNotFoundError as exc:
            # Offer manual browse if auto-detect fails.
            chosen = filedialog.askopenfilename(
                title="Seleccionar audio WAV de doblaje",
                initialdir=self._browse_start_dir()
                if not video_path.parent.is_dir()
                else str(video_path.parent),
                filetypes=[("Audio WAV", "*.wav"), ("Todos", "*.*")],
            )
            if not chosen:
                messagebox.showerror("Sin audio", str(exc))
                return
            wav_path = Path(chosen)
            self._remember_browse_dir(wav_path)

        self._clear_log()
        self._set_busy(True)
        self._set_progress(0, 1)
        self.status_var.set("Insertando audio en el video…")
        self._append_log(f"Insertando audio: {wav_path.name}")
        self._append_log(f"En video: {video_path.name}")
        self._append_log(
            "Modo: insertar en el original (respaldo .bak)"
            if modify_original
            else "Modo: crear archivo nuevo"
        )
        self._append_log("Cierra el video en el reproductor si está abierto.")

        def worker() -> None:
            def log(msg: str) -> None:
                self.after(0, self._append_log, msg)

            try:
                out = insert_dub_audio(
                    video_path,
                    wav_path=wav_path,
                    voice_gender=voice,
                    modify_original=modify_original,
                    log=log,
                )

                def on_ok() -> None:
                    self._set_busy(False)
                    self._set_progress(1, 1)
                    self.status_var.set(f"Audio insertado: {out.name}")
                    messagebox.showinfo(
                        "Audio insertado",
                        "Se creó/actualizó el video con 2 pistas de audio:\n"
                        f"{out}\n\n"
                        "En el reproductor elige la pista 'Español LatAm'.",
                    )

                self.after(0, on_ok)
            except Exception as exc:  # noqa: BLE001
                err_msg = user_facing_error(exc)

                def on_err(message: str = err_msg) -> None:
                    self._set_busy(False)
                    self.status_var.set("Error al insertar audio.")
                    self._append_log(f"Error: {message}")
                    messagebox.showerror("Error", message)

                self.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()


def main() -> None:
    app = SubtitleCreatorApp()
    app.mainloop()


if __name__ == "__main__":
    main()
