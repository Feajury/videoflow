#!/bin/bash
# ============================================================
# VideoFlow 启动脚本
# 功能：启动 VideoFlow 管理系统，失败时发送飞书通知
# 开机自启入口（LaunchAgent）
# ============================================================

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG_FILE="/tmp/videoflow-startup.log"
PORT=5001
HOST="0.0.0.0"

# 飞书通知配置（复用 golive 的 feishu_utils）
FEISHU_UTILS="$PROJECT_DIR/../golive/feishu_utils.py"
PYTHON="$PROJECT_DIR/.venv/bin/python3"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG_FILE"
}

send_feishu_notification() {
    local content="$1"
    "$PYTHON" -c "
import sys
sys.path.insert(0, '$PROJECT_DIR/../golive')
from feishu_utils import send_feishu_notification
send_feishu_notification('$content')
" 2>> "$LOG_FILE"
}

log "=== VideoFlow 启动开始 ==="

# 检查虚拟环境
VENV_DIR="$PROJECT_DIR/.venv"
if [ ! -d "$VENV_DIR" ]; then
    log "错误: 虚拟环境不存在: $VENV_DIR"
    send_feishu_notification "【VideoFlow 启动失败】虚拟环境不存在: $VENV_DIR"
    exit 1
fi

# 激活虚拟环境
source "$VENV_DIR/bin/activate"

# 检查依赖
log "检查依赖..."
"$PYTHON" -c "import flask" 2>> "$LOG_FILE" || {
    log "错误: Flask 未安装"
    send_feishu_notification "【VideoFlow 启动失败】Flask 依赖缺失，请运行: pip install -r $PROJECT_DIR/requirements.txt"
    exit 1
}

# 检查端口占用
if lsof -i :$PORT > /dev/null 2>&1; then
    log "警告: 端口 $PORT 已被占用，尝试终止旧进程..."
    lsof -ti :$PORT | xargs kill -9 2>/dev/null || true
    sleep 1
fi

# 启动服务
log "启动 VideoFlow 管理系统 (端口: $PORT)..."
cd "$PROJECT_DIR"
# 直接调用 run() 关闭 debug 模式，避免 debug 重启导致进程退出
nohup "$PYTHON" -c "
import sys
sys.path.insert(0, '$PROJECT_DIR/src')
from videoflow.manage.web import run
run(host='$HOST', port=$PORT, debug=False)
" >> "$LOG_FILE" 2>&1 &
PID=$!

# 等待服务启动
sleep 3

# 验证服务是否正常运行
if kill -0 $PID 2>/dev/null; then
    if curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:$PORT/" --connect-timeout 3 --max-time 5 2>/dev/null | grep -q "200"; then
        log "VideoFlow 启动成功 (PID: $PID)"
        echo "VideoFlow 已启动: http://127.0.0.1:$PORT (PID: $PID)"
    else
        log "警告: 进程已启动但端口无响应，检查日志..."
        send_feishu_notification "【VideoFlow 启动警告】进程已启动 (PID: $PID) 但端口 $PORT 无响应，请检查日志: $LOG_FILE"
    fi
else
    log "错误: VideoFlow 启动失败"
    send_feishu_notification "【VideoFlow 启动失败】进程异常退出，请检查日志: $LOG_FILE"
    exit 1
fi
