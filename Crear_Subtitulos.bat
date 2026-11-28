@echo off
cd /d "%~dp0"

REM Doble clic = interfaz grafica SIN ventana CMD.
REM Arrastra un video o carpeta = proceso en consola.

if not "%~1"=="" goto :console_mode

REM Preferir pythonw para no dejar la consola abierta.
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%~dp0subtitle_creator.py"
    exit /b 0
)

REM Fallback si no hay pythonw: abrir GUI y cerrar este CMD.
start "" python "%~dp0subtitle_creator.py"
exit /b 0

:console_mode
if exist "%~1\" (
    echo Procesando todos los videos en:
    echo   %~1
    echo.
    python "%~dp0video_to_srt.py" --folder "%~1"
) else (
    echo Generando subtitulos para:
    echo   %~1
    echo.
    python "%~dp0video_to_srt.py" "%~1"
)
echo.
pause
