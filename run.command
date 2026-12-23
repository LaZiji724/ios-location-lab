#!/bin/zsh
set -e

cd "$(dirname "$0")"

if [[ ! -x ".venv/bin/python" ]]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo
    echo "  未找到 uv。请先在终端执行：brew install uv"
    echo "  安装完后再双击 run.command。"
    echo
    read -r "?  按回车键退出..."
    exit 1
  fi

  echo "  首次运行：正在创建 Python 3.12 环境..."
  uv python install 3.12
  uv venv --python 3.12 .venv
  uv pip install --python .venv/bin/python -r requirements.txt
fi

echo
echo "  正在启动 iOS 虚拟定位工具..."
echo "  关闭本窗口或按 Ctrl-C 后，iPhone 会恢复真实定位。"
echo

exec .venv/bin/python -m server.main
