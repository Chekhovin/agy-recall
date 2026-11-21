<p align="center">
  <strong>简体中文</strong> · <a href="./README.en.md">English</a>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall v4：面向 Antigravity 的不可变捕获、渐进式压缩回水、跨 /fork 寻亲与查书式无损回查工具">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-0EA5E9?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-38BDF8?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-F59E0B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
  <a href="./.github/workflows/ci.yml"><img src="https://img.shields.io/badge/CI-Linux%20%7C%20macOS%20%7C%20Windows-10B981?style=flat-square" alt="Cross-platform CI"></a>
</p>

**agy-recall** 是面向 Antigravity（`agy` CLI 与桌面端 2.0）的零依赖全局 `PreInvocation` Hook 与“查书式”按需历史回查工具。它在手动 `/compact` 或跨 512K 自动压缩后，先将完整结构化现场落盘为带 SHA-256 校验的不可变捕获，再向模型注入紧凑的必要首读视图与未读文件覆盖图，并提供零常驻开销的 `--list` / `--select` / 批量 `--expand` / 字节游标 `--step` 无损回查命令。

## 解决了什么问题

Antigravity 触发上下文压缩时，原生 `CHECKPOINT` 仅保留最近约 10 条用户提问与概括摘要：刚编辑的代码行区间、命令报错退出码、`ask_question` 用户拍板结论、子代理（Subagent）核查报告、会话根目录 `task.md` 以及 `/fork` 父分支约束都会从活跃上下文中消失；而一味把所有历史全文硬塞回首屏，又会挤占宝贵窗口或导致长参考文档重复读取。

| 场景维度 | 原生 `/compact` / 自动压缩 | 挂载 `agy-recall` v4 后 |
| :--- | :--- | :--- |
| **日常未压缩轮次开销** | 0 | **~1 ms 字节偏移尾扫直接返回 `{}`，100% 保 Prompt Cache** |
| **宿主 48 KiB 截断与排版** | 单条超长会被宿主截尾，嵌套代码块易破栏 | **置顶锁定控制协议与查书命令，动态安全围栏，1–4 片 `<= 43 KB`** |
| **不可变捕获与多轮压缩** | 多次压缩反复摘要导致早期约束逐步蒸发 | 落盘 SHA-256 不可变 `recall_capture_cp<N>.json`，多轮无损接续 |
| **巨型只读文档与活跃代码** | 读过的行区清空，大文档反复重扫 | 活跃修改带精确行号与 `sha256`；大只读文件输出 **已读/未读覆盖图** |
| **子代理、Swarm 与决策** | 子代理结论与问答决策丢失，子会话盲区 | 恢复子代理结论、`ask_question` 拍板与父代理任务书，静音无效提醒 |
| **深层与超长单步回查** | 折叠步骤和超长报错栈无法定向找回 | **查书式 CLI**：`--list` 查目录、批量 `--select`/`--expand`、字节游标 `--step` 100% 无损 |

## 快速安装

仅依赖 Python 3.10+ 标准库，无需任何第三方包，支持 Windows、macOS 与 Linux。

```bash
git clone https://github.com/Chekhovin/agy-recall.git
cd agy-recall
python install.py
```

`install.py` 会将 `agy_recall.py` 复制到 `~/.gemini/config/hooks/agy_recall.py`，并以无损合并方式在 `~/.gemini/config/hooks.json` 中注册 `agy-recall`（保留你原有的其他 Hook 配置，自动迁移旧版 `post-compact-rehydrate` 条目，无需重启 Antigravity 即刻生效）。

如需自检或卸载：

```bash
python install.py --check
python install.py --uninstall
```

<details>
<summary>手动配置 <code>~/.gemini/config/hooks.json</code>（不使用安装脚本时）</summary>

将 `agy_recall.py` 放入 `~/.gemini/config/hooks/agy_recall.py`，在 `~/.gemini/config/hooks.json` 中合并以下节点（macOS / Linux 可将 `python` 改为 `python3`）：

