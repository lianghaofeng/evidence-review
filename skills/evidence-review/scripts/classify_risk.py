#!/usr/bin/env python3
"""确定性风险分级与路由脚本：依据仓库策略、路径命中与变更规模决定审查视角与人工关注点。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

# 不同工程画像对应的必检维度表
PROFILE_DIMENSIONS: dict[str, list[str]] = {
    "systems-cpp": [
        "crash",
        "concurrency",
        "resource",
        "defense",
        "contract",
        "test_quality",
        "doc_consistency",
    ],
    "web-service": [
        "security",
        "logic",
        "concurrency",
        "contract",
        "data_integrity",
        "test_quality",
        "doc_consistency",
    ],
}


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """将支持 ** 的 POSIX glob 转换为正则，确保 **/foo 既能匹配根目录也能匹配深层目录。"""
    norm = pattern.strip().lstrip("/")
    regex_parts: list[str] = ["^"]
    idx = 0
    length = len(norm)
    while idx < length:
        if norm.startswith("**/", idx):
            # **/ 允许匹配零层或多层父目录
            regex_parts.append("(?:.*/)?")
            idx += 3
        elif norm.startswith("**", idx):
            regex_parts.append(".*")
            idx += 2
        elif norm[idx] == "*":
            regex_parts.append("[^/]*")
            idx += 1
        elif norm[idx] == "?":
            regex_parts.append("[^/]")
            idx += 1
        else:
            regex_parts.append(re.escape(norm[idx]))
            idx += 1
    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def match_any_glob(file_path: str, patterns: list[str]) -> str | None:
    """若路径命中任一 glob 规则，返回命中的第一条规则字符串；否则返回 None。"""
    norm_path = file_path.replace("\\", "/").lstrip("/")
    for pat in patterns:
        if glob_to_regex(pat).match(norm_path):
            return pat
    return None


def classify(context: dict[str, Any]) -> dict[str, Any]:
    """根据确定性规则计算风险等级、待激活 Subagent 与人工核查提示。"""
    policy = context.get("policy", {})
    high_patterns: list[str] = list(policy.get("high_risk_paths", []))
    low_patterns: list[str] = list(policy.get("low_risk_paths", []))
    thresholds = policy.get("thresholds", {})
    medium_lines = int(thresholds.get("medium_changed_lines", 150))
    high_lines = int(thresholds.get("high_changed_lines", 500))
    high_files = int(thresholds.get("high_changed_files", 12))

    changed_files = context.get("changed_files", [])
    changed_paths = [f["path"] for f in changed_files]
    stats = context.get("diff_stats", {})
    total_lines = int(stats.get("additions", 0)) + int(stats.get("deletions", 0))
    files_changed = int(stats.get("files_changed", len(changed_paths)))

    reasons: list[str] = []
    high_hits: list[dict[str, str]] = []
    non_low_paths: list[str] = []

    for rel in changed_paths:
        hit = match_any_glob(rel, high_patterns)
        if hit:
            high_hits.append({"path": rel, "pattern": hit})
        if not match_any_glob(rel, low_patterns):
            non_low_paths.append(rel)

    # 判定风险等级：High > Medium > Low
    risk_level = "Medium"
    if high_hits:
        risk_level = "High"
        sample = ", ".join(h["path"] for h in high_hits[:5])
        reasons.append(f"命中 {len(high_hits)} 处高危路径（例如: {sample}）")
    if total_lines >= high_lines:
        risk_level = "High"
        reasons.append(f"变更行数 {total_lines} 达到 High 阈值（{high_lines}）")
    if files_changed >= high_files:
        risk_level = "High"
        reasons.append(f"变更文件数 {files_changed} 达到 High 阈值（{high_files}）")

    if risk_level != "High":
        if not changed_paths:
            risk_level = "Low"
            reasons.append("当前对比范围无代码变更")
        elif not non_low_paths and total_lines < medium_lines:
            risk_level = "Low"
            reasons.append(f"全部 {files_changed} 个文件均落入低风险路径且变更行数 {total_lines} 小于 {medium_lines}")
        else:
            risk_level = "Medium"
            if non_low_paths:
                reasons.append(f"包含 {len(non_low_paths)} 个常规业务/源码文件改动")
            if total_lines >= medium_lines:
                reasons.append(f"变更行数 {total_lines} 达到 Medium 阈值（{medium_lines}）")

    # 增量复审模式下若仍有未闭环的高危问题，风险等级不得低于 Medium
    open_issues = context.get("open_issues", [])
    open_critical_high = [
        i for i in open_issues if i.get("severity") in ("Critical", "High")
    ]
    if open_critical_high and risk_level == "Low":
        risk_level = "Medium"
        reasons.append(f"存在 {len(open_critical_high)} 条未闭环的 Critical/High 历史发现")

    agents_to_run = ["logic-reviewer"]
    if risk_level in ("Medium", "High"):
        agents_to_run.append("safety-security-reviewer")

    profile = str(policy.get("profile", "systems-cpp"))
    dimensions = PROFILE_DIMENSIONS.get(profile, PROFILE_DIMENSIONS["systems-cpp"])

    # 生成人工重点审查提示，聚焦自动化与 AI 最易遗漏的盲区
    human_focus_hints: list[str] = []
    ver = context.get("verification", {})
    ver_status = ver.get("status", "UNVERIFIED")
    if ver_status != "VERIFIED":
        human_focus_hints.append(
            f"运行证据状态为 {ver_status}（{ver.get('reason', '缺少新鲜验证输出')}），合入前必须补齐对应 HEAD 的实跑证据"
        )
    if context.get("is_dirty"):
        human_focus_hints.append("工作区存在未提交改动，请注意 diff 与本地工作区文件的一致性")
    if high_hits:
        human_focus_hints.append("改动触及高危路径，请重点人工核对架构边界、向下兼容性与回滚路径")
    pub_changes = context.get("public_interface_changes", [])
    if pub_changes:
        human_focus_hints.append(
            f"检测到 {len(pub_changes)} 个公开接口/协议/配置文件变动，请重点抽检跨模块调用方是否同步更新"
        )
    overflow_md = [m["path"] for m in context.get("matched_review_md", []) if m.get("exceeds_limit")]
    if overflow_md:
        human_focus_hints.append(
            f"以下 REVIEW.md 条目数已超上限，建议将可自动化项下沉为单测或 Hook 并精简文档: {', '.join(overflow_md)}"
        )
    if context.get("diff_truncated"):
        human_focus_hints.append("本次 diff 超出单次字节上限已截断，建议拆分 PR 或按模块分批审查")

    return {
        "risk_level": risk_level,
        "reasons": reasons,
        "agents_to_run": agents_to_run,
        "verifier": "fp-verifier",
        "require_dimension_matrix": risk_level == "High",
        # 有 spec 或计划就必须逐条核对，与风险等级无关
        "require_plan_check": bool(context.get("intent_docs")),
        "profile": profile,
        "dimensions": dimensions,
        "high_risk_hits": high_hits,
        "human_focus_hints": human_focus_hints,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="依据上下文 JSON 确定性计算审查风险等级与路由")
    parser.add_argument("--context", default="", help="gather_context.py 输出的 JSON 路径（缺省读 stdin）")
    args = parser.parse_args()

    if args.context:
        raw = Path(args.context).read_text(encoding="utf-8")
    else:
        raw = sys.stdin.read()

    context = json.loads(raw)
    result = classify(context)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
