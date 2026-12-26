#!/usr/bin/env python3
"""确定性上下文采集器：提取 diff、加载目录级 REVIEW.md、校验运行证据与管理增量状态。"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# 内置默认策略：当目标仓库未提供 .review-policy.yaml 时使用
DEFAULT_POLICY: dict[str, Any] = {
    "default_base": "",
    "high_risk_paths": [
        "include/**",
        "**/include/**",
        "**/proto/**",
        "**/msg/**",
        "**/srv/**",
        ".gitea/workflows/**",
        ".github/workflows/**",
        "debian/**",
        "CMakeLists.txt",
        "**/CMakeLists.txt",
        "**/auth/**",
        "**/security/**",
        "**/billing/**",
    ],
    "low_risk_paths": [
        "**/*.md",
        "docs/**",
        "tests/**",
        "**/tests/**",
        "test/**",
        "**/test/**",
    ],
    "thresholds": {
        "medium_changed_lines": 150,
        "high_changed_lines": 500,
        "high_changed_files": 12,
    },
    "verification": {
        "mode": "external_evidence",
        "required_for_high": [
            "build_summary",
            "unit_test_summary",
        ],
    },
    "review_md_max_rules": 15,
    "private_evals_dir": ".review-evals",
    "profile": "systems-cpp",
}

# 用于确定性识别公开接口/协议/配置变更的后缀与路径特征
PUBLIC_INTERFACE_PATTERNS = (
    ".h",
    ".hpp",
    ".hh",
    ".proto",
    ".msg",
    ".srv",
    ".action",
    ".idl",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".schema",
)

# 用于识别测试文件的路径关键词
TEST_PATH_HINTS = (
    "/test/",
    "/tests/",
    "test_",
    "_test.",
    "_tests.",
    ".test.",
    ".spec.",
    "gtest",
)


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """解析常见子集 YAML（支持嵌套映射、字符串/数字/布尔标量与列表），避免强依赖 PyYAML。

    处理边界：若环境已安装 PyYAML 则优先调用标准解析器；否则走此轻量回退实现，
    遇到无法解析的复杂语法时抛出 ValueError，由调用方显式报错而非静默吞掉。
    """
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        pass

    root: dict[str, Any] = {}
    # 栈元素为 (缩进空格数, 容器对象)
    stack: list[tuple[int, Any]] = [(-1, root)]
    lines = text.splitlines()

    def parse_scalar(raw: str) -> Any:
        val = raw.strip()
        if not val:
            return ""
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            return val[1:-1]
        lower = val.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
        if lower in ("null", "none", "~"):
            return None
        if re.fullmatch(r"-?\d+", val):
            return int(val)
        if re.fullmatch(r"-?\d+\.\d+", val):
            return float(val)
        return val

    def strip_inline_comment(line: str) -> str:
        # 保留引号内的 #，仅剥离引号外的行内注释
        in_single = False
        in_double = False
        for idx, ch in enumerate(line):
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "#" and not in_single and not in_double:
                if idx == 0 or line[idx - 1].isspace():
                    return line[:idx]
        return line

    idx = 0
    while idx < len(lines):
        raw_line = strip_inline_comment(lines[idx])
        idx += 1
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()

        parent = stack[-1][1]

        if stripped.startswith("- "):
            item_str = stripped[2:].strip()
            if not isinstance(parent, list):
                raise ValueError(f"YAML 列表项缺少父级列表: {stripped}")
            # 支持列表项本身为单行 key: val 映射（如 evals expected.yaml）
            if ":" in item_str and not item_str.startswith(("'", '"')):
                key, rest = item_str.split(":", 1)
                entry: dict[str, Any] = {key.strip(): parse_scalar(rest)}
                parent.append(entry)
                stack.append((indent + 1, entry))
            else:
                parent.append(parse_scalar(item_str))
            continue

        if ":" not in stripped:
            raise ValueError(f"无法解析的 YAML 行: {stripped}")

        key, rest = stripped.split(":", 1)
        key = key.strip()
        rest_val = rest.strip()

        if not isinstance(parent, dict):
            raise ValueError(f"YAML 键值项缺少父级映射: {stripped}")

        if rest_val:
            parent[key] = parse_scalar(rest_val)
        else:
            # 预看下一条非空行以决定创建 list 还是 dict
            next_container: Any = {}
            look = idx
            while look < len(lines):
                nxt = strip_inline_comment(lines[look])
                if nxt.strip():
                    if nxt.strip().startswith("- "):
                        next_container = []
                    break
                look += 1
            parent[key] = next_container
            stack.append((indent, next_container))

    return root


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并配置字典：嵌套 dict 合并，列表与标量由 override 覆盖。"""
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def run_git(repo: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    """在指定仓库执行 git 子命令并返回 UTF-8 文本结果，不吞 stderr。"""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def detect_repo_root(path: Path) -> Path:
    """定位给定路径所属的 git 仓库根目录。"""
    proc = run_git(path, ["rev-parse", "--show-toplevel"])
    return Path(proc.stdout.strip()).resolve()


def sanitize_branch_name(branch: str) -> str:
    """将分支名规整为安全的文件名片段，避免斜杠导致多级目录创建。"""
    return re.sub(r"[^A-Za-z0-9._-]+", "__", branch.strip()) or "detached"


def resolve_base_ref(repo: Path, cli_base: str, policy_base: str) -> str:
    """按 CLI 参数 -> 策略文件 -> 常见默认基分支顺序确定对比基线。"""
    candidates = [c for c in (cli_base, policy_base) if c]
    candidates.extend(["origin/develop", "origin/main", "develop", "main", "HEAD~1"])
    for ref in candidates:
        proc = run_git(repo, ["rev-parse", "--verify", "--quiet", ref], check=False)
        if proc.returncode == 0:
            return ref
    return "HEAD"


def is_ancestor(repo: Path, older_sha: str, newer_sha: str) -> bool:
    """检查 older_sha 是否为 newer_sha 的祖先提交，用于判定能否安全走增量复审。"""
    if not older_sha or not newer_sha:
        return False
    proc = run_git(repo, ["merge-base", "--is-ancestor", older_sha, newer_sha], check=False)
    return proc.returncode == 0


def parse_changed_files(repo: Path, diff_range: str) -> list[dict[str, Any]]:
    """提取指定 diff 范围的文件状态与增删行数，供风险分级和审查打包复用。"""
    status_proc = run_git(repo, ["diff", "--name-status", diff_range], check=False)
    numstat_proc = run_git(repo, ["diff", "--numstat", diff_range], check=False)

    stats_by_path: dict[str, tuple[int, int]] = {}
    for line in numstat_proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added = int(parts[0]) if parts[0].isdigit() else 0
        deleted = int(parts[1]) if parts[1].isdigit() else 0
        # 重命名格式可能包含多个路径字段，取目标路径
        file_path = parts[-1]
        stats_by_path[file_path] = (added, deleted)

    files: list[dict[str, Any]] = []
    for line in status_proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        file_path = parts[-1]
        added, deleted = stats_by_path.get(file_path, (0, 0))
        files.append(
            {
                "status": status,
                "path": file_path,
                "additions": added,
                "deletions": deleted,
            }
        )
    return files


def extract_diff_text(repo: Path, diff_range: str, max_bytes: int) -> tuple[str, bool]:
    """读取统一格式 diff，并在超出字节预算时显式截断并标记。"""
    proc = run_git(repo, ["diff", "--unified=3", diff_range], check=False)
    raw = proc.stdout
    encoded = raw.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return raw, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated + "\n... [DIFF TRUNCATED BY MAX_DIFF_BYTES] ...\n", True


def count_review_md_rules(content: str) -> int:
    """统计 REVIEW.md 中的列表型规则条目数，用于监控规则膨胀。"""
    count = 0
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith(("- ", "* ")) or re.match(r"^\d+\.\s+", stripped):
            count += 1
    return count


def collect_matched_review_md(
    repo: Path, changed_paths: list[str], max_rules: int
) -> list[dict[str, Any]]:
    """沿变更文件目录树向上收集命中的 REVIEW.md，按从根到叶去重返回。"""
    candidate_dirs: set[Path] = {repo}
    for rel in changed_paths:
        cur = (repo / rel).parent
        while True:
            candidate_dirs.add(cur)
            if cur == repo or cur == cur.parent:
                break
            cur = cur.parent

    # 按路径深度从浅到深排序，保证先加载全局/父模块规则，再加载子模块规则
    sorted_dirs = sorted(candidate_dirs, key=lambda p: (len(p.parts), str(p)))
    matched: list[dict[str, Any]] = []
    for directory in sorted_dirs:
        review_file = directory / "REVIEW.md"
        if review_file.is_file():
            content = review_file.read_text(encoding="utf-8", errors="replace")
            rule_count = count_review_md_rules(content)
            matched.append(
                {
                    "path": str(review_file.relative_to(repo)),
                    "rule_count": rule_count,
                    "exceeds_limit": rule_count > max_rules,
                    "content": content,
                }
            )
    return matched


def classify_special_files(changed_paths: list[str]) -> tuple[list[str], list[str]]:
    """确定性分离公开接口/配置文件与测试文件列表，辅助缺席检查与假绿检查。"""
    public_interfaces: list[str] = []
    test_files: list[str] = []
    for rel in changed_paths:
        lower = f"/{rel.lower()}"
        if any(hint in lower for hint in TEST_PATH_HINTS):
            test_files.append(rel)
        if rel.lower().endswith(PUBLIC_INTERFACE_PATTERNS) or "/include/" in lower or rel.startswith("include/"):
            public_interfaces.append(rel)
    return public_interfaces, test_files


def check_verification_evidence(
    evidence_path: Path | None,
    head_sha: str,
    is_dirty: bool,
    policy: dict[str, Any],
) -> dict[str, Any]:
    """校验运行证据是否存在及是否对应当前 HEAD，不伪造通过结论。"""
    mode = policy.get("verification", {}).get("mode", "external_evidence")
    if evidence_path is None or not evidence_path.is_file():
        return {
            "status": "UNVERIFIED",
            "mode": mode,
            "reason": "未找到构建/单测/仿真证据文件，当前结论仅作静态审查参考",
            "evidence_commit_sha": None,
            "checks": [],
        }

    try:
        data = json.loads(evidence_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {
            "status": "UNVERIFIED",
            "mode": mode,
            "reason": f"证据文件 JSON 解析失败: {exc}",
            "evidence_commit_sha": None,
            "checks": [],
        }

    ev_sha = str(data.get("commit_sha", "")).strip()
    checks = data.get("checks", [])
    if is_dirty:
        return {
            "status": "STALE",
            "mode": mode,
            "reason": "工作区存在未提交改动，既有证据不能覆盖当前代码状态",
            "evidence_commit_sha": ev_sha or None,
            "checks": checks,
        }

    if not ev_sha or not (head_sha.startswith(ev_sha) or ev_sha.startswith(head_sha)):
        return {
            "status": "STALE",
            "mode": mode,
            "reason": f"证据对应提交 {ev_sha or '未知'} 与当前 HEAD {head_sha[:10]} 不一致",
            "evidence_commit_sha": ev_sha or None,
            "checks": checks,
        }

    failed = [c for c in checks if isinstance(c, dict) and c.get("passed") is False]
    if failed:
        return {
            "status": "FAILED",
            "mode": mode,
            "reason": f"存在 {len(failed)} 项未通过的校验记录，需先修复再进入合入审查",
            "evidence_commit_sha": ev_sha,
            "checks": checks,
        }

    return {
        "status": "VERIFIED",
        "mode": mode,
        "reason": "运行证据与当前 HEAD 匹配且全部通过",
        "evidence_commit_sha": ev_sha,
        "checks": checks,
    }


def ensure_git_info_exclude(repo: Path, pattern: str = ".review-state/") -> None:
    """将临时状态目录写入 .git/info/exclude，避免污染仓库 .gitignore 与工作区状态。"""
    git_dir_proc = run_git(repo, ["rev-parse", "--git-dir"])
    git_dir = Path(git_dir_proc.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = (repo / git_dir).resolve()
    exclude_file = git_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8", errors="replace") if exclude_file.exists() else ""
    if pattern not in existing.splitlines():
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{pattern}\n")


def evaluate_circuit_breaker(state: dict[str, Any]) -> dict[str, Any]:
    """依据精准熔断规则判定是否应停止局部修补并退回设计层。"""
    issues = state.get("issues", [])
    stuck_high = [
        item
        for item in issues
        if item.get("status") == "open"
        and item.get("severity") in ("Critical", "High")
        and int(item.get("open_rounds", 1)) >= 2
    ]
    round_num = int(state.get("round", 1))
    # 检查是否连续 3 轮每轮都新引入 Critical/High 问题
    opened_high_rounds = {
        int(item.get("opened_round", 0))
        for item in issues
        if item.get("severity") in ("Critical", "High") and not item.get("pre_existing", False)
    }
    consecutive_new_high = (
        round_num >= 3
        and {round_num, round_num - 1, round_num - 2}.issubset(opened_high_rounds)
    )

    tripped = bool(stuck_high) or consecutive_new_high
    reasons: list[str] = []
    if stuck_high:
        ids = ", ".join(str(i.get("id", "?")) for i in stuck_high)
        reasons.append(f"高危问题连续 2 轮未闭环: {ids}")
    if consecutive_new_high:
        reasons.append("连续 3 轮在新增改动中引入新的 Critical/High 缺陷")

    return {"tripped": tripped, "reasons": reasons}


def load_policy(policy_path: Path) -> dict[str, Any]:
    """加载业务仓 .review-policy.yaml 并与内置默认值合并。"""
    if not policy_path.is_file():
        return copy.deepcopy(DEFAULT_POLICY)
    raw = policy_path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_simple_yaml(raw)
    return deep_merge(DEFAULT_POLICY, parsed)


def extract_review_focus(text: str) -> str:
    """截取文档中标题含 Review Focus 的那一节原文，没有该节时返回空字符串。

    截止条件：遇到同级或更高级标题，或遇到分隔线。计划文件常把任务写成更低一级的标题，
    只看标题级别会把后面的任务正文一起截进来。围栏代码块里的 # 与 --- 不参与判断。
    """
    collected: list[str] = []
    level = 0
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        heading = None if in_fence else re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            if level and len(heading.group(1)) <= level:
                break
            if not level and "review focus" in heading.group(2).lower():
                level = len(heading.group(1))
                continue
        if level and not in_fence and re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line):
            break
        if level:
            collected.append(line)
    return "\n".join(collected).strip()


def load_intent_docs(paths: list[str]) -> list[dict[str, Any]]:
    """登记 spec 与实施计划的绝对路径，并摘出各自的 Review Focus 原文。

    只传路径不内联全文：正文由审查 Subagent 自行读取，避免撑大上下文 JSON。
    路径不存在时抛出 FileNotFoundError，防止漏传文档却被当成「没有计划可核对」。
    """
    docs: list[dict[str, Any]] = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"--intent-doc 指定的文件不存在: {path}")
        text = path.read_text(encoding="utf-8", errors="replace")
        docs.append({"path": str(path), "review_focus": extract_review_focus(text)})
    return docs


def update_state_file(
    repo: Path,
    state_file: Path,
    payload_path: Path,
    ensure_exclude: bool,
) -> dict[str, Any]:
    """将新一轮评审结果写入状态文件并计算熔断结论。"""
    if ensure_exclude:
        ensure_git_info_exclude(repo)
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    state_file.parent.mkdir(parents=True, exist_ok=True)
    breaker = evaluate_circuit_breaker(payload)
    payload["circuit_breaker"] = breaker
    state_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"state_file": str(state_file), "circuit_breaker": breaker}


