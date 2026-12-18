@echo off
rem CompliQ Inspection Studio - run the model on the NVIDIA graphics card.
rem   use_gpu.bat          install the CUDA build of PyTorch that fits this laptop's NVIDIA driver (about 3 GB)
rem   use_gpu.bat check    only show what is installed and what the card supports
rem   use_gpu.bat cpu      go back to the processor-only build
rem Close the Studio window first. Only torch and torchvision in .venv change; settings and inspections stay.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo The Studio's .venv folder is missing. Run start.bat once first.
  pause
  exit /b 1
)
echo Close the Studio window before continuing.
pause
".venv\Scripts\python.exe" tools\use_gpu.py %*
set "ERR=%ERRORLEVEL%"
echo.
pause
exit /b %ERR%
