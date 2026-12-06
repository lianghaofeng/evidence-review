#!/usr/bin/env python3
"""审查评测回归运行器：校验题库格式、生成复盘样本骨架、对预测结果量化召回率与误报率。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

# 复用 scripts/gather_context.py 的纯标准库 YAML 解析器，避免重复实现
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from gather_context import parse_simple_yaml  # noqa: E402

BUILTIN_CASES_DIR = Path(__file__).resolve().parent / "cases"


def load_case(case_dir: Path) -> tuple[dict[str, Any], list[str]]:
    """读取单个评测用例目录并校验必填文件与字段。"""
    errors: list[str] = []
    diff_file = case_dir / "diff.patch"
    expected_file = case_dir / "expected.yaml"

    if not diff_file.is_file() or not diff_file.read_text(encoding="utf-8").strip():
        errors.append("缺少非空的 diff.patch")
    if not expected_file.is_file():
        errors.append("缺少 expected.yaml")
        return {}, errors

    try:
        expected = parse_simple_yaml(expected_file.read_text(encoding="utf-8"))
    except ValueError as exc:
        errors.append(f"expected.yaml 解析失败: {exc}")
        return {}, errors

    must_catch = expected.get("must_catch", [])
    if not isinstance(must_catch, list) or not must_catch:
        errors.append("expected.yaml 必须包含至少一条 must_catch 规则")
    else:
        for idx, rule in enumerate(must_catch):
            if not isinstance(rule, dict) or not rule.get("file"):
                errors.append(f"must_catch[{idx}] 缺少 file 字段")

    return expected, errors


def validate_cases(cases_dir: Path) -> int:
    """校验题库目录下全部样本的完整性。"""
    if not cases_dir.is_dir():
        print(f"错误: 题库目录不存在: {cases_dir}", file=sys.stderr)
        return 1

    case_dirs = sorted(p for p in cases_dir.iterdir() if p.is_dir())
    if not case_dirs:
        print(f"错误: 题库目录下没有任何用例: {cases_dir}", file=sys.stderr)
        return 1

    all_ok = True
    for case_dir in case_dirs:
        _, errs = load_case(case_dir)
        if errs:
            all_ok = False
            print(f"[FAIL] {case_dir.name}: {'; '.join(errs)}")
        else:
            print(f"[PASS] {case_dir.name}")
    return 0 if all_ok else 1


def finding_matches_rule(finding: dict[str, Any], rule: dict[str, Any]) -> bool:
    """判定一条预测发现是否命中期望规则（文件路径 + 行号区间 + 关键词）。"""
    f_path = str(finding.get("file", "")).replace("\\", "/").lstrip("/")
    r_path = str(rule.get("file", "")).replace("\\", "/").lstrip("/")
    if not f_path or (f_path != r_path and not f_path.endswith(f"/{r_path}")):
        return False

    f_line = int(finding.get("line", 0) or 0)
    line_min = int(rule.get("line_min", 0) or 0)
    line_max = int(rule.get("line_max", 0) or 0)
    if line_min and f_line < line_min:
        return False
    if line_max and f_line > line_max:
        return False

    keyword = str(rule.get("keyword", "")).strip().lower()
    if keyword:
        haystack = " ".join(
            str(finding.get(k, ""))
            for k in ("summary", "causal_chain", "reasoning", "dimension", "category")
        ).lower()
        if keyword not in haystack:
            return False

    return True


def score_predictions(cases_dir: Path, predictions_dir: Path) -> int:
    """对照题库对实际预测 JSON 打分，输出召回率与误报拦截指标。"""
    case_dirs = sorted(p for p in cases_dir.iterdir() if p.is_dir())
    if not case_dirs:
        print(f"错误: 题库目录为空: {cases_dir}", file=sys.stderr)
        return 1

    total_must_catch = 0
    hit_must_catch = 0
    total_decoys = 0
    decoy_false_positives = 0
    results: list[dict[str, Any]] = []

    for case_dir in case_dirs:
        expected, errs = load_case(case_dir)
        if errs:
            print(f"[ERROR] {case_dir.name}: {'; '.join(errs)}", file=sys.stderr)
            return 1

        pred_file = predictions_dir / f"{case_dir.name}.json"
        if not pred_file.is_file():
            print(f"[ERROR] 缺少预测结果文件: {pred_file}", file=sys.stderr)
            return 1

        pred_data = json.loads(pred_file.read_text(encoding="utf-8"))
        # 兼容两种预测结构：verdicts（经 fp-verifier 裁决后）或 findings
        raw_items = pred_data.get("verdicts") or pred_data.get("findings") or []
        active_findings = [
            item
            for item in raw_items
            if str(item.get("verdict", "Confirmed")) in ("Confirmed", "Uncertain")
        ]
        confirmed_only = [
            item for item in raw_items if str(item.get("verdict", "Confirmed")) == "Confirmed"
        ]

        must_catch = expected.get("must_catch", [])
        must_not_flag = expected.get("must_not_flag", []) or []

        case_hits = 0
        missed_ids: list[str] = []
        for idx, rule in enumerate(must_catch):
            total_must_catch += 1
            if any(finding_matches_rule(f, rule) for f in active_findings):
                hit_must_catch += 1
                case_hits += 1
            else:
                missed_ids.append(str(rule.get("id", f"must_catch_{idx}")))

        case_fp = 0
        fp_ids: list[str] = []
        for idx, decoy in enumerate(must_not_flag):
            total_decoys += 1
            # 只有被误判为 Confirmed 的诱饵才计为误报；正确 Refuted 或标 Uncertain 不算硬误报
            if any(finding_matches_rule(f, decoy) for f in confirmed_only):
                decoy_false_positives += 1
                case_fp += 1
                fp_ids.append(str(decoy.get("id", f"decoy_{idx}")))

        results.append(
            {
                "case": case_dir.name,
                "must_catch_hit": f"{case_hits}/{len(must_catch)}",
                "missed": missed_ids,
                "decoy_fp": f"{case_fp}/{len(must_not_flag)}",
                "false_positives": fp_ids,
            }
        )

    recall = (hit_must_catch / total_must_catch) if total_must_catch else 1.0
    decoy_fp_rate = (decoy_false_positives / total_decoys) if total_decoys else 0.0

    summary = {
        "cases_dir": str(cases_dir),
        "cases_evaluated": len(case_dirs),
        "must_catch_recall": round(recall, 4),
        "must_catch_score": f"{hit_must_catch}/{total_must_catch}",
        "decoy_false_positive_rate": round(decoy_fp_rate, 4),
        "decoy_fp_count": f"{decoy_false_positives}/{total_decoys}",
        "details": results,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if (hit_must_catch == total_must_catch and decoy_false_positives == 0) else 1


def scaffold_case(cases_dir: Path, case_id: str, from_commit: str, repo: str) -> int:
    """快速生成新的故障回归样本骨架，可从指定 git 提交导出 diff.patch。"""
    target_dir = cases_dir / case_id
    if target_dir.exists():
        print(f"错误: 目标用例目录已存在: {target_dir}", file=sys.stderr)
        return 1

    if from_commit and cases_dir.resolve() == BUILTIN_CASES_DIR.resolve():
        print(
            "警告: 你正在将 git 提交导出到 Skill 框架自带的公开 evals/cases 目录；"
            "若涉及内部业务代码，请改用 --cases <repo>/.review-evals",
            file=sys.stderr,
        )

    target_dir.mkdir(parents=True, exist_ok=False)
    diff_content = "# 在此处粘贴最小复现 diff（请先做脱敏处理）\n"
    if from_commit:
        proc = subprocess.run(
            ["git", "-C", str(Path(repo).resolve()), "show", "--format=", from_commit],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        diff_content = proc.stdout

    (target_dir / "diff.patch").write_text(diff_content, encoding="utf-8")
    template_yaml = (
        f"case_id: {case_id}\n"
        "description: \"填写此次历史逃逸缺陷或回滚的简要背景\"\n"
        "must_catch:\n"
        "  - id: defect-1\n"
        "    file: \"path/to/file.cpp\"\n"
        "    line_min: 1\n"
        "    line_max: 200\n"
        "    keyword: \"填写预期命中的关键机制词\"\n"
        "must_not_flag:\n"
        "  - id: decoy-1\n"
        "    file: \"path/to/file.cpp\"\n"
        "    line_min: 1\n"
        "    line_max: 200\n"
        "    keyword: \"可选：不应被误报为 Confirmed 的守卫路径\"\n"
    )
    (target_dir / "expected.yaml").write_text(template_yaml, encoding="utf-8")
    print(f"已创建评测样本骨架: {target_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="evidence-review 评测题库校验与打分工具")
    parser.add_argument(
        "--cases",
        default=str(BUILTIN_CASES_DIR),
        help="题库目录路径（默认使用框架自带脱敏 evals/cases）",
    )
    parser.add_argument("--validate-cases", action="store_true", help="校验题库格式完整性")
    parser.add_argument("--predictions", default="", help="预测结果 JSON 目录（按 <case-id>.json 匹配）")
    parser.add_argument("--scaffold", default="", help="生成新用例骨架 ID")
    parser.add_argument("--from-commit", default="", help="配合 --scaffold 从指定提交导出 diff")
    parser.add_argument("--repo", default=".", help="配合 --from-commit 指定 git 仓库路径")
    args = parser.parse_args()

    cases_dir = Path(args.cases).resolve()
    if args.scaffold:
        return scaffold_case(cases_dir, args.scaffold, args.from_commit, args.repo)
    if args.validate_cases:
        return validate_cases(cases_dir)
    if args.predictions:
        return score_predictions(cases_dir, Path(args.predictions).resolve())

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
