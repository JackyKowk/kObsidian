@echo off
rem 启动 kObsidian（前台运行，Ctrl+C 停止）
setlocal
cd /d %~dp0
if not exist .venv\Scripts\python.exe (
  echo [i] 首次运行：创建虚拟环境并安装依赖...
  python -m venv .venv || goto :err
  .venv\Scripts\python.exe -m pip install -U pip
  .venv\Scripts\python.exe -m pip install -r requirements.txt || goto :err
)
if not exist config.yaml (
  echo [i] 生成 config.yaml
  copy config.example.yaml config.yaml >nul
)
.venv\Scripts\python.exe -m kobs.cli init
.venv\Scripts\python.exe -m kobs.cli serve
goto :eof
:err
echo [!] 启动失败，请检查 Python 3.11+ 是否已安装并加入 PATH
pause
