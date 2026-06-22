@echo off
setlocal

for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "MAME=%ROOT%\mame\mame.exe"
set "ROMDIR=%ROOT%\16-sound-music\build\rom"

pushd "%ROOT%" >nul 2>&1

if not exist "%MAME%" (
    echo MAME was not found: "%MAME%"
    popd >nul 2>&1
    exit /b 1
)

if not exist "%ROMDIR%\16_sound_music.zip" (
    echo ROM was not found: "%ROMDIR%\16_sound_music.zip"
    popd >nul 2>&1
    exit /b 1
)

if not exist "%ROMDIR%\neogeo.xml" (
    echo Hash file was not found: "%ROMDIR%\neogeo.xml"
    popd >nul 2>&1
    exit /b 1
)

"%MAME%" neogeo -cart1 16_sound_music -rp "%ROMDIR%" -hash "%ROMDIR%" -skip_gameinfo -noautosave -w -resolution 960x672
set "RC=%ERRORLEVEL%"

popd >nul 2>&1

endlocal
exit /b %RC%
