#!/usr/bin/env python3
"""
Bilibili Play Count Bot v6 — Python 版
ADB 连接检查 + 断连自动重连 + 固定端口 5555 流程 + 页面状态检测
在 Mac 上运行，通过 ADB 控制 Android 手机
支持多个视频链接轮询刷播，每个视频播放时长 15~25s 随机

用法:
  python3 scripts/bilibili_play.py \
    --urls "BV1xx:50,BV1yy:50,BV1zz:50,BV1aa:50" \
    --mode round-robin --no-switch --device 192.168.x.x:5555

--device 参数支持三种格式:
  <usb-serial>       — USB 串号
  192.168.x.x:5555   — IP:固定端口
  192.168.x.x        — 纯 IP，程序自动执行固定端口 5555 流程
"""

import argparse
from datetime import datetime
import fcntl
import json
import math
import os
import random
import re
import signal
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET


# ── 视频条目 ──────────────────────────────────────────────────────────

class VideoEntry:
    def __init__(self, url, bv, target):
        self.url = url
        self.bv = bv
        self.target = target
        self.task_id = None
        self.played = 0
        self.blocked = False


# ── 全局状态 ──────────────────────────────────────────────────────────

device_id = os.environ.get("VIDEOFLOW_ADB_DEVICE", "")
running = True
total_completed = 0
last_rr_index = -1
video_count = 0

# 播放时长范围（秒）
play_min = 15
play_max = 25

# 休息间隔 base 下限（默认 20）
base_rest_floor = 20

# 解锁密码
unlock_password = "920423"

# 屏幕亮度值（0~255，5 为极低亮度）
screen_brightness = 5

# 屏幕尺寸缓存
_screen_size = None

# 调试模式
debug = False

# 单个 BV 的共享限流：24 小时内最多成功 200 次。
rate_limit_state_path = os.path.expanduser("~/.videoflow/playback_rate_limit.json")
queue_manager_log_path = os.path.expanduser("~/.videoflow/logs/playback_queue_manager.log")
worker_heartbeat_path = ""
worker_heartbeat_phase = "starting"
worker_heartbeat_bv = ""
last_play_failure_reason = ""
rate_limit_max = 200
rate_limit_window = 24 * 60 * 60


def dbg(msg):
    """调试模式下打印日志"""
    if debug:
        print(f"  [DBG] {msg}")


