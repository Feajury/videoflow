#!/usr/bin/env python3
"""
贝壳收益到账定时检查脚本

每 30 分钟运行一次（可由 web.py 后台线程调用，也可独立 `python3 xxx.py` 运行）：

1. 读取 ~/.videoflow/earnings_cache.json（list），取其中最大 createTime(毫秒) 作为基准。
2. 分页拉取 B站「贝壳交易记录-转入」接口，收集 createTime > 基准 的记录为「新到账」。
   - 若第一页出现 createTime <= 基准 的旧记录则停止（仅第一页）。
   - 若第一页全为新则继续翻页直到出现旧记录（安全上限 200 页）。
3. 有新增：合并写回 earnings_cache.json（原子写），并发送飞书通知。
   无新增：静默退出（不通知、不改检查点）。
4. 异常：接口/网络/解析异常不更新检查点，打印错误并以退出码 1 静默失败。

幂等：重复运行不重复通知同一批（基准=缓存最大 createTime）。
"""

import os
import sys
import json
import time as _time
import datetime as _dt

import requests

# 确保独立运行时也能 import videoflow
_SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from videoflow.publish.endpoints import get_endpoint_params, get_endpoint_url, get_header_group

# ── 路径常量 ──────────────────────────────────────────────

# 脚本所在目录的上级 = videoflow 根目录
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLIVE_DIR = os.path.join(PROJECT_DIR, "..", "golive")
COOKIES_PATH = os.path.join(GOLIVE_DIR, "cookies.json")
CACHE_PATH = os.path.expanduser("~/.videoflow/earnings_cache.json")

# 接口配置通过 config/bilibili_endpoints.json 加载

# 单次增量最多翻 200 页（4000 条），防止异常死循环
MAX_PAGES = 200
PAGE_SIZE = 20

# 与 videoflow web.py 相同的 UA
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


# ── 认证 / 会话 ──────────────────────────────────────────


def build_session():
    """读取 golive/cookies.json 构造 B站会话；无凭证返回 None。"""
    if not os.path.isfile(COOKIES_PATH):
        return None
    try:
        with open(COOKIES_PATH, "r", encoding="utf-8") as f:
            cookies = json.load(f)
    except (OSError, ValueError):
        return None
    if not cookies.get("SESSDATA"):
        return None
    sess = requests.Session()
    for k, v in cookies.items():
        sess.cookies.set(k, v)
    sess.headers.update({
        "User-Agent": USER_AGENT,
        **get_header_group("pay"),
    })
    return sess


# ── 缓存读写 ─────────────────────────────────────────────


def cache_load():
    """读取收益缓存；不存在或解析失败返回空列表。"""
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def cache_save(records):
    """原子写回缓存：先写临时文件再 os.replace。"""
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    tmp_path = CACHE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False)
    os.replace(tmp_path, CACHE_PATH)


def cache_max_create_time(cache):
    """取缓存中最大 createTime(毫秒)；空缓存返回 0。"""
    mx = 0
    for rec in cache:
        try:
            ct = int(rec.get("createTime") or 0)
        except (TypeError, ValueError):
            ct = 0
        if ct > mx:
            mx = ct
    return mx


