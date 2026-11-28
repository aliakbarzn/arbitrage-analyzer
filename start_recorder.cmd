@echo off
rem Start the v2 recorder detached; console output goes to data\v2\console.log.
rem Any arguments passed to this file are handed to the recorder, e.g.
rem   start_recorder.cmd --heartbeat 10
cd /d "%~dp0"
if not exist data\v2 mkdir data\v2
start "trxusdt-recorder" /min cmd /c python record_books.py %* >> data\v2\console.log 2>&1
echo Recorder started.
echo   data\v2\recorder.log        - rows written, disconnects, skipped frames
echo   data\v2\feeds_debug.log     - first raw push per channel (snapshot check)
echo   data\v2\TRXUSDT_books_*.csv - one file per UTC day