def log_timestamp():
    """返回带时区的本地日志时间。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def queue_manager_log(message):
    """写入任务池日志，和每台设备的播放器输出分离。"""
    os.makedirs(os.path.dirname(queue_manager_log_path), exist_ok=True)
    lock_path = queue_manager_log_path + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            with open(queue_manager_log_path, "a", encoding="utf-8") as log_file:
                log_file.write(f"[{log_timestamp()}] {message}\n")
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def update_worker_heartbeat(phase="running", bv=""):
    """写入设备 worker 心跳，供管理进程识别卡死而非仅看 PID。"""
    global worker_heartbeat_phase, worker_heartbeat_bv
    worker_heartbeat_phase = phase
    if bv:
        worker_heartbeat_bv = bv
    if not worker_heartbeat_path:
        return
    payload = {
        "pid": os.getpid(),
        "device": device_id,
        "at": time.time(),
        "phase": worker_heartbeat_phase,
        "bv": worker_heartbeat_bv,
    }
    temp_path = f"{worker_heartbeat_path}.{os.getpid()}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as heartbeat_file:
            json.dump(payload, heartbeat_file, ensure_ascii=False)
            heartbeat_file.flush()
            os.fsync(heartbeat_file.fileno())
        os.replace(temp_path, worker_heartbeat_path)
    except OSError as exc:
        dbg(f"worker 心跳写入失败: {exc}")


def _rate_limit_update(bv, reservation_id=None, action="reserve"):
    """原子地预约/确认/释放一次播放，兼容多个刷播进程并发运行。"""
    state_path = rate_limit_state_path
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    lock_path = state_path + ".lock"
    now = time.time()
    cutoff = now - rate_limit_window

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(state_path, "r", encoding="utf-8") as state_file:
                    state = json.load(state_file)
            except (FileNotFoundError, json.JSONDecodeError):
                state = {"reservations": [], "cooldowns": {}}

            reservations = list(state.get("reservations", []))
            cooldowns = {
                str(key): float(value)
                for key, value in state.get("cooldowns", {}).items()
                if value
            }

            if action == "reserve":
                current = [item for item in reservations if item.get("bv") == bv]
                cooldown_at = cooldowns.get(bv)
                if cooldown_at and now - cooldown_at < rate_limit_window:
                    return None, rate_limit_max
                if cooldown_at:
                    cooldowns.pop(bv, None)
                    reservations = [item for item in reservations if item.get("bv") != bv]
                    current = []
                elif len(current) >= rate_limit_max:
                    # 达到 200 次后采用固定冷却：必须等最后一次成功
                    # 刷播满 24 小时，才能整体清空该 BV 的记录。
                    last_at = max(float(item.get("at", 0)) for item in current)
                    if now - last_at < rate_limit_window:
                        cooldowns[bv] = last_at
                        return None, len(current)
                    reservations = [item for item in reservations if item.get("bv") != bv]
                    current = []
                else:
                    # 尚未达到上限时，清理普通的过期记录；一旦达到 200，
                    # 上面的固定冷却规则优先，不会因最早记录过期提前放行。
                    reservations = [
                        item for item in reservations
                        if item.get("bv") != bv or float(item.get("at", 0)) >= cutoff
                    ]
                    current = [item for item in reservations if item.get("bv") == bv]
                token = uuid.uuid4().hex
                reservations.append({"id": token, "bv": bv, "at": now})
                if len(current) + 1 >= rate_limit_max:
                    cooldowns[bv] = now
                result = token, len(current) + 1
            elif action == "release":
                released = next(
                    (item for item in reservations if item.get("id") == reservation_id),
                    None,
                )
                reservations = [item for item in reservations if item.get("id") != reservation_id]
                if released and cooldowns.get(bv) == float(released.get("at", 0)):
                    cooldowns.pop(bv, None)
                result = True, len([item for item in reservations if item.get("bv") == bv])
            else:
                raise ValueError(f"未知限流操作: {action}")

            temp_path = f"{state_path}.{os.getpid()}.tmp"
            with open(temp_path, "w", encoding="utf-8") as state_file:
                json.dump(
                    {"reservations": reservations, "cooldowns": cooldowns},
                    state_file,
                    ensure_ascii=False,
                )
                state_file.flush()
                os.fsync(state_file.fileno())
            os.replace(temp_path, state_path)
            return result
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def reserve_playback(bv):
    """预约一次播放；达到 24 小时上限时返回 None。"""
    return _rate_limit_update(bv, action="reserve")


def release_playback(bv, reservation_id):
    """播放失败时释放预约，不占用成功播放额度。"""
    _rate_limit_update(bv, reservation_id=reservation_id, action="release")


# ── 信号处理 ──────────────────────────────────────────────────────────

def setup_signal_handler():
    def handler(sig, frame):
        global running
        if running:
            print("\n\n⚠️  收到中断信号，正在优雅退出...")
            running = False
            update_worker_heartbeat("stopping")
            try:
                queue_manager_log(
                    f"【Worker退出】设备={device_id} | 信号={signal.Signals(sig).name} | PID={os.getpid()}"
                )
            except Exception:
                pass
            # 先阻止主循环继续领取新任务；清理命令即使设备已离线也不能
            # 阻塞 worker 退出，最后始终尝试清理本 worker 的 ADB 会话。
            try:
                restore_brightness()
                keep_screen_on(False)
            except BaseException as exc:
                print(f"  ⚠️ 屏幕状态清理失败: {exc}")
            finally:
                disconnect_adb_session()
            print("👋 已清理")

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


# ── ADB 连接管理 ──────────────────────────────────────────────────────

def disconnect_adb_session():
    """退出 worker 时断开它独占的 TCP ADB 会话。

    每个队列 worker 绑定一台设备，因此这里只断开当前 device_id，
    不影响其他设备的 worker。设备已经 offline/不存在时也快速返回，
    避免退出流程被 ADB 卡住。
    """
    if not device_id or ":" not in device_id:
        print(f"  ℹ️ 设备 {device_id or '未知'} 不是 TCP 会话，跳过 ADB 断开")
        return
    try:
        result = subprocess.run(
            ["adb", "disconnect", device_id],
            capture_output=True,
            text=True,
            timeout=5,
        )
        detail = (result.stdout or result.stderr or "").strip()
        if result.returncode == 0:
            message = f"  🔌 已断开 ADB 会话: {device_id} | {detail or '完成'}"
            print(message)
            try:
                queue_manager_log(f"【Worker断开ADB】设备={device_id} | 结果={detail or '完成'}")
            except Exception:
                pass
        else:
            message = f"  ⚠️ ADB 会话断开失败: {device_id} | {detail or f'返回码={result.returncode}'}"
            print(message)
            try:
                queue_manager_log(f"【Worker断开ADB失败】设备={device_id} | 结果={detail or f'返回码={result.returncode}'}")
            except Exception:
                pass
    except subprocess.TimeoutExpired:
        print(f"  ⚠️ ADB 会话断开超时: {device_id}")
        try:
            queue_manager_log(f"【Worker断开ADB超时】设备={device_id}")
        except Exception:
            pass
    except FileNotFoundError:
        print("  ⚠️ 未找到 adb 命令，跳过 ADB 会话断开")
    except Exception as exc:
        print(f"  ⚠️ ADB 会话断开异常: {device_id} | {exc}")

def raw_adb(*args):
    """执行 adb 命令（不带 -s deviceID 参数），用于连接管理"""
    try:
        result = subprocess.run(
            ["adb"] + list(args),
            capture_output=True, text=True, timeout=30
        )
        return result.stdout.strip(), result.returncode
    except FileNotFoundError:
        print("  ❌ 未找到 adb 命令")
        sys.exit(1)


def is_device_online():
    """检查目标设备是否处于 device 状态"""
    out, _ = raw_adb("devices")
    for line in out.split("\n"):
        line = line.strip()
        fields = line.split()
        if len(fields) >= 2 and fields[0] == device_id and fields[1] == "device":
            return True
    return False


def ensure_adb_connected():
    """检测设备连接状态，若断连则尝试 adb connect 重连（最多 3 次）"""
    if is_device_online():
        return True

    if ":" not in device_id:
        return False

    print(f"  🔌 设备 {device_id} 不在线，尝试重连...")
    for i in range(3):
        if i > 0:
            print(f"  ⏳ 第 {i + 1} 次重试（间隔 3 秒）...")
            time.sleep(3)
        out, _ = raw_adb("connect", device_id)
        if is_device_online():
            print(f"  ✅ 重连成功: {out.strip()}")
            return True
    print("  ❌ 重连失败（已尝试 3 次）")
    return False


def is_plain_ip(id_str):
    """判断 deviceID 是否为纯 IP 地址（不含端口号）"""
    if ":" in id_str:
        return False
    try:
        import socket
        socket.inet_pton(socket.AF_INET, id_str)
        return True
    except OSError:
        return False


def execute_fixed_port_flow(ip):
    """执行固定端口 5555 流程"""
    print("📱 检测到纯 IP 地址，执行固定端口 5555 流程")
    print("   请先在手机上执行以下操作：")
    print("   1. 开启「无线调试」")
    print("   2. 使用 adb pair 配对")
    print("   3. 获取 adb connect 命令中的随机端口号")

    reader_input = input("请输入 adb connect 命令或端口号（例如: 192.168.x.x:37417 或直接输入 37417）：").strip()

    if ":" in reader_input:
        connect_addr = reader_input
    elif reader_input.isdigit():
        connect_addr = f"{ip}:{reader_input}"
    else:
        print(f"  ❌ 无法识别的输入: {reader_input}")
        sys.exit(1)

    print(f"  🔌 连接 {connect_addr} ...")
    connected = False
    for i in range(3):
        if i > 0:
            print(f"  ⏳ 第 {i + 1} 次重试（间隔 3 秒）...")
            time.sleep(3)
        out, _ = raw_adb("connect", connect_addr)
        devices_out, _ = raw_adb("devices")
        for line in devices_out.split("\n"):
            line = line.strip()
            fields = line.split()
            if len(fields) >= 2 and fields[0] == connect_addr and fields[1] == "device":
                connected = True
                print(f"  ✅ 连接成功: {out.strip()}")
                break
        if connected:
            break
        if "connected" in out or "already" in out:
            connected = True
            print(f"  ✅ 连接成功: {out.strip()}")
            break
        time.sleep(2)
        devices_out, _ = raw_adb("devices")
        for line in devices_out.split("\n"):
            line = line.strip()
            fields = line.split()
            if len(fields) >= 2 and fields[0] == connect_addr and fields[1] == "device":
                connected = True
                break
        if connected:
            break

    if not connected:
        print(f"  ❌ 连接 {connect_addr} 失败（已重试 3 次）")
        sys.exit(1)

    print("  🔧 执行 adb tcpip 5555...")
    out, err = raw_adb("-s", connect_addr, "tcpip", "5555")
    print(f"  ✅ tcpip 5555 成功: {out.strip()}")

    print("  ⏳ 等待 3 秒...")
    time.sleep(3)

    port5555_addr = f"{ip}:5555"
    print(f"  🔌 连接固定端口 {port5555_addr} ...")
    out, _ = raw_adb("connect", port5555_addr)
    print(f"  ✅ 固定端口连接: {out.strip()}")

    time.sleep(2)
    devices_out, _ = raw_adb("devices")
    found = False
    for line in devices_out.split("\n"):
        line = line.strip()
        fields = line.split()
        if len(fields) >= 2 and fields[0] == port5555_addr and fields[1] == "device":
            found = True
            break

    if not found:
        time.sleep(2)
        devices_out, _ = raw_adb("devices")
        for line in devices_out.split("\n"):
            line = line.strip()
            fields = line.split()
            if len(fields) >= 2 and fields[0] == port5555_addr and fields[1] == "device":
                found = True
                break

    if not found:
        print(f"  ❌ 验证失败：设备 {port5555_addr} 未处于 device 状态")
        sys.exit(1)

    global device_id
    device_id = port5555_addr
    print(f"  ✅ 固定端口 5555 流程完成，设备 ID 已更新为: {device_id}")


def check_adb_on_startup():
    """在程序启动时检查 ADB 连接状态，失败则退出"""
    print("🔌 检查 ADB 连接状态...")

    print("  📡 启动 ADB server...")
    _, err = raw_adb("start-server")
    if err != 0:
        print(" ❌ 失败")
        sys.exit(1)
    print(" ✅")

    if is_plain_ip(device_id):
        execute_fixed_port_flow(device_id)
        return

    if is_device_online():
        print(f"  ✅ 设备 {device_id} 状态: device")
        return

    out, _ = raw_adb("devices")
    for line in out.split("\n"):
        line = line.strip()
        if line.startswith(device_id):
            fields = line.split()
            if len(fields) >= 2:
                status = fields[1]
                if status == "offline":
                    print(f"  ❌ 设备 {device_id} 状态为 offline，请检查设备连接")
                    sys.exit(1)
                elif status == "unauthorized":
                    print(f"  ❌ 设备 {device_id} 未授权 (unauthorized)，请在设备上允许 USB 调试")
                    sys.exit(1)
                else:
                    print(f"  ❌ 设备 {device_id} 状态异常: {status}")
                    sys.exit(1)

    print(f"  ⚠️ 设备 {device_id} 未连接")
    if ":" not in device_id:
        print("  ❌ 设备 ID 不含 IP:Port，无法自动连接，请先通过 USB 连接")
        sys.exit(1)

    print(f"  🔌 尝试连接 {device_id} ...")
    if not ensure_adb_connected():
        print(f"  ❌ 连接设备 {device_id} 失败（已重试 3 次），请检查：")
        print("     1. 设备是否开启无线 ADB 调试")
        print("     2. IP 和端口是否正确")
        print("     3. adb pair 是否已完成")
        sys.exit(1)


# ── ADB 执行 ─────────────────────────────────────────────────────────

def adb_exec(*args, timeout=30):
    """执行 adb 命令（带 -s deviceID 参数）"""
    global last_play_failure_reason
    full_args = ["-s", device_id] + list(args)
    dbg(f"adb {' '.join(full_args)}")
    try:
        result = subprocess.run(
            ["adb"] + full_args,
            capture_output=True, text=True, timeout=timeout
        )
        out = result.stdout.strip()
        if result.returncode != 0:
            dbg(f"返回码={result.returncode}, stderr={result.stderr.strip()[:200]}")
            if not is_device_online():
                print(f"  ⚠️ 设备 {device_id} 断连，尝试重连...")
                if ensure_adb_connected():
                    result = subprocess.run(
                        ["adb"] + full_args,
                        capture_output=True, text=True, timeout=30
                    )
                    out = result.stdout.strip()
                    if result.returncode == 0:
                        dbg(f"重连后成功, 输出={out[:200]}")
                        return out
                    print(f"  ❌ 重试后仍然失败")
                else:
                    print(f"  ❌ 设备重连失败，终止脚本")
                restore_brightness()
                keep_screen_on(False)
                sys.exit(1)
        else:
            dbg(f"输出={out[:200]}")
        return out
    except subprocess.TimeoutExpired:
        last_play_failure_reason = f"ADB 命令超时: {' '.join(str(arg) for arg in args)}"
        print(f"  ⚠️ adb 命令超时 ({timeout}s): {' '.join(str(arg) for arg in args)}")
        dbg(f"adb timeout device={device_id} args={args}")
        return ""
    except FileNotFoundError:
        print("  ❌ 未找到 adb 命令")
        sys.exit(1)


def adb_shell(cmd, timeout=30):
    """执行 adb shell 命令"""
    return adb_exec("shell", cmd, timeout=timeout)


# ── 屏幕尺寸 ────────────────────────────────────────────────────────

def get_screen_size():
    """获取屏幕分辨率 (width, height)，带缓存"""
    global _screen_size
    if _screen_size:
        return _screen_size
    out = adb_shell("wm size")
    m = re.search(r"(\d+)x(\d+)", out)
    if m:
        _screen_size = (int(m.group(1)), int(m.group(2)))
        return _screen_size
    _screen_size = (1080, 2400)
    return _screen_size


# ── 页面状态检测（核心新功能） ──────────────────────────────────────

def dump_ui():
    """获取当前页面的 UI 树 XML，返回解析后的根节点"""
    dbg("开始 uiautomator dump...")
    adb_shell("uiautomator dump /sdcard/_vf_ui.xml", timeout=60)
    time.sleep(0.3)
    xml_out = adb_shell("cat /sdcard/_vf_ui.xml", timeout=10)
    if not xml_out or not xml_out.startswith("<?xml"):
        dbg(f"dump 失败，内容: {xml_out[:100] if xml_out else '空'}")
        return None
    dbg(f"dump 成功，XML 长度={len(xml_out)}")
    try:
        return ET.fromstring(xml_out)
    except ET.ParseError as e:
        dbg(f"XML 解析失败: {e}")
        return None


def _collect_text_and_desc(node, texts=None, descs=None):
    """递归收集 UI 树中所有 text 和 content-desc"""
    if texts is None:
        texts = []
    if descs is None:
        descs = []
    t = node.get("text", "")
    if t:
        texts.append(t)
    d = node.get("content-desc", "")
    if d:
        descs.append(d)
    for child in node:
        _collect_text_and_desc(child, texts, descs)
    return texts, descs


def check_page_status():
    """检测当前页面状态，返回 (status, detail)

    status:
      "ok"        — 正常视频页面
      "error_412" — 412 风控页
      "error_419" — 419 风控挑战页
      "error_429" — 429 限流页
      "error_other" — 其他错误页
      "not_bilibili" — 不在 B站页面
      "unknown"   — 无法判断
    """
    root = dump_ui()
    if root is None:
        return "unknown", "无法 dump UI"

    texts, descs = _collect_text_and_desc(root)
    all_text = " ".join(texts + descs).lower()
    resource_ids = [node.get("resource-id", "").lower() for node in root.iter("node")]
    dbg(f"页面文本: {texts[:10]}")
    dbg(f"页面描述: {descs[:10]}")

    # 412 风控检测
    error_kw_412 = ["风控", "安全验证", "人机验证", "滑动验证", "请验证", "访问受限"]
    if any(kw in all_text for kw in error_kw_412):
        return "error_412", "触发 412 风控"

    # 419 检测 — 只匹配独立出现的关键词，避免 "14.9万" 误判 "429"
    error_kw_419 = ["访问被拒绝", "请求过于频繁", "请完成验证", "captcha"]
    error_kw_429 = ["too many requests", "请求过多", "rate limit"]

    is_419 = any(kw in all_text for kw in error_kw_419)
    is_429 = any(kw in all_text for kw in error_kw_429)

    # B站视频页本身会显示“419播放”一类播放量；只有没有视频页特征时，
    # 才把孤立的 419/429 数字当成错误码。明确的风控文案仍优先拦截。
    video_page_markers = ["立即播放", "下载 app", "打开app", "播放"]
    has_video_page = (
        any(marker in all_text for marker in video_page_markers)
        or any("bilibili" in rid and "player" in rid for rid in resource_ids)
    )

    # 单独检测 "419" 和 "429"，要求是独立数字（前后是空格或标点）
    if not has_video_page and re.search(r'(?<!\d)419(?!\d)', all_text):
        is_419 = True
    if not has_video_page and re.search(r'(?<!\d)429(?!\d)', all_text):
        is_429 = True

    if is_419:
        return "error_419", "触发 419 风控"

    # 429 检测
    if is_429:
        return "error_429", "触发 429 限流"

    # 其他错误。视频页的播放量可能恰好是 404，不能仅凭数字把正常页
    # 判成错误页；明确错误文案和 net::err 仍始终有效。
    explicit_page_error = any(kw in all_text for kw in ["页面不存在", "无法访问", "net::err"])
    numeric_404 = not has_video_page and re.search(r"(?<!\d)404(?!\d)", all_text)
    if explicit_page_error or numeric_404:
        return "error_other", "页面加载错误"

    # B站正常页面检测 — 要求看到实际页面内容，URL 栏里的 "bilibili" 不算
    if has_video_page:
        return "ok", "正常页面"

    # 不在 B站
    if "chrome" in all_text and "bilibili" not in all_text:
        return "not_bilibili", "未在 B站页面"

    return "unknown", f"无法判断（文本片段: {' '.join(texts[:3])}）"


def get_page_info():
    """从 UI 树提取页面信息：URL、标题、播放量"""
    root = dump_ui()
    if root is None:
        return {}

    info = {}

    # 提取 URL（Chrome 地址栏）
    for node in root.iter("node"):
        rid = node.get("resource-id", "")
        if "url_bar" in rid:
            info["url"] = node.get("text", "")
            break

    # 提取标题和播放量
    texts, descs = _collect_text_and_desc(root)
    info["texts"] = texts
    info["descs"] = descs

    # 从 content-desc 中找视频标题（跳过通用描述）
    skip_descs = {"bilibili官网", "search", "打开主页", "连接是安全的", "打开新的标签页", "自定义及控制 Google Chrome"}
    for d in descs:
        if d in skip_descs:
            continue
        if "bilibili" in d.lower():
            continue
        if len(d) > 5:
            info["title"] = d
            break

    # 从 text 中找播放量（包含 万/亿 的数字）
    for t in texts:
        if re.search(r"\d+\.?\d*[万亿]", t):
            info["view_count"] = t
            break

    return info


def find_play_button_bounds():
    """定位实际播放器或播放入口。WebView 节点可能标记不可点击，但仍响应触摸。"""
    dbg("查找「立即播放」按钮...")
    root = dump_ui()
    if root is None:
        dbg("dump 失败，无法查找按钮")
        return None
    for node in root.iter("node"):
        rid = node.get("resource-id", "").lower()
        if rid.endswith("bilibili-player"):
            pos = _bounds_center(node.get("bounds", ""))
            if pos:
                dbg(f"找到桌面播放器: bounds={node.get('bounds')}, 中心={pos}")
                return pos
    for node in root.iter("node"):
        if node.get("text", "") == "立即播放":
            pos = _bounds_center(node.get("bounds", ""))
            if pos:
                dbg(f"找到播放入口: bounds={node.get('bounds')}, clickable={node.get('clickable')}, 中心={pos}")
                return pos
    dbg("未找到「立即播放」按钮")
    return None


def _bounds_center(bounds):
    match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
    if not match:
        return None
    x1, y1, x2, y2 = (int(value) for value in match.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1 + x2) // 2, (y1 + y2) // 2


def _chrome_page_url(root):
    for node in root.iter("node"):
        if node.get("resource-id", "").endswith("url_bar"):
            return node.get("text", "").strip().lower()
    return ""


def _is_desktop_bilibili_page(root):
    url = _chrome_page_url(root)
    desktop_url = re.match(r"^(?:https?://)?(?:www\.)?bilibili\.com(?:[/:?#]|$)", url)
    has_player = any(
        node.get("resource-id", "").lower().endswith("bilibili-player")
        for node in root.iter("node")
    )
    return bool(desktop_url and has_player)


def ensure_desktop_site():
    """切换 B站移动页到桌面版，避开仅支持打开 App 的移动播放器引导。"""
    root = dump_ui()
    if root is None:
        return False
    if _is_desktop_bilibili_page(root):
        return True
    page_url = _chrome_page_url(root)
    is_mobile_page = bool(re.match(r"^(?:https?://)?m\.bilibili\.com(?:[/:?#]|$)", page_url))

    menu = next(
        (node for node in root.iter("node") if node.get("resource-id", "").endswith("menu_button")),
        None,
    )
    menu_pos = _bounds_center(menu.get("bounds", "")) if menu is not None else None
    if menu_pos is None:
        print("  ⚠️ 桌面版切换：未找到 Chrome 菜单")
        return False
    tap(*menu_pos)
    if not sleep_with_cancel(1):
        return False

    menu_root = dump_ui()
    desktop_option = next(
        (node for node in menu_root.iter("node") if node.get("text", "").strip() == "桌面版网站"),
        None,
    ) if menu_root is not None else None
    if desktop_option is None:
        key_event(4)
        print("  ⚠️ 桌面版切换：菜单中未找到桌面版网站选项")
        return False

    description = desktop_option.get("content-desc", "")
    print(f"  🖥️ 桌面版检查：页面={page_url or '未知'} | 菜单状态={description or '未提供'}")
    if "开启" in description or (not description and is_mobile_page):
        option_pos = _bounds_center(desktop_option.get("bounds", ""))
        if option_pos is None:
            key_event(4)
            return False
        dbg(f"启用桌面版网站，菜单项坐标={option_pos}")
        print(f"  🖥️ 点击桌面版网站选项 {option_pos}")
        tap(*option_pos)
    elif "关闭" in description:
        dbg("Chrome 已处于桌面版网站模式")
        key_event(4)
    else:
        print("  ⚠️ 桌面版切换：无法确认开关状态，停止操作")
        key_event(4)
        return False

    deadline = time.time() + 20
    last_page_url = ""
    while time.time() < deadline and running:
        if not sleep_with_cancel(2):
            return False
        page = dump_ui()
        if page is not None and _is_desktop_bilibili_page(page):
            print(f"  ✅ 桌面版播放器已加载：{_chrome_page_url(page)}")
            return True
        if page is not None:
            last_page_url = _chrome_page_url(page)
    print(f"  ⚠️ 切换后未确认桌面播放器，最后页面={last_page_url or '无法读取'}")
    return False


def _player_position_from_root(root):
    for node in root.iter("node"):
        text = node.get("text", "")
        match = re.search(r"(\d{1,2}):(\d{2})\s*/\s*\d{1,2}:\d{2}", text)
        if match:
            return int(match.group(1)) * 60 + int(match.group(2))
    return None


def get_player_position_seconds():
    """读取桌面播放器的当前时间；无法读取时返回 None。"""
    root = dump_ui()
    return _player_position_from_root(root) if root is not None else None


# ── IP ────────────────────────────────────────────────────────────────

def get_current_ip():
    """获取当前公网 IP"""
    out = adb_shell("curl -s --connect-timeout 5 --max-time 10 https://httpbin.org/ip")
    if out:
        try:
            data = json.loads(out)
            ip = data.get("origin", "")
            if ip:
                return ip.split(", ")[0].strip()
        except (json.JSONDecodeError, KeyError):
            pass
    return ""


# ── 屏幕 ──────────────────────────────────────────────────────────────

def unlock_device():
    print("  🔓 唤醒并解锁屏幕...")
    adb_shell("input keyevent KEYCODE_WAKEUP")
    time.sleep(1)
    w, h = get_screen_size()
    adb_shell(f"input swipe {w // 2} {h - 400} {w // 2} {h // 2} 300")
    time.sleep(2)
    adb_shell(f"input text {unlock_password}")
    time.sleep(1)
    for attempt in range(3):
        if not is_device_online():
            dbg(f"解锁时设备离线，重试 {attempt + 1}/3")
            ensure_adb_connected()
            time.sleep(2)
        adb_shell("input keyevent KEYCODE_ENTER")
        time.sleep(2)
        break
    print("  ✅ 屏幕已解锁")


def keep_screen_on(on):
    if on:
        configure_screen_keepalive()
        adb_shell("input keyevent KEYCODE_WAKEUP")
        time.sleep(1)
        w, h = get_screen_size()
        adb_shell(f"input swipe {w // 2} {h - 400} {w // 2} {h // 2} 300")
        print("  🔒 已设置屏幕常亮")
    else:
        adb_shell("svc power stayon false")
        # stay_on_while_plugged_in 会覆盖系统息屏超时；仅关闭 svc stayon 不够。
        adb_shell("settings put global stay_on_while_plugged_in 0")
        print("  🔒 已恢复屏幕自动息屏")


def sleep_device_screen():
    """任务池当前没有可执行任务时主动息屏，避免设备一直亮着。"""
    adb_shell("svc power stayon false")
    adb_shell("settings put global stay_on_while_plugged_in 0")
    adb_shell("input keyevent KEYCODE_SLEEP")
    queue_manager_log(f"【任务池空闲息屏】设备={device_id} | 原因=当前没有可执行刷播任务")
    print("  🌙 任务池暂无可刷任务，设备已息屏")


def configure_screen_keepalive():
    """重新应用屏幕常亮设置，不做滑屏，避免干扰当前页面。"""
    adb_shell("svc power stayon true")
    adb_shell("settings put global stay_on_while_plugged_in 3")


def ensure_screen_ready():
    """每轮播放前确认设备可操作，避免息屏后一直把失败记成页面超时。"""
    power_state = adb_shell("dumpsys power | grep -E 'mWakefulness=|Display Power'")
    policy_state = adb_shell("dumpsys window policy | grep -E 'isStatusBarKeyguard=|mShowingLockscreen='")
    asleep = "Asleep" in power_state or "Dozing" in power_state or "SCREEN_STATE_OFF" in policy_state
    locked = "isStatusBarKeyguard=true" in policy_state or "mShowingLockscreen=true" in policy_state
    if asleep or locked:
        queue_manager_log(
            f"【播放前唤醒】设备={device_id} | 屏幕={'息屏' if asleep else '亮屏'} | "
            f"锁屏={'是' if locked else '否'} | 执行唤醒解锁"
        )
        unlock_device()
    else:
        adb_shell("input keyevent KEYCODE_WAKEUP")
    configure_screen_keepalive()


def resume_after_forced_rest():
    """强制休息结束后恢复设备状态，避免部分安卓机息屏后页面操作失效。"""
    wake_state = adb_shell("dumpsys power | grep -E 'mWakefulness=|Display Power'")
    asleep = "Asleep" in wake_state or "Dozing" in wake_state
    queue_manager_log(
        f"【休息后恢复】设备={device_id} | 屏幕状态={'休眠' if asleep else '唤醒/未知'}"
    )
    if asleep:
        unlock_device()
    else:
        adb_shell("input keyevent KEYCODE_WAKEUP")
        time.sleep(1)
    keep_screen_on(True)


# ── 亮度 ──────────────────────────────────────────────────────────────

def set_low_brightness():
    print("  🔆 调低屏幕亮度（省电模式）...")
    adb_shell("settings put system screen_brightness_mode 0")
    adb_shell(f"settings put system screen_brightness {screen_brightness}")
    print("  ✅ 亮度已调低")


def restore_brightness():
    print("  🔆 恢复屏幕亮度...")
    adb_shell("settings put system screen_brightness_mode 1")
    print("  ✅ 亮度已恢复自动模式")


# ── 点击 ──────────────────────────────────────────────────────────────

def tap(x, y):
    adb_shell(f"input tap {x} {y}")


def input_text(text):
    escaped = "'" + text + "'"
    adb_shell(f"input text {escaped}")


def key_event(code):
    adb_shell(f"input keyevent {code}")


# ── 浏览器 ────────────────────────────────────────────────────────────

def close_chrome():
    adb_shell("am force-stop com.android.chrome")
    time.sleep(2)


def open_incognito_tab():
    adb_shell("am start -a org.chromium.chrome.browser.incognito.OPEN_PRIVATE_TAB")


# ── 播放单次视频 ──────────────────────────────────────────────────────

def play_video(url, play_seconds, need_wait):
    global total_completed, last_play_failure_reason

    last_play_failure_reason = "播放流程返回失败，未记录到具体原因"

    prefix = f"  [{total_completed + 1}]"
    ensure_screen_ready()
    w, h = get_screen_size()

    print(f"{prefix} 🚫 关闭浏览器")
    close_chrome()
    dbg(f"URL={url}, play_seconds={play_seconds}, need_wait={need_wait}")
    if not running:
        return False

    print(f"{prefix} 🌐 打开无痕模式...")
    try:
        open_incognito_tab()
    except Exception as e:
        print(f"{prefix} ⚠️  打开无痕模式失败: {e}")
        return False
    dbg("等待 4 秒让无痕模式就绪...")
    if not sleep_with_cancel(4):
        return False

    if need_wait:
        wait_time = calc_rest_seconds(video_count)
        print(f"{prefix} ⏳ 等待 {wait_time} 秒...")
        if not sleep_with_cancel(wait_time):
            return False

    # ── 输入 URL ──
    print(f"{prefix} ⌨️  输入 URL...")
    addr_bar_x = int(w * 0.48)
    addr_bar_y = int(h * 0.073)
    dbg(f"地址栏坐标: ({addr_bar_x}, {addr_bar_y})")
    tap(addr_bar_x, addr_bar_y)
    if not sleep_with_cancel(2):
        return False

    input_ok = True
    try:
        input_text(url)
        dbg(f"URL 输入成功: {url}")
    except Exception as e:
        input_ok = False
        dbg(f"URL 输入失败: {e}")

    if not input_ok:
        print(f"{prefix} ⚠️  输入 URL 失败，改用 am start")
        close_chrome()
        adb_shell(f"am start -a android.intent.action.VIEW -d {url} -n com.android.chrome/com.google.android.apps.chrome.Main")
    else:
        key_event(66)  # ENTER

    if not running:
        return False

    # ── 立即连续检查 3 次（捕获一闪而过的 412/419/429）──
    for check_idx in range(3):
        time.sleep(0.5 if check_idx > 0 else 0)
        status, detail = check_page_status()
        dbg(f"[即时检查 {check_idx + 1}/3] 页面状态: {status} — {detail}")
        if status in ("error_412", "error_419", "error_429"):
            print(f"{prefix}    🚫 {detail}，等待自动刷新...")
            time.sleep(15)
            break

    # ── 等待页面加载 + 风控检测 ──
    print(f"{prefix} ⏳ 等待页面加载...")
    page_ready = False
    blocked = False
    max_wait = 20
    start_wait = time.time()
    dbg(f"开始轮询页面状态，最长等待 {max_wait}s...")

    while time.time() - start_wait < max_wait:
        if not running:
            return False
        time.sleep(3)

        status, detail = check_page_status()
        elapsed = int(time.time() - start_wait)
        dbg(f"[{elapsed}s] 页面状态: {status} — {detail}")

        if status == "ok":
            page_ready = True
            print(f"{prefix}    ✅ 页面加载完成 ({elapsed}s)")
            break
        elif status in ("error_412", "error_419", "error_429"):
            if not blocked:
                blocked = True
                max_wait = 35
                print(f"{prefix}    🚫 检测到 {detail}，等待自动刷新...")
                dbg(f"风控拦截，延长等待到 {max_wait}s")
            else:
                print(f"{prefix}    ⏳ 仍在等待刷新... ({elapsed}s)")
        elif status == "not_bilibili":
            print(f"{prefix}    ⚠️  未在 B站页面，重试...")
            dbg("非 B站页面，用 am start 重新加载")
            close_chrome()
            adb_shell(f"am start -a android.intent.action.VIEW -d {url} -n com.android.chrome/com.google.android.apps.chrome.Main")
            blocked = False
            max_wait = 20
            start_wait = time.time()

    if not page_ready:
        last_play_failure_reason = f"页面加载超时 {max_wait}s，最后状态={status}: {detail}"
        print(f"{prefix} ❌ 页面加载超时 ({max_wait}s)")
        dbg(f"页面加载超时，最后状态: {status}")
        close_chrome()
        return False

    # 移动版只显示“打开 App”引导，切换到桌面版后才能使用网页播放器。
    if not ensure_desktop_site():
        last_play_failure_reason = "未能切换到 B 站桌面版网页播放器"
        print(f"{prefix} ❌ {last_play_failure_reason}")
        close_chrome()
        return False

    # ── 点击桌面播放器中心；不要点移动版“立即播放”宣传文案 ──
    play_btn = find_play_button_bounds()
    if play_btn:
        px, py = play_btn
    else:
        # 未能从 UI 树定位按钮时才使用视频区域中心作为兜底。
        px, py = int(w * 0.50), int(h * 0.28)

    player_before = get_player_position_seconds()
    print(f"{prefix} ▶️  点击网页播放器 ({px},{py})...")
    tap(px, py)

    # 不再只凭“点过了”就记成功：轮询播放器时间，确认视频时钟确实前进。
    playback_started = False
    progress_deadline = time.time() + min(20, max(10, play_seconds))
    latest_player_text = []
    while time.time() < progress_deadline and running:
        if not sleep_with_cancel(2):
            return False
        player_root = dump_ui()
        if player_root is None:
            continue
        player_texts, player_descs = _collect_text_and_desc(player_root)
        player_ui_text = " ".join(player_texts + player_descs).lower()
        latest_player_text = player_texts
        if any(marker in player_ui_text for marker in ["app内尽享高清流畅视频", "打开app，看更多精彩视频"]):
            last_play_failure_reason = "B站页面要求打开 App，网页播放器未启动"
            break
        player_now = _player_position_from_root(player_root)
        if player_now is not None and (player_before is None or player_now > player_before):
            playback_started = True
            break
        if player_now is not None and player_before is not None and player_now < player_before:
            # 视频从头重播时，00:00 后的推进也视为启动成功。
            if player_now > 0:
                playback_started = True
                break

    if not playback_started:
        if not last_play_failure_reason.startswith("B站页面要求打开 App"):
            if any("播放遇到问题" in text for text in latest_player_text):
                last_play_failure_reason = "网页播放器提示‘播放遇到问题’，播放时间未推进"
            else:
                last_play_failure_reason = "已点击网页播放器，但播放时间未推进"
        print(f"{prefix} ❌ {last_play_failure_reason}")
        dbg(f"播放器启动验证失败: {latest_player_text[:16]}")
        close_chrome()
        return False

    # ── 播放等待 ──
    print(f"{prefix} 🎬 播放中（{play_seconds} 秒）...")
    if not sleep_with_cancel(play_seconds):
        return False

    return True


def sleep_with_cancel(d):
    """可中断的 sleep，每 100ms 检查 running 状态"""
    deadline = time.time() + d
    next_heartbeat = 0.0
    while time.time() < deadline:
        if not running:
            return False
        if time.time() >= next_heartbeat:
            update_worker_heartbeat("sleeping")
            next_heartbeat = time.time() + 15
        remaining = deadline - time.time()
        if remaining < 0.1:
            time.sleep(max(remaining, 0))
        else:
            time.sleep(0.1)
    return running


# ── 解析 URL / BV ─────────────────────────────────────────────────

def extract_bv(url):
    m = re.search(r"(BV[a-zA-Z0-9]+)", url)
    return m.group(1) if m else url


def normalize_url(raw):
    raw = raw.strip()
    if raw.startswith("https://") or raw.startswith("http://"):
        return raw
    return "https://www.bilibili.com/video/" + raw


# ── 解析视频列表 ──────────────────────────────────────────────────

def parse_urls(urls_str, per_video):
    parts = urls_str.split(",")
    entries = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        target = per_video
        url_part = part
        colon_idx = part.rfind(":")
        if colon_idx > 0:
            num_str = part[colon_idx + 1:]
            url_part = part[:colon_idx]
            try:
                n = int(num_str)
                if n > 0:
                    target = n
            except ValueError:
                target = per_video
        url = normalize_url(url_part)
        bv = extract_bv(url)
        entries.append(VideoEntry(url, bv, target))
    if not entries:
        print("❌ 未解析到有效视频链接")
        sys.exit(1)
    return entries


def parse_url_file(path, per_video):
    with open(path, "r", encoding="utf-8") as f:
        lines = f.read().split("\n")
    urls = []
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("//"):
            urls.append(line)
    return parse_urls(",".join(urls), per_video)


def normalize_task_deadline(value):
    """Parse the activity deadline stored in the shared playback queue."""
    match = re.match(r"^\s*(\d{4}-\d{2}-\d{2})", str(value or ""))
    if not match:
        return ""
    deadline = match.group(1)
    try:
        datetime.strptime(deadline, "%Y-%m-%d")
    except ValueError:
        return ""
    return deadline


def task_deadline_passed(task, today=None):
    """The queue may continue through the deadline date, but not the next day."""
    deadline = normalize_task_deadline(task.get("deadline"))
    if not deadline:
        return False
    if not today:
        today = datetime.now().astimezone().date().isoformat()
    try:
        completed = int(task.get("completed", 0))
        target = int(task.get("target", 0))
    except (TypeError, ValueError):
        completed, target = 0, 0
    if task.get("status") == "done" or (target > 0 and completed >= target):
        return False
    return deadline < today


def playback_task_sort_key(task):
    """Follow the queue's current manual priority."""
    try:
        return int(task.get("priority", 999999))
    except (TypeError, ValueError):
        return 999999


