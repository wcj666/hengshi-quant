#!/bin/bash
set -u
printf '%s\n' '=== 衡势网页版本检查（不修改任何配置） ==='
APP="$HOME/Library/Application Support/AshareAB/app"
PY="$APP/.venv/bin/python"
if [ -x "$PY" ]; then
  "$PY" "$(dirname "$0")/setup_autostart.py" --verify-build || echo '构建检查未通过，请查看上面的页面或接口。'
else
  echo '未找到已安装的 Python 环境。'
fi
printf '\n%s\n' '8765端口进程：'
/usr/sbin/lsof -nP -iTCP:8765 -sTCP:LISTEN || true
read -r -p '按回车关闭窗口... ' _
