@echo off
rem Run the trading bot with the python of the conda env "sigtrading" (never base).
rem Usage: scripts\run_bot.bat [args for src.main]
rem   scripts\run_bot.bat                       dry run
rem   scripts\run_bot.bat --live --stage 1      live, go-live ramp stage 1
rem   scripts\run_bot.bat --stage 2             change the stage of the running bot
rem   scripts\run_bot.bat --kill                cancel everything and pause
setlocal
set "PY=%USERPROFILE%\miniconda3\envs\sigtrading\python.exe"
if not exist "%PY%" (
  echo sigtrading env not found at %PY%
  exit /b 1
)
cd /d "%~dp0.."
"%PY%" -m src.main %*