def refresh_dynamic_entries(entries, queue_path, blocked_bvs=None, finished_bvs=None):
    """动态读取队列，保持最多 5 个任务并在任务退出后补位。"""
    blocked_bvs = blocked_bvs or set()
    finished_bvs = finished_bvs or set()
    try:
        with open(queue_path, encoding="utf-8") as f:
            queue = json.load(f)
    except (OSError, json.JSONDecodeError):
        return entries

    # 页面手动解除限流后，让已经在运行的 Worker 也立即解除本地黑名单。
    # 新一轮再次达到上限时，任务会重新标记为 rate_limited，因此不会持续绕过。
    manually_unlocked = {
        task.get("bv")
        for task in queue.get("tasks", [])
        if task.get("bv")
        and task.get("manual_unlock_at")
        and task.get("status") != "rate_limited"
    }
    blocked_bvs.difference_update(manually_unlocked)

    active_limit = max(1, int(queue.get("active_task_limit", 5)))
    candidates = sorted(
        [
            task for task in queue.get("tasks", [])
            if task.get("bv") not in blocked_bvs
            and task.get("bv") not in finished_bvs
            and task.get("status") in ("pending", "running", "stopped")
            and int(task.get("target", 0)) > int(task.get("completed", 0))
            and not task_deadline_passed(task)
        ],
        key=playback_task_sort_key,
    )[:active_limit]
    old_by_bv = {entry.bv: entry for entry in entries}
    refreshed = []
    for task in candidates:
        bv = task.get("bv", "")
        remaining = max(0, int(task.get("target", 0)) - int(task.get("completed", 0)))
        entry = old_by_bv.get(bv)
        if entry is None:
            entry = VideoEntry(normalize_url(bv), bv, remaining)
            entry.queue_completed = int(task.get("completed", 0))
        else:
            # 保留本进程已完成的次数，同时吸收页面/其他进程写入的进度。
            entry.target = entry.played + remaining
            entry.queue_completed = int(task.get("completed", 0))
        entry.task_id = task.get("id")
        refreshed.append(entry)
    return refreshed


