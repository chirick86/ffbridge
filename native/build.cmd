@echo off
rem Build ffbridge native shim (MSVC x64). Output: native\build\ffmpeg.exe
rem ver. 26.12.8.1
setlocal
set "HERE=%~dp0"
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
for /f "usebackq delims=" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSDIR=%%i"
if not defined VSDIR (
    echo Visual Studio / Build Tools with C++ x64 not found.
    exit /b 1
)
call "%VSDIR%\VC\Auxiliary\Build\vcvars64.bat" >nul || exit /b 1
if not exist "%HERE%build" mkdir "%HERE%build"
cl /nologo /O2 /MT /utf-8 /W4 /wd4996 /GS- /Fo"%HERE%build\\" /Fe"%HERE%build\ffmpeg.exe" "%HERE%ffbridge_shim.c" /link kernel32.lib shell32.lib /SUBSYSTEM:CONSOLE
exit /b %ERRORLEVEL%
