@echo off
chcp 65001 >nul
setlocal
title 打包 MaxwellPost_OinkUI.exe
cd /d "%~dp0"

if not exist "%~dp0web\dist\index.html" (
    echo [1/2] 构建 OinkUI 前端...
    pushd "%~dp0web"
    call npm.cmd run build
    if errorlevel 1 (
        popd
        echo [错误] 前端构建失败。
        pause
        exit /b 1
    )
    popd
)

echo [2/2] 使用 PyInstaller 打包单文件 exe...
py -3.12 -m PyInstaller "%~dp0MaxwellPostWeb.spec" --noconfirm --clean
if errorlevel 1 (
    echo [错误] PyInstaller 打包失败。
    pause
    exit /b 1
)

echo.
echo [完成] 单文件产物已生成：%~dp0dist\MaxwellPost_OinkUI.exe
pause
exit /b 0
