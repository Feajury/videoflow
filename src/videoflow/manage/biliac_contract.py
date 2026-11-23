"""Verify this run's tools and output versions before offering a sync preview."""
import hashlib
import json
from pathlib import Path

REQUIRED_TOOLS = {
    "bili_fetch_activities", "bili_mark_expired", "bili_analyze_activity",
    "bili_analyze_tougao", "bili_analyze_zhibo", "bili_generate_execution_plan",
}
REQUIRED_FILES = {
    "可参加活动汇总.md", "可参加直播活动汇总.md",
    "投稿执行计划.md", "直播执行计划.md", "side_data_sync.json",
}


def parse_runner_output(output):
    """Diagnostic/native-library output may follow the final JSON response."""
    for line in reversed(str(output or "").splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("status") in {"success", "partial", "failed"}:
            return value
    return None


def validate_analysis_outputs(payload, reports_dir):
    completed = {row.get("tool") for row in payload.get("tool_results", [])
                 if row.get("success") is True}
    if not REQUIRED_TOOLS.issubset(completed):
        return "本次分析缺少成功执行的步骤：" + ", ".join(sorted(REQUIRED_TOOLS - completed))
    if any(row.get("success") is not True for row in payload.get("tool_results", [])):
        return "本次分析存在未成功执行的工具，不能进行同步预览"
    run_id = payload.get("trace_id")
    directory = Path(reports_dir).resolve()
    verified = set()
    try:
        for row in payload.get("artifacts", []):
            if row.get("run_id") != run_id or not run_id or row.get("tool_success") is not True:
                continue
            if row.get("relation") not in {"created", "updated"}:
                continue
            path = Path(row["source_path"])
            if path.is_symlink() or path.resolve().parent != directory or path.name not in REQUIRED_FILES:
                continue
            content = path.read_bytes()
            if not content.strip() or hashlib.sha256(content).hexdigest() != row.get("sha256"):
                continue
            if path.name == "side_data_sync.json":
                data = json.loads(content)
                if not isinstance(data, dict) or not all(isinstance(data.get(k), list) for k in ("postings", "live")):
                    continue
            verified.add(path.name)
    except (OSError, ValueError, KeyError, TypeError):
        return "本次分析产物无法校验，请查看日志后重试"
    missing = REQUIRED_FILES - verified
    return "本次分析缺少可验证的新产物：" + "、".join(sorted(missing)) if missing else None
