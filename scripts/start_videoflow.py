#!/usr/bin/env python3
"""
VideoFlow 启动守护脚本
- 启动 VideoFlow 管理系统
- 失败时发送飞书通知
- 适合 LaunchAgent 开机自启调用
"""

import os
import sys
import time
import subprocess
import logging
import urllib.request
import urllib.error

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE = "/tmp/videoflow-startup.log"
PORT = 5001
HOST = "0.0.0.0"

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="[%(asctime)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def send_feishu_notification(content: str):
    """发送飞书通知（复用 golive 的 feishu_utils）"""
    try:
        sys.path.insert(0, os.path.join(PROJECT_DIR, "..", "golive"))
        from feishu_utils import send_feishu_notification as _send

        _send(content)
    except Exception as e:
        logging.warning(f"飞书通知发送失败: {e}")


def check_port(port: int) -> bool:
    """检查端口是否被占用"""
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
        return True
    except (urllib.error.URLError, ConnectionRefusedError, OSError):
        return False


def main():
    logging.info("=== VideoFlow 启动开始 ===")

    # 使用虚拟环境的 Python
    venv_python = os.path.join(PROJECT_DIR, ".venv", "bin", "python3")
    if not os.path.exists(venv_python):
        msg = f"虚拟环境 Python 不存在: {venv_python}"
        logging.error(msg)
        send_feishu_notification(f"【VideoFlow 启动失败】{msg}")
        sys.exit(1)

    # 检查依赖
    try:
        subprocess.run(
            [venv_python, "-c", "import flask"],
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        msg = "Flask 依赖缺失"
        logging.error(msg)
        send_feishu_notification(f"【VideoFlow 启动失败】{msg}，请运行: pip install -r {PROJECT_DIR}/requirements.txt")
        sys.exit(1)

    # 检查端口占用，清理旧进程
    if check_port(PORT):
        logging.warning(f"端口 {PORT} 已被占用，尝试终止旧进程...")
        subprocess.run(["lsof", "-ti", f":{PORT}"], capture_output=True)
        subprocess.run(
            f"lsof -ti :{PORT} | xargs kill -9 2>/dev/null",
            shell=True,
        )
        time.sleep(1)

    # 启动服务
    logging.info(f"启动 VideoFlow 管理系统 (端口: {PORT})...")
    cmd = [
        venv_python,
        "-m",
        "videoflow",
        "manage",
        "web",
        "--host",
        HOST,
        "--port",
        str(PORT),
    ]

    # 修改 cli.py 中 debug 默认值为 False，或者直接调用 run()
    # 这里用环境变量方式启动，然后 patch 掉 debug
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(PROJECT_DIR, "src")

    proc = subprocess.Popen(
        cmd,
        cwd=PROJECT_DIR,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    # 等待服务启动
    time.sleep(3)

    # 验证
    if proc.poll() is not None:
        msg = f"进程异常退出 (exit code: {proc.returncode})"
        logging.error(msg)
        send_feishu_notification(f"【VideoFlow 启动失败】{msg}")
        sys.exit(1)

    if check_port(PORT):
        logging.info(f"VideoFlow 启动成功 (PID: {proc.pid})")
        print(f"VideoFlow 已启动: http://127.0.0.1:{PORT} (PID: {proc.pid})")
    else:
        logging.warning(f"进程运行中但端口 {PORT} 无响应")
        send_feishu_notification(
            f"【VideoFlow 启动警告】进程已启动 (PID: {proc.pid}) 但端口 {PORT} 无响应"
        )


if __name__ == "__main__":
    main()
