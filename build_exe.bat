@echo off
setlocal EnableExtensions
title Build BTC Simulator EXE

cd /d "%~dp0"
set "SOURCE_DIR=%~dp0"
for %%I in ("%SOURCE_DIR%..") do set "DESKTOP_DIR=%%~fI"
echo ============================================================
echo BTC Simulator one-click build
echo Source: %SOURCE_DIR%
echo Output: Desktop BTC simulator EXE
echo ============================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python was not found.
    goto :failed
)

rem Keep incremental work outside the source folder. Separate Python environments
rem and source checkouts so a reference copy cannot share this build directory.
set "BUILD_TAG="
for /f "delims=" %%I in ('python -c "import hashlib,sys,pathlib,importlib.metadata as m; identity=(str(pathlib.Path.cwd().resolve()),sys.executable,sys.version,sorted((d.metadata.get('Name',''),d.version) for d in m.distributions())); print(hashlib.sha256(repr(identity).encode()).hexdigest()[:16])"') do set "BUILD_TAG=%%I"
if not defined BUILD_TAG (
    echo [ERROR] Cannot identify the Python build environment.
    goto :failed
)
set "BUILD_ROOT=%LOCALAPPDATA%\BTCReplay\build-cache\%BUILD_TAG%"
set "DIST_DIR=%BUILD_ROOT%\dist"
set "WORK_DIR=%BUILD_ROOT%\work"
set "SPEC_DIR=%BUILD_ROOT%\spec"
set "BUILT_EXE=%DIST_DIR%\QuantSimulator.exe"


rem Find top-level modules without importing the SDK, numpy or scipy repeatedly.
python -c "import importlib.util as u; required=('PyInstaller','numpy','scipy','predict_sdk','web3','eth_account','win32cred','win32crypt','requests','websocket'); missing=[name for name in required if u.find_spec(name) is None]; print('Missing dependencies: '+', '.join(missing)) if missing else None; raise SystemExit(1 if missing else 0)"
if errorlevel 1 (
    echo [ERROR] Required build dependencies are missing.
    echo Install missing packages in this Python environment, then run again.
    echo No packages have been installed or upgraded automatically.
    goto :failed
)

echo [1/5] Checking source syntax...
python -c "from pathlib import Path; names=('btc_simulator_gui.py','backtest_history.py','backtest_cache.py','live_simulator.py','real_trader.py','strategy_runtime.py','safety.py','software_dashboard.py','execution_model.py','realtime_core.py','live_paper_store.py','strategy_selector.py','calendar_views.py'); [compile(Path(n).read_text(encoding='utf-8-sig'),n,'exec') for n in names]"
if errorlevel 1 goto :failed

echo [2/5] Reusing incremental build cache...
echo Cache: %BUILD_ROOT%
if not exist "%DIST_DIR%" mkdir "%DIST_DIR%"
if not exist "%WORK_DIR%" mkdir "%WORK_DIR%"
if not exist "%SPEC_DIR%" mkdir "%SPEC_DIR%"
if not exist "%SPEC_DIR%" goto :failed_keep