def main() -> int:
    parser = argparse.ArgumentParser(description="采集代码审查上下文与证据门禁状态")
    parser.add_argument("--repo", default=".", help="目标 git 仓库路径")
    parser.add_argument("--base", default="", help="对比基分支或提交（覆盖 policy 默认值）")
    parser.add_argument("--policy", default="", help="自定义 .review-policy.yaml 路径")
    parser.add_argument("--state-dir", default="", help="本地审查状态目录（默认 <repo>/.review-state）")
    parser.add_argument("--evidence", default="", help="运行证据 JSON 文件路径")
    parser.add_argument(
        "--intent-doc", action="append", default=[], help="本次改动的 spec 或实施计划路径，可重复传入"
    )
    parser.add_argument("--max-diff-bytes", type=int, default=200000, help="单次 diff 文本最大字节数")
    parser.add_argument("--ensure-exclude", action="store_true", help="将 .review-state/ 写入 .git/info/exclude")
    parser.add_argument("--update-state", default="", help="从指定 JSON 文件更新当前分支审查状态")
    args = parser.parse_args()

    repo = detect_repo_root(Path(args.repo).resolve())
    branch_proc = run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_proc.stdout.strip()
    head_sha = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    is_dirty = bool(run_git(repo, ["status", "--porcelain"]).stdout.strip())

    policy_path = Path(args.policy).resolve() if args.policy else (repo / ".review-policy.yaml")
    policy = load_policy(policy_path)
    state_dir = Path(args.state_dir).resolve() if args.state_dir else (repo / ".review-state")
    state_file = state_dir / f"{sanitize_branch_name(branch)}.json"

    if args.update_state:
        result = update_state_file(repo, state_file, Path(args.update_state).resolve(), args.ensure_exclude)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    try:
        intent_docs = load_intent_docs(args.intent_doc)
    except FileNotFoundError as exc:
        parser.error(str(exc))

    if args.ensure_exclude:
        ensure_git_info_exclude(repo)

    base_ref = resolve_base_ref(repo, args.base, str(policy.get("default_base", "")))

    # 读取既有审查状态，判断走全量首轮还是增量复审
    mode = "initial"
    next_round = 1
    last_reviewed_sha: str | None = None
    open_issues: list[dict[str, Any]] = []

    if state_file.is_file():
        prev_state = json.loads(state_file.read_text(encoding="utf-8"))
        prev_sha = str(prev_state.get("last_reviewed_sha", "")).strip()
        if prev_sha and is_ancestor(repo, prev_sha, head_sha):
            mode = "incremental"
            next_round = int(prev_state.get("round", 1)) + 1
            last_reviewed_sha = prev_sha
            open_issues = [
                item for item in prev_state.get("issues", []) if item.get("status") == "open"
            ]

    full_range = f"{base_ref}...HEAD"
    changed_files = parse_changed_files(repo, full_range)
    changed_paths = [f["path"] for f in changed_files]

    incremental_files: list[dict[str, Any]] = []
    if mode == "incremental" and last_reviewed_sha:
        inc_range = f"{last_reviewed_sha}..HEAD"
        incremental_files = parse_changed_files(repo, inc_range)
        diff_text, diff_truncated = extract_diff_text(repo, inc_range, args.max_diff_bytes)
        scope_paths = [f["path"] for f in incremental_files] or changed_paths
    else:
        diff_text, diff_truncated = extract_diff_text(repo, full_range, args.max_diff_bytes)
        scope_paths = changed_paths

    max_rules = int(policy.get("review_md_max_rules", 15))
    matched_review_md = collect_matched_review_md(repo, scope_paths, max_rules)
    public_interfaces, test_files = classify_special_files(changed_paths)

    ev_path = Path(args.evidence).resolve() if args.evidence else (state_dir / "evidence.json")
    verification = check_verification_evidence(ev_path, head_sha, is_dirty, policy)

    output = {
        "repo_root": str(repo),
        "branch": branch,
        "base_ref": base_ref,
        "head_sha": head_sha,
        "is_dirty": is_dirty,
        "mode": mode,
        "round": next_round,
        "last_reviewed_sha": last_reviewed_sha,
        "open_issues": open_issues,
        "state_file": str(state_file),
        "policy_file": str(policy_path) if policy_path.is_file() else None,
        "policy": policy,
        "diff_stats": {
            "files_changed": len(changed_files),
            "additions": sum(f["additions"] for f in changed_files),
            "deletions": sum(f["deletions"] for f in changed_files),
        },
        "changed_files": changed_files,
        "incremental_changed_files": incremental_files,
        "public_interface_changes": public_interfaces,
        "test_files_changed": test_files,
        "matched_review_md": matched_review_md,
        "intent_docs": intent_docs,
        "verification": verification,
        "diff_truncated": diff_truncated,
        "diff": diff_text,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
