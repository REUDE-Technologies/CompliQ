@echo off
REM Downloads r2://compliq-inspections/Kayathar_Gamesa_G97/ (all files, all sub-folders) into a folder
REM named Kayathar_Gamesa_G97 next to this file. Read-only: nothing in Cloudflare is changed.
REM Keys: R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY if set, otherwise config\settings.local.yaml
cd /d "%~dp0"
where py >/dev/null 2>/dev/null && (set PY=py) || (set PY=python)
%PY% -c "import boto3" 2>/dev/null || %PY% -m pip install --user boto3
%PY% download_r2_folder.py --bucket compliq-inspections --prefix Kayathar_Gamesa_G97/ --out "%~dp0Kayathar_Gamesa_G97" %*
echo.
pause