echo [3/5] Building the one-file EXE with cached analysis...
echo The first build still collects dependencies. Later builds reuse this work.
python -m PyInstaller --noconfirm --onefile --windowed --noupx ^
    --name QuantSimulator ^
    --icon "%SOURCE_DIR%assets\btc_quant_icon.ico" ^
    --hidden-import backtest_history ^
    --hidden-import backtest_cache ^
    --hidden-import orjson ^
    --hidden-import realtime_core ^
    --hidden-import software_dashboard ^
    --hidden-import strategy_selector ^
    --hidden-import calendar_views ^
    --hidden-import live_paper_store ^
    --hidden-import requests ^
    --hidden-import numpy ^
    --hidden-import scipy ^
    --hidden-import scipy.stats ^
    --hidden-import scipy.signal ^
    --hidden-import scipy.optimize ^
    --hidden-import scipy.interpolate ^
    --hidden-import scipy.linalg ^
    --hidden-import scipy.ndimage ^
    --hidden-import win32cred ^
    --hidden-import win32crypt ^
    --collect-all predict_sdk ^
    --collect-all eth_account ^
    --collect-all eth_keys ^
    --collect-all eth_keyfile ^
    --collect-all eth_abi ^
    --collect-all eth_utils ^
    --collect-all hexbytes ^
    --recursive-copy-metadata eth-account ^
    --recursive-copy-metadata predict_sdk ^
    --recursive-copy-metadata web3 ^
    --collect-submodules web3 ^
    --exclude-module torch ^
    --exclude-module dask ^
    --exclude-module matplotlib ^
    --exclude-module IPython ^
    --exclude-module pandas ^
    --exclude-module sklearn ^
    --exclude-module jupyter ^
    --exclude-module notebook ^
    --distpath "%DIST_DIR%" ^
    --workpath "%WORK_DIR%" ^
    --specpath "%SPEC_DIR%" ^
    "btc_simulator_gui.py"
if errorlevel 1 goto :failed_keep

if not exist "%BUILT_EXE%" (
    echo [ERROR] PyInstaller did not create the expected EXE.
    goto :failed_keep
)

echo [4/5] Packaging complete. No self-test or application launch.

:copy_exe
echo [5/5] Copying the new EXE to Desktop...
python -c "import os,pathlib,shutil; src=pathlib.Path(r'%BUILT_EXE%'); folder=pathlib.Path(os.environ['SOURCE_DIR']); name=''.join(map(chr,[0x91cf,0x5316,0x6a21,0x62df,0x5668]))+'.exe'; dst=folder/name; shutil.copy2(src,dst); print('Created:',dst)"
if errorlevel 1 goto :copy_pending
rem Clear Explorer's cached icon for the reused Desktop EXE path.
where ie4uinit.exe >nul 2>nul
if not errorlevel 1 ie4uinit.exe -ClearIconCache >nul 2>nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "$desktop=[Environment]::GetFolderPath('Desktop'); $folder=Join-Path (Split-Path '%SOURCE_DIR%' -Parent) 'btc_recorder_v2'; $name=(-join ([char]0x91cf,[char]0x5316,[char]0x6a21,[char]0x62df,[char]0x5668))+'.exe'; $target=Join-Path $folder $name; $link=Join-Path $desktop ((-join ([char]0x91cf,[char]0x5316,[char]0x6a21,[char]0x62df,[char]0x5668))+'.lnk'); $shell=New-Object -ComObject WScript.Shell; $shortcut=$shell.CreateShortcut($link); $shortcut.TargetPath=$target; $shortcut.WorkingDirectory=$folder; $shortcut.IconLocation=$target+',0'; $shortcut.Description='BTC Quant Simulator'; $shortcut.Save(); Write-Host ('Shortcut created')"
if errorlevel 1 goto :copy_pending
goto :copy_done

:copy_pending
echo.
echo [PACKAGING SUCCEEDED] Desktop replacement is pending.
echo The target may be running, locked, or not writable. See the copy error above.
echo The completed EXE is retained at: %BUILT_EXE%
echo Exit the old simulator yourself when ready. This BAT will not close it.
choice /c RX /n /m "Press R to retry copying only, or X to exit and keep the built EXE: "
if errorlevel 2 goto :copy_deferred
if errorlevel 1 goto :copy_exe
goto :copy_deferred

:copy_deferred
echo.
echo Packaging succeeded. The Desktop EXE has NOT been updated.
echo Built EXE: %BUILT_EXE%
pause
exit /b 2

:copy_done

rem Retain analysis and binary caches for the next build.
echo.
echo [DONE] The Desktop EXE was replaced successfully.
echo Build cache was retained for the next update.
echo You can now open BTC Simulator from Desktop.
echo.
pause
exit /b 0

:failed_keep
echo.
echo Build files were kept here for diagnosis:
echo %BUILD_ROOT%

:failed
echo.
echo Build failed. Read the error above.
echo.
pause
exit /b 1
