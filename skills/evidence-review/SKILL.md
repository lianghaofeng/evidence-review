---
name: evidence-review
description: Use when reviewing a branch diff or pull request before merge, re-reviewing fixes incrementally after prior review findings, or capturing postmortem lessons from a revert or escaped bug; especially for multi-module or C++/systems repositories requiring evidence-gated, risk-stratified, low-false-positive code review.
---

# Evidence Review（证据驱动的分层代码审查）

## 核心原则

1. **上下文隔离**：严禁在刚写完代码的主会话里自查。高召回审查与对抗复核必须派发全新只读上下文的 Subagent。
2. **生成与裁决分离**：阶段 1 追求高召回（不漏致命缺陷），阶段 2 追求高精确（实读源码证伪误报，且证伪必须附代码反证）。
3. **确定性前置**：diff 提取、模块规则加载、证据新鲜度检查与风险分级全部由脚本确定性完成，不让 LLM 凭记忆猜测。
4. **增量收敛**：第 2 轮及以后只验证上一轮 `open` 项是否关闭，并只审查 `last_reviewed_sha..HEAD` 的新增 diff，禁止重翻上一轮已放行且未改动的旧区域。

## 支持模式

- **评审模式（默认）**：对当前分支执行五阶段分层审查。自动检测 `.review-state/<branch>.json`，存在未关闭记录则自动走增量复审，否则走首轮全量审查。
- **复盘模式（`learn <revert-commit-or-incident>`）**：对一次 `git revert` 或线上/真机逃逸故障做纠错分流，详见文末「复盘分流协议」。

---

## 五阶段执行流水线

### 阶段 0：确定性打包与证据门禁

在目标业务仓库执行脚本（将 `<SKILL_DIR>` 替换为本技能目录绝对路径）：

```bash
python3 <SKILL_DIR>/scripts/gather_context.py --repo <REPO_DIR> --base <BASE_REF> \
  --intent-doc <SPEC_PATH> --intent-doc <PLAN_PATH> > /tmp/er_context.json
python3 <SKILL_DIR>/scripts/classify_risk.py --context /tmp/er_context.json > /tmp/er_risk.json
```

`--intent-doc` 传本次改动的 spec 与实施计划，可重复；确实没有时省略，并在评审单摘要头写明「无 spec 与计划，未做计划核对」。

**改动跨多个仓时**：每个仓各跑一次上面两条脚本（输出文件名带仓名），传入相同的 `--intent-doc`；阶段 1 与阶段 2 只派发一组 Subagent，把全部仓的输入包一起交给它们，风险等级取各仓最高值。候选问题的 `file` 写成 `<仓名>:<仓内路径>`，状态文件仍按仓分别落盘。

读取输出并核查以下四项：

1. **审查模式**：`initial`（全量 `base...HEAD`）还是 `incremental`（仅核验上一轮 `open` 项 + `last_reviewed_sha..HEAD` 新增 diff）。
2. **证据状态**：`VERIFIED` / `STALE` / `UNVERIFIED`。
   - 若策略为 `local_cmd` 且证据缺失，先运行策略指定的轻量本地校验并保留输出；构建或单测失败时直接中止语义审查。
   - 若策略为 `external_evidence`（远端构建机、重编译或仿真仓）且证据缺失或过期，**不强行在本地触发编译，也不卡死审查**，但必须在最终评审单顶部显式标注 `Verification: UNVERIFIED` 或 `STALE`，并声明「当前结论仅作静态审查参考，不可作为合入背书」。
3. **命中的模块规则**：核对 `matched_review_md` 列表；若某份 `REVIEW.md` 超过 `review_md_max_rules` 上限，在报告中提示清理。
4. **风险分级与路由**：读取 `risk_level`（`Low` / `Medium` / `High`）与 `agents_to_run`。

### 阶段 1：按风险路由并行审查（全新只读上下文）

根据 `classify_risk.py` 的 `agents_to_run` 并行派发全新只读 Subagent（切勿复用写代码上下文）：

- **`Low` 风险**：仅派发 `agents/logic-reviewer.md`。
- **`Medium` 风险**：并行派发 `agents/logic-reviewer.md` 与 `agents/safety-security-reviewer.md`。
- **`High` 风险**：并行派发上述两者，且强制要求输出 `dimension_matrix`（按 `profile` 对所有维度逐项给结论：查过无问题 / 发现 N 处 / 不适用并说明理由，不许静默跳过）。

给每个 Subagent 的输入包必须包含：
- 目标仓库路径与当前审查范围（`initial` 给全量 diff；`incremental` 只给增量 diff 与上一轮 `open` 项列表）
- 变更文件列表、公开接口/协议/配置变更清单、测试文件列表
- 命中的模块 `REVIEW.md` 全文（不注入无关目录的规则）
- `intent_docs`：spec 与计划的路径、`review_focus` 原文，以及 `require_plan_check` 的取值（由 `logic-reviewer` 逐条核对）
- 用户或 PR 声明的变更意图（如有）

**硬性产出约束**：每条候选问题必须提供 `file`、`line`、`severity`、`dimension`、`summary`、`causal_chain`（输入或状态 -> 触发路径 -> 失效结果）。缺少行号或因果链的候选直接丢弃。

### 阶段 2：带反证约束的对抗复核

