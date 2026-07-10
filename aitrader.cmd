@echo off
REM Launcher for the AI-Trader bot. Calls the project's venv Python directly so it works
REM regardless of the relocated venv (the generated aitrader.exe / activate scripts embed a
REM stale path and don't work). PYTHONPATH=src makes `-m aitrader` import the package even
REM when it isn't pip-installed in the venv (src layout).
REM   Double-click this file  -> launches the dashboard (auto-opens your browser).
REM   From a terminal         -> aitrader.cmd serve | live | paper-run | leaderboard | ...
REM   Terminal use:  aitrader.cmd serve | live | paper-run | leaderboard | info
REM   To launch the dashboard with NO console window, double-click "Launch Dashboard.vbs".
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
"%~dp0.venv\Scripts\python.exe" -m aitrader %*