```json
{
  "agy-recall": {
    "enabled": true,
    "PreInvocation": [
      {
        "type": "command",
        "command": "python -X utf8 ./hooks/agy_recall.py",
        "timeout": 10
      }
    ]
  }
}
```
</details>

## 使用与“查书式”按需回查

### 自动状态回水与交付档位

安装完成后零配置自动生效：

1. **压缩后精首读注入**：执行 `/compact` 或跨阈值压缩后，下一轮模型推理前自动注入 `[AGY-RECALL v4 | checkpoint=N | profile=balanced | capture_sha256=...]`。活跃修改代码（带精确行号与 `sha256`）、闭合报错工具弧、子代理结论、`ask_question` 决策与 `task.md` 直接呈现；400 行以上的大型只读参考文档默认转为精确的 `read / unread` 行区间覆盖图（按 Ctrl+O 可展开查看）。
2. **三档交付策略（`AGY_RECALL_PROFILE`）**：
   - `balanced`（默认）：热代码与关键现场直出，巨型只读文档与远期大 Skill 经收缩守卫后索引化；
   - `progressive`：面向超长多轮会话的精简查书档位，最大化保留窗口余量；
   - `full`：兼容 v3 全量预推行为，一键无损回退。
3. **88% 高水位单次提醒**：监测 `PLANNER_RESPONSE` 实时 Token，跨过 `450,000` 时每周期仅提醒主会话一次（子代理会话自动静音）；可用 `AGY_RECALL_NUDGE=0` 关闭或 `AGY_RECALL_HIGH_WATER=460000` 调阈值。

### 查书式按需回查 CLI（零常驻 Schema 开销）

不注册常驻 MCP 工具，平时零 Tool Schema Token 消耗。参考 LoopX“查书”方法论，回水卡片顶部直接给出当前会话可复制的检索命令（支持完整 ID 或前 8 位前缀，自动跨 `/fork` 祖先链寻址，且支持 `--format json`）：

```bash
# 1. 不确定结构时先查目录（返回各节点指针、类型与字节数）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --list --depth 2

# 2. 已知地址一次批量读齐（支持 --capture-sha256 严格摘要锁定）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --select /subagents/0 --select /decisions/0

# 3. 跨 /fork 批量展开多个步号区间（支持逗号分隔多段）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 10-15,42,60-65

# 4. 超长单步 100% 无损字节游标分页（自动给 next_command 与 eof，突破旧版 5 KB 截断）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --step 84 --offset 0 --page-bytes 12000

# 5. 按类型与报错精准检索（支持 --type USER|ASSISTANT|TOOL|SUBAGENT、--errors-only、--order oldest）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError" --errors-only --order oldest
```

## 工作原理

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall v4 流水线：1ms 尾扫、不可变 SHA-256 捕获、渐进首读与未读覆盖图、置顶锚定分箱以及查书式按需 CLI">
</p>

1. **毫秒级增量尾扫**：`recall_state.json` 维护字节偏移与周期状态，普通轮次仅 `seek` 末尾新增字节，约 1 ms 短路返回 `{}`。
2. **先捕获、再投影（Capture-First）**：检测到新 `CHECKPOINT` 时，跨端拼接 `/fork` 祖先链（兼容 CLI `history.jsonl` 与桌面端只读 `conversation_summaries.db`），先原子写入带 SHA-256 校验的 `recall_capture_cp<N>.json`，再按所选 Profile 派生精首读视图；多轮连续压缩直接校验并无损接续前序捕获。
3. **收缩守卫与双层去重**：结合原生 `# User Requests` / `# Parent Agent Messages` 差量折叠与同响应精确引用（避免同一条长提问在 §1 与 §4 重复出现）；对巨型只读文档输出行覆盖图，对小文档/小 Skill 经收缩守卫判定后直接内联，避免为了省几百字节多跑工具往返。
4. **置顶锚定分箱与围栏防逃逸**：所有内嵌代码块动态计算安全反引号长度（防止 `SKILL.md` 内代码块击穿排版）；交接协议与查书命令卡固定置顶在 Part 1，即便超 4 片上限也只裁剪中段历史，永不丢失恢复入口与末段对话。