把阶段 1 汇总去重后的候选问题（每批不超过 5 条；`Critical` 或并发/崩溃类优先拆小批或逐条）派发给全新只读上下文的 `agents/fp-verifier.md`。

`fp-verifier` 必须实读源码文件与调用链，对每条候选给出三种合法裁决之一：

1. **`Confirmed`**：代码因果链成立，进入正式发现清单。
2. **`Refuted`**：必须给出明确代码反证（例如上游 `file:line` 已有守卫或编译器保证），归入报告末尾折叠的「已排除误报及反证依据」区。**严禁以「上游大概已校验」「一般不会并发」等无代码依据的猜测证伪。**
3. **`Uncertain`**：无法彻底坐实，也拿不出代码反证（常见于跨进程约定、硬件时序、外部配置前提），保留并显式交由人类拍板。

存量代码问题（本次 diff 未引入，只是顺路看到）统一标记 `pre_existing: true`，禁止在本 PR 顺手扩大变更面。

### 阶段 3：输出标准化评审单

本技能**不越权代替人工 Approve**，也**不生成完整 PR 正文**（写 PR 时将本结论单直接交给对应 PR 写作技能填入自查披露段）。评审单固定包含六块：

1. **摘要头**：分支、评审轮次、审查模式（全量/增量）、风险等级及触发理由、运行证据状态（`VERIFIED / STALE / UNVERIFIED`）。
2. **人工重点关注与盲区**：直接列出 `human_focus_hints`（自动化与 AI 最可能漏掉的验证盲区、高危路径或新样板模式）。
3. **维度覆盖矩阵**（`High` 风险必填；其他级别按需）：每个维度明确标出「查过无问题 / 发现 N 处 / 不适用（附理由）」。
4. **计划核对**（`require_plan_check` 为 `true` 时必填）：逐条列出 `plan_check` 的结论与依据位置，并列出 `set_aside` 的全部条目，由人工决定是否处理。
5. **分级发现清单**（按 `Critical > High > Medium > Low` 排序，先列 `Confirmed`，再列 `Uncertain`）：
   - 标明 `ID`、`file:line`、`维度`、`触发因果链`、`是否存量`。
   - 为每条留出三选一处置槽位：**修复并补用例 / 接受并写边界理由 / 降级记账**。
6. **折叠区：已排除候选及代码反证**：列出全部 `Refuted` 条目及对应的 `file:line` 反证依据，方便人类 10 秒抽检，绝不黑盒删发现。

### 阶段 4：状态落盘与精准熔断

评审结束后，调用脚本更新本地状态文件 `.review-state/<sanitized-branch>.json`（脚本会自动将 `.review-state/` 写入 `.git/info/exclude`）：

```json
{
  "branch": "feat/example",
  "base_ref": "origin/develop",
  "round": 1,
  "last_reviewed_sha": "abc1234",
  "risk_level": "High",
  "verification_status": "VERIFIED",
  "issues": [
    {
      "id": "R1-01",
      "fingerprint": "src/foo.cpp::null-deref-on-empty-queue",
      "severity": "Critical",
      "dimension": "crash",
      "file": "src/foo.cpp",
      "line": 142,
      "verdict": "Confirmed",
      "pre_existing": false,
      "status": "open",
      "opened_round": 1,
      "open_rounds": 1,
      "waiver_reason": ""
    }
  ]
}
```

**熔断规则（任一命中即停止继续打补丁）**：
1. 同一条 `Critical` 或 `High` 问题连续 2 轮仍处于 `open`（`open_rounds >= 2`）；
2. 连续 3 轮评审（`round >= 3`）中每一轮都在新增改动里引入了新的 `Critical` 或 `High` 问题。

触发熔断时，停止继续做局部修复，输出所有未收敛问题的共同根因汇总，并建议退回设计或方案阶段重构。

---

## 复盘分流协议（`learn` 模式）

输入一次 `git revert` 提交或逃逸故障描述时，按「纠错倒金字塔」严格执行三步分流，禁止无脑往 `REVIEW.md` 堆文字：

1. **首选确定性护栏**：先判断该故障能否被单元测试断言、仿真回归场景、Hook、编译选项或静态检查稳定拦截。如果可以，只给出确定性护栏改动方案，**不往 `REVIEW.md` 新增条目**。
2. **次选模块 `REVIEW.md`**：只有确定性工具确实拦不住的语义或架构盲区，才提炼 1 条不超过两行的失效模式，写入对应模块的 `REVIEW.md`。若该文件已达 `review_md_max_rules`（默认 15 条），必须先合并或淘汰过时条目。
3. **沉淀回归考卷**：调用 `evals/run_eval.py --scaffold <case-id> --cases <target-dir>` 生成题库骨架（`diff.patch` + `expected.yaml`）。
   - **安全红线**：公司内部业务代码的真实故障样本必须存入业务仓 `.review-evals/` 或本地私有目录，**严禁存入本 Skill 框架自带的 `evals/cases/`**。

---

## 禁止事项

- 禁止检查格式化、命名偏好、import 排序等 Linter / Hook 负责的事项。
- 禁止在写代码的主上下文里「顺便自查」替代隔离 Subagent。
- 禁止在未运行验证命令或证据过期时声称「已验证通过」。
- 禁止黑盒删除任何候选问题（必须经过 `fp-verifier` 留痕或进入 `Uncertain`）。
