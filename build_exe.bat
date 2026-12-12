@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] 正在使用 PyInstaller 构建 AudioHub.exe ...
python -m PyInstaller --noconfirm --clean --onedir --windowed ^
  --name AudioHub ^
  --icon "assets\audio_hub.ico" ^
  --hidden-import pystray._win32 ^
  --hidden-import PIL._tkinter_finder ^
  --hidden-import comtypes.stream ^
  --exclude-module matplotlib --exclude-module scipy --exclude-module pandas ^
  --exclude-module torch --exclude-module IPython --exclude-module jupyter ^
  --exclude-module notebook --exclude-module PyQt5 --exclude-module PyQt6 ^
  --exclude-module PySide6 --exclude-module bokeh --exclude-module sympy ^
  --exclude-module sklearn --exclude-module cv2 --exclude-module pytest ^
  --exclude-module sphinx --exclude-module sqlalchemy --exclude-module dask ^
  --exclude-module numba --exclude-module llvmlite --exclude-module h5py ^
  --exclude-module lxml --exclude-module cryptography --exclude-module boto3 ^
  --exclude-module botocore ^
  audio_hub.py

if errorlevel 1 (
  echo 构建失败，请检查 Python 依赖与 PyInstaller 是否已安装。
  pause
  exit /b 1
)

echo [2/2] 复制图标与 scrcpy 工具（如存在）...
if not exist "dist\AudioHub\assets" mkdir "dist\AudioHub\assets"
copy /Y "assets\audio_hub.ico" "dist\AudioHub\assets\" >nul
if exist "tools\scrcpy-win64-v5.0.1" (
  xcopy /E /I /Y "tools\scrcpy-win64-v5.0.1" "dist\AudioHub\tools\scrcpy-win64-v5.0.1" >nul
)
echo 完成：dist\AudioHub\AudioHub.exe
pause
