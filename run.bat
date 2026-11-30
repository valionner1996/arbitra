@echo off
title Arbitra
cd /d "%~dp0"
echo ============================================================
echo   ARBITRA
echo ============================================================
echo   Checking dependencies...
python -c "import meta_ads_collector, pandas, xlsxwriter" 2>nul
if errorlevel 1 (
    echo   Installing...
    python -m pip install -e MetaAdsCollector
    python -m pip install pandas xlsxwriter openpyxl
)
echo   Starting server on http://127.0.0.1:8899
echo   Keep this window open while you use the dashboard.
echo ============================================================
python server.py
pause
