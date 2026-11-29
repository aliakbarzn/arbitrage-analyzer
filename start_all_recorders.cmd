@echo off
rem Record TRXUSDT and BTCUSDT side by side, detached, one process each.
rem Data lands in data\v2\TRXUSDT\ and data\v2\BTCUSDT\; no log file is shared.
cd /d "%~dp0"
if not exist data\v2 mkdir data\v2
start "recorder-TRXUSDT" /min cmd /c python record_books.py --symbol TRXUSDT >> data\v2\TRXUSDT_console.log 2>&1
timeout /t 2 /nobreak >nul
start "recorder-BTCUSDT" /min cmd /c python record_books.py --symbol BTCUSDT >> data\v2\BTCUSDT_console.log 2>&1
echo Two recorders started: TRXUSDT and BTCUSDT.
echo   data\v2\TRXUSDT\ and data\v2\BTCUSDT\ - one CSV per UTC day
echo   data\v2\<SYMBOL>\recorder.log        - rows, disconnects, skipped frames
echo   data\v2\<SYMBOL>\feeds_debug.log     - first raw push per channel
