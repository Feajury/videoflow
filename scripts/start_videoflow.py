#!/usr/bin/env python3
"""
VideoFlow 启动守护脚本
- 启动 VideoFlow 管理系统
- 失败时发送飞书通知
- 适合 LaunchAgent 开机自启调用
"""

import os
import json
import sys
import time
import subprocess
import logging
import signal
import fcntl
import socket

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "manage_supervisor.log")
WEB_STDOUT_LOG = os.path.join(LOG_DIR, "manage_web.stdout.log")
WEB_STDERR_LOG = os.path.join(LOG_DIR, "manage_web.stderr.log")
SUPERVISOR_LOCK_FILE = os.path.join(LOG_DIR, "manage_supervisor.lock")
PORT = 5001
HOST = "0.0.0.0"
READY_TIMEOUT_SECONDS = 30

_active_child = None
_shutdown_requested = False

os.makedirs(LOG_DIR, exist_ok=True)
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
    """检查端口是否已进入 TCP 监听状态。"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def acquire_supervisor_lock():
    """确保只有一个启动守护脚本在管理 5001。"""
    lock_file = open(SUPERVISOR_LOCK_FILE, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    return lock_file


def handle_shutdown(signum, _frame):
    """launchd 重启任务时先停止当前 Web 子进程。"""
    global _shutdown_requested
    _shutdown_requested = True
    logging.info("收到信号 %s，开始重启管理后台", signum)
    if _active_child is not None and _active_child.poll() is None:
        _active_child.terminate()


def describe_return_code(return_code: int) -> str:
    """Return a stable, searchable explanation for a child process exit."""
    if return_code < 0:
        try:
            return f"signal={signal.Signals(-return_code).name} ({return_code})"
        except ValueError:
            return f"signal={-return_code} ({return_code})"
    return f"exit_code={return_code}"


def stop_previous_playback_workers():
    """服务重启前停止旧队列消费者，避免 worker 脱离新的管理进程继续运行。"""
    queue_path = os.path.expanduser("~/.videoflow/playback_queue.json")
    try:
        with open(queue_path, encoding="utf-8") as queue_file:
            queue = json.load(queue_file)
    except (OSError, json.JSONDecodeError):
        return

    stopped = []
    workers = queue.get("workers", {}) or {}
    for device, worker in workers.items():
        if not isinstance(worker, dict):
            continue
        pid = worker.get("pid")
        if not pid:
            continue
        try:
            os.kill(int(pid), signal.SIGTERM)
            stopped.append(f"{device}:{pid}")
        except (ProcessLookupError, PermissionError, ValueError):
            pass
        worker["status"] = "stopped"
        worker["stopped_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    if stopped:
        queue["running"] = False
        queue["pid"] = None
        queue["active_task_ids"] = []
        for task in queue.get("tasks", []):
            if task.get("status") == "running":
                task["status"] = "stopped"
        temp_path = queue_path + ".startup.tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as queue_file:
                json.dump(queue, queue_file, indent=2, ensure_ascii=False)
            os.replace(temp_path, queue_path)
            logging.info("服务重启前已停止旧刷播 worker: %s", ", ".join(stopped))
        except OSError as exc:
            logging.warning("保存旧刷播 worker 状态失败: %s", exc)


def main():
    global _active_child

    logging.info("=== VideoFlow 启动开始 ===")
    supervisor_lock = acquire_supervisor_lock()
    if supervisor_lock is None:
        logging.warning("已有 VideoFlow 启动守护脚本在运行，本次启动退出")
        return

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

    # 服务重启前先清理旧队列消费者，避免新旧管理进程同时维护同一队列。
    stop_previous_playback_workers()

    # 检查端口占用，清理旧进程。launchd 的 PATH 可能不包含 /usr/sbin，
    # 因此使用绝对路径，避免服务启动时找不到 lsof。
    if check_port(PORT):
        logging.warning(f"端口 {PORT} 已被占用，尝试终止旧进程...")
        lsof_path = "/usr/sbin/lsof"
        try:
            result = subprocess.run(
                [lsof_path, "-ti", f":{PORT}"],
                capture_output=True,
                text=True,
                check=False,
            )
            for raw_pid in result.stdout.splitlines():
                try:
                    os.kill(int(raw_pid.strip()), signal.SIGKILL)
                except (ValueError, ProcessLookupError, PermissionError):
                    pass
        except OSError as exc:
            logging.error("清理端口 %s 失败: %s", PORT, exc)
            sys.exit(1)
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
    env["PYTHONUNBUFFERED"] = "1"

    # Do not discard the managed web process output: Python tracebacks and
    # Werkzeug startup errors are the primary evidence after an unexpected exit.
    with open(WEB_STDOUT_LOG, "a", encoding="utf-8", buffering=1) as stdout_log, open(
        WEB_STDERR_LOG, "a", encoding="utf-8", buffering=1
    ) as stderr_log:
        proc = subprocess.Popen(
            cmd,
            cwd=PROJECT_DIR,
            env=env,
            stdout=stdout_log,
            stderr=stderr_log,
            start_new_session=True,
        )
        _active_child = proc
        signal.signal(signal.SIGTERM, handle_shutdown)
        signal.signal(signal.SIGINT, handle_shutdown)
        signal.signal(signal.SIGHUP, handle_shutdown)

        logging.info(
            "管理系统子进程已启动 (PID: %s, parent_pid: %s, cmd: %s, stdout: %s, stderr: %s)",
            proc.pid,
            os.getpid(),
            " ".join(cmd),
            WEB_STDOUT_LOG,
            WEB_STDERR_LOG,
        )

        # 等待服务进入监听状态。管理后台初始化可能超过 3 秒，不能过早告警。
        ready = False
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if check_port(PORT):
                ready = True
                break
            time.sleep(0.5)

        if proc.poll() is not None:
            if _shutdown_requested:
                logging.info("管理后台因重启请求退出 (PID: %s)", proc.pid)
                return
            msg = f"进程异常退出 ({describe_return_code(proc.returncode)})"
            logging.error(msg)
            send_feishu_notification(f"【VideoFlow 启动失败】{msg}")
            sys.exit(1)

        if ready:
            logging.info(f"VideoFlow 启动成功 (PID: {proc.pid})")
            print(f"VideoFlow 已启动: http://127.0.0.1:{PORT} (PID: {proc.pid})")
        else:
            logging.warning(f"进程运行中但端口 {PORT} 在 {READY_TIMEOUT_SECONDS} 秒内无响应")
            send_feishu_notification(
                f"【VideoFlow 启动警告】PID={proc.pid} 运行中，但端口 {PORT} "
                f"在 {READY_TIMEOUT_SECONDS} 秒内无响应"
            )

        # 保持启动守护脚本存活，让 launchd 真正托管 Web 子进程，而不是只托管
        # 一个启动后立即退出的 wrapper。
        return_code = proc.wait()
        exit_detail = describe_return_code(return_code)
        log_method = logging.info if _shutdown_requested or return_code == 0 else logging.error
        log_method("VideoFlow 管理系统退出 (PID: %s, %s)", proc.pid, exit_detail)
        # 单次退出交给 launchd 立即恢复。只有新实例启动失败或超时才发飞书，
        # 避免每次代码重启都产生一条“异常退出”通知。
        sys.exit(return_code or 0)


if __name__ == "__main__":
    main()
