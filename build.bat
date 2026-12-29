@echo off
chcp 65001 >nul
echo 正在打包 取暖器.exe ...
python -m PyInstaller --onefile --windowed --clean -y --name "取暖器" heater.py
if errorlevel 1 (
    echo 打包失败，请先安装：pip install pyinstaller
    pause
    exit /b 1
)
echo 完成：dist\取暖器.exe
pause