## 可复现基准与实证边界

仓库自带零依赖脱敏合成基准 `benchmarks/replay_bench.py`（隔离临时目录运行，不读取本机任何真实会话）。在 Python 3.14 / Windows 实测（5 次中位构建耗时）如下：

| 合成场景 | `full`（v3 风格） | `balanced`（v4 默认） | `progressive` | `balanced` 相对 `full` | 构建耗时 |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. 重度编码 + 4,600 行参考文档 + 远期 Skill** | 45,798 B (2 片) | **34,213 B (1 片)** | 20,313 B (1 片) | **−25.3%** | 5.8 ms |
| **2. 短小会话（小载荷反例 · 收缩守卫生效）** | 2,561 B (1 片) | 2,579 B (1 片) | 2,568 B (1 片) | +0.7% | 1.4 ms |
| **3. 子代理审计 `node_modules`（兜底恢复）** | 5,304 B (1 片) | 5,323 B (1 片) | 2,616 B (1 片) | +0.4% | 1.4 ms |
| **4. 28 KB 超长报错栈 + 游标无损重拼** | 4,585 B (1 片) | 4,603 B (1 片) | 4,592 B (1 片) | +0.4% | 1.4 ms |

- 场景 4 中，`--step` 字节游标跨 **3 页** 100% 无损重拼 **28,838 B** 原始报错日志并通过 SHA-256 逐字节校验。
- **诚实口径说明**：上表仅衡量 Hook 注入载荷与机械重建延迟，不等同于整轮模型 Token 总成本或任务成功率；如场景 2 所示，短小会话中索引化并不占优，因此默认 `balanced` 通过收缩守卫将小内容直接内联，避免多余工具往返。

```bash
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

## 边界与注意事项

- **手动压缩 vs 自动压缩时序**：Antigravity 目前未提供独立 `PostCompact` Hook 事件。手动 `/compact` 后下一句提问享受**首轮零滞后**完整回水；对话中途跨阈值自动压缩时，宿主在单次调用内先跑 `PreInvocation` 再写入 `CHECKPOINT` 并直调同轮模型，因此自动压缩当步先看原生摘要，下一步工具调用或追问立即补齐完整回水。
- **严格故障安全放行（Fail-Open）**：任何日志损坏、权限限制或超时异常均自动输出 `{}` 并以状态码 `0` 退出，绝不阻塞主会话。

## 致谢与设计参考

- 底层 `PreInvocation` 增量尾扫、跨 `/fork` 溯源与多步 UTF-8 分箱演化自 **[Antigravity CLI 压缩后无损回水与跨 /fork 溯源方案 | AGY Post-Compact Rehydration](https://agy-rehydrate.pages.dev/)**。
- v4 不可变捕获、渐进查书（`--list` / 批量 `--select` / 字节游标分页）、收缩守卫、同响应引用与诚实反例披露深度参考了 **[LoopX 上下文交付指南与《Agent 读上下文，也需要一套“查书”的方法》](https://loopx-project.github.io/loopx/blog/zh/context-delivery/)**。
- 交接防重复劳动协议参考了 OpenAI Codex CLI 的 `Compaction / Handoff Prompt` 设计。
- `Episode` 分段衰减目录、高水位单次提醒与按需展开思路参考了 **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)**。

## 开发与贡献

交付档位常量表、宿主 `protojson` 协议约束、单测与基准说明见 [CONTRIBUTING.md](./CONTRIBUTING.md)；版本演进记录见 [CHANGELOG.md](./CHANGELOG.md)。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
