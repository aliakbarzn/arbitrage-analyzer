@echo off
rem Start one recorder detached, one symbol per process.
rem   start_recorder.cmd            -> TRXUSDT
rem   start_recorder.cmd BTCUSDT    -> BTCUSDT
rem For other options run python record_books.py directly (see --help).
cd /d "%~dp0"
set SYM=%1
if "%SYM%"=="" set SYM=TRXUSDT
if not exist data\v2 mkdir data\v2
start "recorder-%SYM%" /min cmd /c python record_books.py --symbol %SYM% >> data\v2\%SYM%_console.log 2>&1
echo Recorder started for %SYM%; data goes to data\v2\%SYM%\
echo   recorder.log        - rows written, disconnects, skipped frames
echo   feeds_debug.log     - first raw push per channel (snapshot check)
echo   %SYM%_books_*.csv   - one file per UTC day
