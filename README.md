# evidence-review

证据驱动的分层代码审查 Skill，用于 Claude Code、Antigravity 等支持 Subagent 与本地脚本的 Agent 运行时。

核心设计目标不是写一段更长的审查提示词，而是用四个工程机制解决 AI 代码审查常见的两个极端（漏检致命缺陷或误报刷屏）：

1. **上下文隔离**：高召回审查与对抗复核强制在全新只读 Subagent 中运行，不在写代码的主会话里自查。
2. **生成与裁决分离**：`logic-reviewer` 与 `safety-security-reviewer` 负责高召回，`fp-verifier` 实读源码负责证伪；证伪必须附代码反证（`file:line`），无法证伪的保留为 `Uncertain` 交人工确认，不黑盒删除发现。
3. **确定性前置与证据门禁**：diff 提取、按目录加载 `REVIEW.md`、风险分级、证据新鲜度校验全部由 Python 标准库脚本完成（零第三方依赖），且适配远端构建机或重编译仓库（缺证据时显式标 `UNVERIFIED/STALE` 降级，不卡死流程）。
4. **增量收敛与故障反哺**：二轮及以后只核验上一轮 `open` 项并只审 `last_reviewed_sha..HEAD` 新增 diff，配合精准熔断与 `evals/` 回归评测。

## 目录结构

```text
evidence-review/
├── .claude-plugin/
│   ├── plugin.json
│   └── marketplace.json
└── skills/
    └── evidence-review/
        ├── SKILL.md                        # 主编排：五阶段流水线、状态结构、熔断与复盘分流
        ├── agents/                         # 全新只读 Subagent 模板
        │   ├── logic-reviewer.md           # 业务逻辑、对外契约与缺席调用点、测试假绿、REVIEW.md
        │   ├── safety-security-reviewer.md # 系统红线（崩溃/并发/资源）与安全边界
        │   └── fp-verifier.md              # 带代码反证约束的对抗复核
        ├── scripts/
        │   ├── gather_context.py           # 提取全量/增量 diff、加载目录 REVIEW.md、校验运行证据
        │   └── classify_risk.py            # 读仓库 .review-policy.yaml 输出风险等级与路由
        └── evals/
            ├── run_eval.py                 # 校验题库、生成样本骨架、量化召回率与误报率
            └── cases/
                └── example-001/            # 脱敏合成示例（私有真实样本放业务仓 .review-evals/）
```

## 业务仓可选配置

任何仓库不加配置即可按内置默认策略运行；需要按项目定制时，在业务仓按需放置以下文件（均不进入本框架仓库）：

- `.review-policy.yaml`：声明高危路径、规模阈值、证据模式（`external_evidence` 或 `local_cmd`）、`profile`（`systems-cpp` / `web-service`）及私有评测集目录路径。
- `<module>/REVIEW.md`：只写确定性工具（编译器、Linter、单测）拦不住的模块高频失效模式，建议单文件不超过 15 条。
- `.review-evals/`：存放业务仓真实 `revert` 或逃逸故障的回归考卷，避免内部代码进入公开框架仓库。
- `.review-state/`：运行时自动生成的分支增量审查状态（脚本支持通过 `--ensure-exclude` 自动写入 `.git/info/exclude`）。

### `.review-policy.yaml` 示例

```yaml
default_base: origin/develop

high_risk_paths:
  - "include/**"
  - "**/proto/**"
  - "**/msg/**"
  - ".gitea/workflows/**"
  - ".github/workflows/**"
  - "debian/**"
  - "CMakeLists.txt"

low_risk_paths:
  - "**/*.md"
  - "docs/**"
  - "tests/**"

thresholds:
  medium_changed_lines: 150
  high_changed_lines: 500
  high_changed_files: 12

verification:
  mode: external_evidence
  required_for_high:
    - "build_summary"
    - "unit_test_summary"

review_md_max_rules: 15
private_evals_dir: ".review-evals"
profile: systems-cpp
```

## 常用脚本命令

```bash
# 1. 采集上下文并输出风险分级
python3 skills/evidence-review/scripts/gather_context.py --repo /path/to/repo --base origin/develop --ensure-exclude > /tmp/er_context.json
#    有 spec 或实施计划时追加 --intent-doc <路径>（可重复），评审会逐条核对计划与 Review Focus
python3 skills/evidence-review/scripts/classify_risk.py --context /tmp/er_context.json

# 2. 校验评测题库格式
python3 skills/evidence-review/evals/run_eval.py --validate-cases

# 3. 使用预测 JSON 跑评测打分（支持指定业务仓私有题库）
python3 skills/evidence-review/evals/run_eval.py --cases /path/to/repo/.review-evals --predictions /tmp/preds

# 4. 从一次 revert 提交生成私有回归题库骨架
python3 skills/evidence-review/evals/run_eval.py --scaffold bug-2026-01 --cases /path/to/repo/.review-evals --repo /path/to/repo --from-commit <sha>
```

## License

MIT
