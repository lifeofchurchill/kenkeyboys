@echo off
rem Applies database changes (migrations) to the LIVE database.
rem .env points at the dev copy; .env.live holds the live DATABASE_URL.

rem Work from the folder this file is in (the project folder)
cd /d "%~dp0"

rem Stop if .env.live is missing, so nothing runs against the wrong database
if not exist ".env.live" (
    echo .env.live is missing - nothing changed.
    pause
    exit /b 1
)

rem Load the live DATABASE_URL. Django's .env loader won't overwrite it
for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env.live") do set "%%A=%%B"

rem List the changes the LIVE database hasn't had yet ([ ] means not applied)
echo Changes waiting for the LIVE database:
venv\Scripts\python.exe -X utf8 manage.py showmigrations --plan | findstr /L /C:"[ ]"
echo (If nothing is listed above, the live database is already up to date.)
echo.

rem Ask first: some changes, like deleting a column, can't be undone
set /p answer=Apply these to the LIVE database? Type y and press Enter: 
if /i not "%answer%"=="y" (
    echo Cancelled. Nothing changed.
    pause
    exit /b 0
)

rem Apply the changes and keep the window open to read the result
venv\Scripts\python.exe -X utf8 manage.py migrate
pause