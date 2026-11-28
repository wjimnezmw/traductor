# Traductor

Herramienta local para:

1. Extraer audio de videos y generar subtítulos (`.srt`) con Whisper  
2. Traducir subtítulos a español latinoamericano  
3. Generar doblaje TTS (hombre/mujer) e insertarlo como **segunda pista de audio**

## Requisitos

- Python 3.10+  
- FFmpeg en el PATH (recomendado)  
- Dependencias:

```bash
pip install -r requirements.txt
```

## Uso rápido

Doble clic en `Crear_Subtitulos.bat` (abre la GUI sin dejar la consola abierta).

Opciones principales en la interfaz:

- **Carpeta / video**: elige origen (recuerda la última ruta)  
- **Generar subtítulos**: Whisper + traducción LatAm  
- **Probar doblaje**: TTS sincronizado al `.srt`  
- **Insertar audio al video**: usa un `.wav` ya generado si el mux falló  
- **Insertar en el video original**: escribe la 2.ª pista sobre el archivo (crea `.bak`)

## Módulos

| Archivo | Rol |
|---------|-----|
| `subtitle_creator.py` | GUI |
| `video_to_srt.py` | Extracción + Whisper + lote |
| `srt_translate.py` | Traducción a español LatAm |
| `dub_video.py` | TTS Edge + sync + mux |
| `pathsafety.py` | Validación de rutas (WADF) |
| `winproc.py` | Subprocesos sin flash de consola en Windows |

## Seguridad / datos

- No guardes API keys en el código. Opcional: `OPENAI_API_KEY` en el entorno para mejor traducción.  
- Antes de sobrescribir un video, se crea respaldo `.bak`.  
- Cierra el reproductor si el archivo está en uso.  
- Ver `.gitignore` para salidas generadas y secretos.
- No se suben `.ffmpeg_shim/`, `.subtitle_creator.json` ni archivos de video o subtítulos ya generados.

## Reglas del proyecto

Este repo sigue **WADF Core v2.0** (`.cursor/rules/`).
