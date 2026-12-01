@echo off
rem Runs any manage.py command against the LIVE database, for example:
rem   live.bat import_ea_game --match 27 --at 22:06
rem .env points at the dev copy; .env.live holds the live DATABASE_URL.

rem Work from the folder this file is in (the project folder)
cd /d "%~dp0"

rem Stop if .env.live is missing, so nothing runs against the wrong database
if not exist ".env.live" (
    echo .env.live is missing - nothing ran.
    exit /b 1
)

rem Load the live DATABASE_URL. Django's .env loader won't overwrite it
for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env.live") do set "%%A=%%B"

rem %* passes on everything typed after live.bat
echo Running on the LIVE database: %*
venv\Scripts\python.exe -X utf8 manage.py %*