def record_to_cache_entry(r):
    """把接口 result 单条记录转为缓存条目结构（与 web.py 缓存格式一致）。"""
    brokerage = float(r.get("brokerage") or 0)
    create_time = int(r.get("createTime") or 0)
    return {
        "orderNo": r.get("orderNo", ""),
        "activity_name": r.get("productName", ""),
        "amount": int(round(brokerage * 100)),
        "time": int(create_time // 1000),
        "brokerage": brokerage,
        "createTime": create_time,
        "ctime": r.get("ctime", ""),
        "customerName": r.get("customerName", ""),
    }


def entry_is_empty(entry):
    """判断是否为完全为空的脏条目（接口末尾可能返回占位记录）。"""
    return (
        not entry.get("orderNo")
        and not entry.get("activity_name")
        and not entry.get("amount")
        and not entry.get("time")
    )


def cache_merge(cache, new_records):
    """把新记录按 orderNo 去重合并进缓存，保持按 time 降序。返回合并后的新列表。"""
    by_no = {}
    for rec in cache:
        no = rec.get("orderNo") or ""
        if no:
            by_no[no] = rec
    no_no_records = [rec for rec in cache if not (rec.get("orderNo") or "")]

    for rec in new_records:
        no = rec.get("orderNo") or ""
        if no:
            by_no[no] = rec
        else:
            key = (rec.get("time"), rec.get("amount"), rec.get("activity_name"))
            if not any(
                (x.get("time"), x.get("amount"), x.get("activity_name")) == key
                for x in no_no_records
            ):
                no_no_records.append(rec)

    merged = list(by_no.values()) + no_no_records
    merged.sort(key=lambda x: (x.get("time") or 0), reverse=True)
    return merged


# ── 拉取新到账记录 ───────────────────────────────────────


def fetch_new_records(sess, baseline_ms):
    """分页拉取，收集 createTime > baseline_ms 的新记录。
    返回 (new_entries, stop_reason)。
    - 第一页出现旧记录（createTime <= baseline）即停止。
    - 第一页全为新则继续翻页直到出现旧记录或达到 MAX_PAGES。
    """
    new_entries = []
    current_page = 1
    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while current_page <= MAX_PAGES:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = get_endpoint_params(
            "pay_recharge_record",
            currentPage=current_page,
            pageSize=PAGE_SIZE,
            traceId=ts_ms,
            timestamp=ts_ms,
            beginTime=begin_time,
            endTime=end_time,
        )
        resp = sess.post(get_endpoint_url("pay_recharge_record"), json=payload, timeout=15)
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        result = data.get("result") or []

        seen_old = False
        page_new = []
        for r in result:
            entry = record_to_cache_entry(r)
            if entry_is_empty(entry):
                continue
            if entry["createTime"] > baseline_ms:
                page_new.append(entry)
            else:
                seen_old = True

        new_entries.extend(page_new)

        # 第一页或任意页出现旧记录 → 停止（说明已与缓存边界接上）
        if seen_old:
            return new_entries, "seen_old"
        # 本页为空或已是最后一页 → 停止
        total_page = page.get("totalPage") or 1
        if not result or current_page >= total_page:
            return new_entries, "page_end"
        current_page += 1

    return new_entries, "max_pages"


# ── 飞书通知 ─────────────────────────────────────────────


def send_feishu(content):
    """复用 golive 的 feishu_utils 发送飞书通知。失败仅打印日志，不抛异常。"""
    try:
        sys.path.insert(0, GOLIVE_DIR)
        from feishu_utils import send_feishu_notification as _send
        return _send(content)
    except Exception as e:
        print(f"[check_shell_income] 飞书通知发送失败: {e}", file=sys.stderr)
        return False


def build_notice_text(new_entries):
    """构造飞书通知文本。>10 条只列前 10 并注明「共 N 条」。"""
    total = len(new_entries)
    lines = [f"【新贝壳收益到账】", f"本次新增 {total} 条"]
    shown = new_entries[:10]
    for e in shown:
        lines.append(f"- {e.get('activity_name', '')}")
        lines.append(f"- 金额：{e.get('brokerage', 0)} 元")
        lines.append(f"- 到账：{e.get('ctime', '')}")
    if total > 10:
        lines.append(f"（共 {total} 条，其余略）")
    return "\n".join(lines)


# ── 主流程 ───────────────────────────────────────────────


def run_check():
    """执行一次检查。返回 (has_new, new_count, stop_reason)。"""
    sess = build_session()
    if sess is None:
        raise RuntimeError("未找到本地 B站登录凭证（golive/cookies.json）")

    cache = cache_load()
    baseline_ms = cache_max_create_time(cache)

    new_entries, stop_reason = fetch_new_records(sess, baseline_ms)
    # 过滤：仅保留确实不在缓存中的新记录（按 orderNo 判重）
    cache_by_no = {r.get("orderNo"): r for r in cache if r.get("orderNo")}
    new_entries = [
        e for e in new_entries
        if (e.get("orderNo") and e["orderNo"] not in cache_by_no)
    ]

    if not new_entries:
        return False, 0, stop_reason

    merged = cache_merge(cache, new_entries)
    cache_save(merged)

    text = build_notice_text(new_entries)
    send_feishu(text)
    return True, len(new_entries), stop_reason


def main():
    try:
        has_new, count, stop_reason = run_check()
    except Exception as e:
        # 异常：不更新检查点，打印错误并以退出码 1 静默失败
        print(f"[check_shell_income] 检查异常（未更新检查点）: {e}", file=sys.stderr)
        return 1

    if has_new:
        print(f"[check_shell_income] 新增 {count} 条贝壳收益，已通知（stop={stop_reason}）")
    else:
        print(f"[check_shell_income] 无新增贝壳收益，静默退出（stop={stop_reason}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
