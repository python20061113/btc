@echo off
setlocal EnableExtensions
title Build BTC Simulator EXE

cd /d "%~dp0"
set "SOURCE_DIR=%~dp0"
for %%I in ("%SOURCE_DIR%..") do set "DESKTOP_DIR=%%~fI"
set "BUILD_ROOT=%TEMP%\btc_simulator_oneclick_build"
set "DIST_DIR=%BUILD_ROOT%\dist"
set "WORK_DIR=%BUILD_ROOT%\work"
set "SPEC_DIR=%BUILD_ROOT%\spec"
set "BUILT_EXE=%DIST_DIR%\BTC_Simulator.exe"
set "REAL_SELFTEST=%BUILD_ROOT%\real_package_selftest.json"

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

python -c "import PyInstaller" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed for this Python.
    echo Run: python -m pip install pyinstaller
    goto :failed
)

python -c "import numpy, scipy" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] The strategy math libraries are missing.
    echo Run: python -m pip install numpy scipy
    goto :failed
)

if not exist "btc_simulator_gui.py" (
    echo [ERROR] btc_simulator_gui.py is missing.
    goto :failed
)
if not exist "live_simulator.py" (
    echo [ERROR] live_simulator.py is missing.
    goto :failed
)
if not exist "real_trader.py" (
    echo [ERROR] real_trader.py is missing.
    goto :failed
)
if not exist "strategy_runtime.py" (
    echo [ERROR] strategy_runtime.py is missing.
    goto :failed
)
if not exist "safety.py" (
    echo [ERROR] safety.py is missing.
    goto :failed
)

python -c "import predict_sdk, web3, eth_account, win32cred" >nul 2>nul
if errorlevel 1 (
    echo Installing the official Predict.fun trading SDK and Windows credential support...
    python -m pip install --upgrade predict-sdk pywin32
    if errorlevel 1 goto :failed
)

echo [1/4] Checking Python syntax...
python -m py_compile "btc_simulator_gui.py" "live_simulator.py" "real_trader.py" "strategy_runtime.py" "execution_model.py" "safety.py"
if errorlevel 1 goto :failed

echo [2/4] Preparing a clean temporary build folder...
if exist "%BUILD_ROOT%" rmdir /s /q "%BUILD_ROOT%"
mkdir "%DIST_DIR%" "%WORK_DIR%" "%SPEC_DIR%" >nul 2>nul

echo [3/4] Building the one-file EXE. Please wait...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name "BTC_Simulator" ^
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

echo [4/5] Verifying packaged Predict signer locally...
start "" /wait "%BUILT_EXE%" --real-package-selftest-output "%REAL_SELFTEST%"
python -c "import json,pathlib,sys; p=pathlib.Path(r'%REAL_SELFTEST%'); d=json.loads(p.read_text(encoding='utf-8')) if p.is_file() else {'ok':False,'error':'self-test result missing'}; err=str(d.get('error','')); etype=str(d.get('error_type','')); unconfigured=(etype=='ValueError' and any(k in err for k in ('缺少Predict账户地址','缺少API Key','尚未保存Privy私钥'))); print('Packaged signer self-test:', 'PASS' if d.get('ok') else ('WARN (no local Privy credentials configured yet: '+err+')' if unconfigured else 'FAIL - '+etype+' '+err)); sys.exit(0 if (d.get('ok') or unconfigured) else 1)"
if errorlevel 1 goto :failed_keep

echo [5/5] Copying the new EXE to Desktop...
python -c "import subprocess; subprocess.run(['taskkill','/F','/IM','BTC\u6a21\u62df\u5668.exe'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)"
timeout /t 1 /nobreak >nul
python -c "import pathlib,shutil; src=pathlib.Path(r'%BUILT_EXE%'); dst=pathlib.Path(r'%DESKTOP_DIR%')/('BTC\u6a21\u62df\u5668.exe'); shutil.copy2(src,dst); print('Created:',dst)"
if errorlevel 1 (
    echo.
    echo [ERROR] The old simulator is probably still running.
    echo Close BTC Simulator and run this BAT again.
    goto :failed_keep
)

rmdir /s /q "%BUILD_ROOT%"
echo.
echo [DONE] The Desktop EXE was replaced successfully.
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