def record_queue_success(queue_path, entry):
    """成功播放后直接写入 JSON 事件并更新任务完成数。"""
    if not queue_path or not entry.task_id:
        return
    lock_path = queue_path + ".lock"
    os.makedirs(os.path.dirname(queue_path), exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            with open(queue_path, encoding="utf-8") as queue_file:
                queue = json.load(queue_file)
            task = next((item for item in queue.get("tasks", []) if item.get("id") == entry.task_id), None)
            if not task:
                return
            if task.get("status") == "expired":
                return
            if task_deadline_passed(task):
                task["status"] = "expired"
                task["expired_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                task["last_error"] = f"活动已于 {task.get('deadline')} 到期，队列已停止刷播"
                temp_path = f"{queue_path}.{os.getpid()}.tmp"
                with open(temp_path, "w", encoding="utf-8") as queue_file:
                    json.dump(queue, queue_file, indent=2, ensure_ascii=False)
                    queue_file.flush()
                    os.fsync(queue_file.fileno())
                os.replace(temp_path, queue_path)
                queue_manager_log(
                    f"【任务过期】设备={device_id} | BV={entry.bv} | "
                    f"到期日={task.get('deadline')} | 停止刷播"
                )
                return
            event = {
                "event_id": uuid.uuid4().hex,
                "task_id": entry.task_id,
                "bv": entry.bv,
                "device": device_id,
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            task["completed"] = min(int(task.get("target", 0)), int(task.get("completed", 0)) + 1)
            if task["completed"] >= int(task.get("target", 0)):
                task["status"] = "done"
                task["finished_at"] = datetime.now().isoformat()
            events = queue.setdefault("playback_events", [])
            events.append(event)
            queue["playback_events"] = events[-10000:]
            temp_path = f"{queue_path}.{os.getpid()}.tmp"
            with open(temp_path, "w", encoding="utf-8") as queue_file:
                json.dump(queue, queue_file, indent=2, ensure_ascii=False)
                queue_file.flush()
                os.fsync(queue_file.fileno())
            os.replace(temp_path, queue_path)
            active_bvs = [
                item.get("bv", "")
                for item in queue.get("tasks", [])
                if item.get("status") in ("pending", "running", "stopped")
                and int(item.get("target", 0)) > int(item.get("completed", 0))
            ][: int(queue.get("active_task_limit", 5))]
            running_devices = [
                device for device, worker in (queue.get("workers", {}) or {}).items()
                if isinstance(worker, dict) and worker.get("status") == "running"
            ]
            queue_manager_log(
                f"【完成+1】设备={device_id} | BV={entry.bv} | 活动={task.get('activity_name', '未知活动')} | "
                f"任务进度={task['completed']}/{task.get('target', 0)} | "
                f"当前刷播BV={', '.join(active_bvs) or '无'} | "
                f"运行设备={len(running_devices)}台（{', '.join(running_devices) or '无'}）"
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def mark_queue_task_rate_limited(queue_path, entry):
    """把达到 24 小时上限的任务写回共享队列，阻止调度器反复唤醒设备。"""
    if not queue_path or not entry.task_id:
        return
    lock_path = queue_path + ".lock"
    os.makedirs(os.path.dirname(queue_path), exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            with open(queue_path, encoding="utf-8") as queue_file:
                queue = json.load(queue_file)
            task = next(
                (item for item in queue.get("tasks", []) if item.get("id") == entry.task_id),
                None,
            )
            if not task or task.get("status") == "done":
                return
            changed = False
            if task_deadline_passed(task):
                task["status"] = "expired"
                task["expired_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                task["last_error"] = f"活动已于 {task.get('deadline')} 到期，队列已停止刷播"
                task.pop("rate_limited_at", None)
                changed = True
            elif task.get("status") != "rate_limited":
                task["status"] = "rate_limited"
                task["rate_limited_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                task["last_error"] = "该 BV 已达到 24 小时刷播上限"
                task["manual_unlock_at"] = None
                changed = True
            if changed:
                temp_path = f"{queue_path}.{os.getpid()}.tmp"
                with open(temp_path, "w", encoding="utf-8") as queue_file:
                    json.dump(queue, queue_file, indent=2, ensure_ascii=False)
                    queue_file.flush()
                    os.fsync(queue_file.fileno())
                os.replace(temp_path, queue_path)
                if task.get("status") == "expired":
                    queue_manager_log(
                        f"【任务过期】设备={device_id} | BV={entry.bv} | "
                        f"到期日={task.get('deadline')} | 停止刷播"
                    )
                else:
                    queue_manager_log(
                        f"【任务标记限流】设备={device_id} | BV={entry.bv} | "
                        "任务状态=24小时限流，冷却结束后自动恢复"
                    )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


# ── 轮询策略 ──────────────────────────────────────────────────────

def select_next_video(entries, mode):
    global last_rr_index

    candidates = [i for i, e in enumerate(entries) if not e.blocked and e.played < e.target]
    if not candidates:
        return None

    if mode == "random":
        idx = random.choice(candidates)
        return entries[idx]
    elif mode == "balanced":
        best_idx = candidates[0]
        best_ratio = entries[best_idx].played / max(entries[best_idx].target, 1)
        for idx in candidates[1:]:
            r = entries[idx].played / max(entries[idx].target, 1)
            if r < best_ratio:
                best_idx = idx
                best_ratio = r
        return entries[best_idx]
    else:  # round-robin
        for i in range(len(candidates)):
            idx = (last_rr_index + 1 + i) % len(entries)
            if not entries[idx].blocked and entries[idx].played < entries[idx].target:
                last_rr_index = idx
                return entries[idx]
        return entries[candidates[0]]


# ── 随机播放时长 ──────────────────────────────────────────────────

def random_play_seconds():
    return random.randint(play_min, play_max)


# ── 自动计算休息间隔 ──────────────────────────────────────────────

def calc_rest_seconds(cnt):
    min_r = 60.0 / cnt - play_min
    base = int(min_r)
    if min_r > base:
        base += 1
    if base < base_rest_floor:
        base = base_rest_floor
    jitter = random.randint(0, 10)
    return base + jitter


# ── 主函数 ────────────────────────────────────────────────────────────

def main():
    global device_id, running, total_completed, video_count, unlock_password
    global worker_heartbeat_path
    global play_min, base_rest_floor

    parser = argparse.ArgumentParser(
        description="Bilibili 播放量 Bot v6 — Python 版（含页面检测）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--urls", default="", help="视频链接列表，逗号分隔（如 \"BV1xx,BV1yy\" 或 \"BV1xx:20,BV1yy:30\"）")
    parser.add_argument("--per-video", type=int, default=30, help="每个视频的播放次数（被 --urls 中的 :N 覆盖）")
    parser.add_argument("--url-file", default="", help="从文件读取视频列表")
    parser.add_argument("--mode", default="round-robin", choices=["round-robin", "random", "balanced"], help="轮询模式")
    parser.add_argument("--device", default=os.environ.get("VIDEOFLOW_ADB_DEVICE", ""), help="设备 ID（USB 串号、IP:Port 或纯 IP）")
    parser.add_argument("--unlock-password", default=unlock_password, help="设备解锁密码")
    parser.add_argument("--play-min", type=int, default=15, help="最小播放时长（秒）")
    parser.add_argument("--base-rest", type=int, default=0, help="休息间隔 base 下限（秒），0 表示自动兜底 20s")
    parser.add_argument("--rest-offset", type=int, default=0, help="队列会话中本次启动前已完成次数，用于跨任务累计每100次休息")
    parser.add_argument("--dynamic-queue", default="", help="队列消费者动态读取的队列文件")
    parser.add_argument("--debug", action="store_true", help="调试模式，输出详细日志")
    args = parser.parse_args()

    global debug
    debug = args.debug
    unlock_password = args.unlock_password
    play_min = args.play_min
    if args.base_rest > 0:
        base_rest_floor = args.base_rest

    device_id = args.device
    if args.dynamic_queue:
        safe_device = re.sub(r"[^A-Za-z0-9_.-]+", "_", device_id)
        worker_heartbeat_path = os.path.join(
            os.path.dirname(args.dynamic_queue), "logs", f"playback_worker_{safe_device}.heartbeat"
        )
        os.makedirs(os.path.dirname(worker_heartbeat_path), exist_ok=True)
        update_worker_heartbeat("starting")

    # 尽早注册信号处理，启动阶段也能在退出时清理当前设备的 ADB 会话。
    setup_signal_handler()

    # ── ADB 连接检查 ──
    check_adb_on_startup()
    print()

    # ── 获取屏幕尺寸 ──
    w, h = get_screen_size()
    print(f"📱 屏幕尺寸: {w}x{h}")

    entries = []
    if args.url_file:
        entries = parse_url_file(args.url_file, args.per_video)
    elif args.urls:
        entries = parse_urls(args.urls, args.per_video)
    else:
        print("❌ --urls 或 --url-file 参数为必填")
        parser.print_help()
        sys.exit(1)

    for e in entries:
        pass

    # ── 打印概要 ──
    print("=" * 60)
    print("🎯 Bilibili 播放量 Bot v6 — Python 版 · 页面检测 · 退避策略")
    print("=" * 60)
    print(f"  轮询模式: {args.mode}")
    print(f"  播放时长: {play_min}~{play_max} 秒（随机）")
    print(f"  设备:     {device_id}")

    print()
    print("📋 视频列表:")
    total_target = 0
    for i, e in enumerate(entries):
        print(f"  [{i + 1}] {e.bv} → {e.target} 次")
        total_target += e.target

    video_count = len(entries)
    base_rest = int(60.0 / video_count - play_min)
    if base_rest < base_rest_floor:
        base_rest = base_rest_floor
    print(f"  视频数:   {video_count} 个")
    print(f"  休息间隔: 自动计算（{base_rest}~{base_rest + 10} 秒/轮次，按播放下限 {play_min}s 算，base下限 {base_rest_floor}s）")
    print(f"  目标:     {total_target} 次播放")
    print()

    unlock_device()
    keep_screen_on(True)
    set_low_brightness()
    print()

    current_ip = ""
    success_count = 0
    fail_count = 0
    consecutive_failures = 0
    start_time = time.time()

    print()

    round_num = 0
    rate_limited_count = 0
    blocked_bvs = set()
    finished_bvs = set()

    while True:
        update_worker_heartbeat("refreshing_queue")
        if args.dynamic_queue:
            entries = refresh_dynamic_entries(entries, args.dynamic_queue, blocked_bvs, finished_bvs)
        all_done = all(e.played >= e.target for e in entries)
        if all_done or not running:
            break

        round_num += 1
        selected = select_next_video(entries, args.mode)
        if not selected:
            break

        reservation_id, used_count = reserve_playback(selected.bv)
        if reservation_id is None:
            selected.blocked = True
            blocked_bvs.add(selected.bv)
            rate_limited_count += 1
            mark_queue_task_rate_limited(args.dynamic_queue, selected)
            queue_manager_log(
                f"【视频限流】设备={device_id} | BV={selected.bv} | "
                f"24小时计数={used_count}/{rate_limit_max} | 暂停该BV"
            )
            print(f"[{log_timestamp()}] 🚫 {selected.bv} 已达到 24 小时刷播上限（{used_count}/{rate_limit_max}），本次跳过")
            continue

        play_sec = random_play_seconds()

        print("─" * 60)
        print(f"🏁 第 {round_num} 轮 — 视频: {selected.bv} ({selected.played + 1}/{selected.target}) 播放 {play_sec}s")
        update_worker_heartbeat("playing", selected.bv)

        if not running:
            release_playback(selected.bv, reservation_id)
            break

        need_wait = round_num > 1
        ok = play_video(selected.url, play_sec, need_wait)

        if ok:
            total_completed += 1
            selected.played += 1
            success_count += 1
            record_queue_success(args.dynamic_queue, selected)
            if selected.played >= selected.target:
                finished_bvs.add(selected.bv)
            print(f"[{log_timestamp()}]  ✅ 轮 {round_num} 完成 — 视频: {selected.bv} ({selected.played}/{selected.target}) | 成功: {success_count}, 失败: {fail_count}")
            update_worker_heartbeat("completed", selected.bv)
            if consecutive_failures:
                queue_manager_log(
                    f"【刷播恢复】设备={device_id} | BV={selected.bv} | "
                    f"连续失败={consecutive_failures}次后恢复成功"
                )
            consecutive_failures = 0

            if (args.rest_offset + total_completed) % 100 == 0:
                queue_manager_log(
                    f"【强制休息】设备={device_id} | 已完成={args.rest_offset + total_completed}次 | 休息=5分钟"
                )
                print("  ⏸️  已完成 100 次播放，强制休息 5 分钟...")
                if not sleep_with_cancel(5 * 60):
                    break
                resume_after_forced_rest()
                queue_manager_log(
                    f"【强制休息结束】设备={device_id} | 已完成={args.rest_offset + total_completed}次 | "
                    "继续执行队列"
                )
        else:
            release_playback(selected.bv, reservation_id)
            fail_count += 1
            consecutive_failures += 1
            print(f"  ❌ 轮 {round_num} 失败 — {selected.bv} | 成功: {success_count}, 失败: {fail_count}")
            update_worker_heartbeat("play_failed", selected.bv)
            if consecutive_failures == 1 or consecutive_failures % 10 == 0:
                queue_manager_log(
                    f"【刷播失败】设备={device_id} | BV={selected.bv} | "
                    f"连续失败={consecutive_failures}次 | 总失败={fail_count}次 | "
                    f"原因={last_play_failure_reason or '未知原因'}"
                )

    # 仅队列 worker 在当前任务池已无可执行项时主动息屏。
    # 手动刷播结束仍沿用系统息屏超时，避免改变手动操作习惯。
    pool_idle = bool(args.dynamic_queue) and not any(
        not entry.blocked and entry.played < entry.target for entry in entries
    )
    restore_brightness()
    keep_screen_on(False)
    if pool_idle:
        sleep_device_screen()
    elapsed = time.time() - start_time

    print(f"\n{'=' * 60}")
    print("📊 执行汇总")
    print("=" * 60)
    print(f"  总轮次:     {round_num}")
    print(f"  成功:       {success_count} 次 ✅")
    print(f"  失败:       {fail_count} 次 ⚠️")
    if rate_limited_count:
        print(f"  受限视频:   {rate_limited_count} 个（24小时上限 {rate_limit_max} 次）")
    print(f"  耗时:       {elapsed:.0f} 秒 ({elapsed / 60:.1f} 分钟)")
    if success_count > 0:
        print(f"  速率:       {elapsed / success_count:.1f} 秒/次")
    print()
    print("📋 各视频完成情况:")
    for e in entries:
        status = "✅" if e.played >= e.target else ("🚫" if e.blocked else "⚠️")
        print(f"  {status} {e.bv} — {e.played}/{e.target} 次")
    if not running:
        print("\n⏹️  用户中断")
    print("=" * 60)
    if rate_limited_count:
        return 2
    return 0


if __name__ == "__main__":
    main()
