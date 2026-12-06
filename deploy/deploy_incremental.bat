@echo off
chcp 936 >nul
REM 增量包一键部署：把本脚本与 incremental_since_*.zip 放在项目根（同一目录），双击即可解压覆盖
set "ROOT=%~dp0"
set "ZIP="
for /f "delims=" %%f in ('dir /b /o-d "%ROOT%incremental_since_*.zip" 2^>nul') do set "ZIP=%ROOT%%%f" & goto :found
:found
if not defined ZIP (echo [错误] 没找到 incremental_since_*.zip（请把它和本脚本放同一目录） & pause & exit /b 1)
echo [信息] 准备解压覆盖：%ZIP%
echo [提示] 请确保目标机已处于 v1.1 状态（本增量包基于 v1.1）；否则请先部署 v1.1 全量包。
tar -xf "%ZIP%" -C "%ROOT%"
if errorlevel 1 (echo [错误] 解压失败（需 Windows 10+ 自带 tar；或改用资源管理器解压到项目根覆盖） & pause & exit /b 1)
echo [完成] 增量文件已覆盖到项目根。请重启服务（exe 部署需重新 build_exe）。
pause
