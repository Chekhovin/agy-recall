<p align="center">
  <strong>简体中文</strong> · <a href="./README.en.md">English</a>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall：面向 Antigravity 的压缩后无损状态回水、跨 /fork 溯源与按需步号回查工具">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-0EA5E9?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-38BDF8?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-F59E0B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
</p>

**agy-recall** 是面向 Antigravity（`agy` CLI 与桌面端 2.0）的零依赖全局 `PreInvocation` Hook 与按需历史回查工具。它在手动 `/compact` 或跨 512K 自动压缩后，从本地无损日志 `transcript_full.jsonl` 与工作区实时源码中恢复关键现场，并提供零常驻开销的步号展开与检索命令，解决压缩后“失忆”、重复读文件与 `/fork` 分支历史断代问题。

## 解决了什么问题

Antigravity 触发上下文压缩时，底层写入一条 `CHECKPOINT` 记录并用单段摘要替换早期历史。原生摘要仅保留最近约 10 条用户提问与概括总结，压缩前刚读过的代码行区间、报错退出码、子代理（Subagent）核查报告、会话根目录下的 `task.md`/方案文档，以及 `/fork` 父分支的早期约束都会从活跃上下文中消失。

| 场景维度 | 原生 `/compact` / 自动压缩 | 挂载 `agy-recall` v3 后 |
| :--- | :--- | :--- |
| **日常未压缩轮次开销** | 0 | **~1 ms 字节偏移尾扫，直接返回 `{}`，100% 命中 Prompt Cache** |
| **宿主 48 KiB 截断防护** | 超长单条注入会被宿主硬截断尾部 | 按 UTF-8 字节精确分箱为 `1–4` 个 `<= 43 KB` 分片，零截断零乱码 |
| **用户请求与 `/fork` 溯源** | 仅留本分支最近 ~10 条提问，`/fork` 断代 | 自动识别原生已含提问做差量去重，向上递归拼接 `/fork` 父分支历史 |
| **活跃代码与命令现场** | 源码上下文与刚跑完的报错输出清空 | 恢复 Top 4+4 行号感知代码窗口（含 `bash -lc` 触碰文件）与闭合工具弧 |
| **子代理与 Brain 文档** | 子代理返回正文丢失，中文方案易漏检 | 自动恢复最近 4 个子代理结论，独立挂载 `brain/<cid>/*.md` 不占源码槽位 |
| **超预算早期历史回查** | 压缩窗口外的早期细节无法定向找回 | 生成单行 `Episode` 分段目录，支持 `--expand` / `--search` 跨分叉无损调阅 |

## 快速安装

仅依赖 Python 3.10+ 标准库，无需安装任何第三方包，支持 Windows、macOS 与 Linux。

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

## 使用与按需回查

### 自动状态回水（零手动干预）

安装完成后无需改变任何日常习惯：

1. **压缩后自动注入**：执行 `/compact` 或跨阈值压缩后，下一轮模型推理前会自动注入 `[AGY-RECALL v3 | checkpoint=N]` 系统消息，并附带防重复劳动交接协议（禁止模型对已挂载的最新代码行区间重复调用 `read_file` 或重跑压缩前刚完成的检查命令）。在界面按 `Ctrl+O` 即可展开查看。
2. **88% 高水位单次提醒**：利用轨迹中 `PLANNER_RESPONSE` 的实时 Token 统计，累计上下文跨过 `450,000` tokens 时，单周期仅提醒一次模型将关键进展同步至 `task.md` 或在自然阶段边界手动 `/compact`。如需关闭提醒，设置环境变量 `AGY_RECALL_NUDGE=0`（自定义阈值可用 `AGY_RECALL_HIGH_WATER=460000`）。

### 按需历史展开与检索 CLI（零常驻 Schema 开销）

不注册常驻 MCP 工具，平时不占用任何工具定义 Token。当模型在压缩后需要核对早期折叠步骤的具体报错或 Diff 时，可直接执行回水末尾附带的单行命令（支持传入完整会话 ID 或前 8 位前缀，自动跨 `/fork` 祖先链寻址）：

```bash
# 按步号区间无损展开原始消息、工具结果与子代理回复（加 --verbose 附带完整思考与工具入参）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 35-48

# 在全会话及 /fork 父分支历史中检索关键词或正则表达式
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError"
```

## 工作原理

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall 执行流水线：1ms 增量尾扫、四层差量提取、多步安全分箱与按需步号回查">
</p>

1. **毫秒级增量尾扫**：`recall_state.json` 记录已扫描字节偏移与最近压缩步号；普通对话轮次仅 `seek` 读取新增末尾几 KB，1 ms 内短路放行。
2. **跨端 `/fork` 祖先链寻亲**：当子分支首步 `step_index > 0` 时，结合 CLI `history.jsonl` 与桌面端 `conversation_summaries.db`（只读模式）向上递归匹配父会话并严格按 `< K` 切片隔离，防止分叉后旧窗口的新聊天串入子分支。
3. **行号窗口合并与多通道去重**：采集历史 `read_file(StartLine, EndLine)` 区间与 `edit_file` 修改锚点，将大文件切为带精确行号的多窗口片段；对 `SKILL.md` 按名称与正文哈希双重去重，自动跳过 `trigger: always_on` 全局常驻规则。
4. **Episode 分段衰减与多轮增量固化**：按任务切换、`git commit` 与子代理闭环切分 `Episode`，近端保留逐字对话，早期折叠为单行结构化目录并缓存至 `sealed_cache`，多次连续压缩依然保持 `< 30 ms` 响应。

## 边界与注意事项

- **手动压缩 vs 自动压缩时序**：Antigravity 目前未提供独立的 `PostCompact` 事件。手动执行 `/compact` 后下一句提问享受**首轮零滞后**完整回水；对话中途跨阈值自动压缩时，宿主在单次调用内部先跑 `PreInvocation` 再生成 `CHECKPOINT` 并直接调用同轮模型，因此自动压缩后的第 1 步响应仅依赖原生摘要，进入下一步工具调用或追问时立即补齐完整回水。
- **故障安全放行（Fail-Open）**：任何日志损坏、权限限制或超时异常均自动回退输出 `{}` 并以状态码 `0` 退出，绝不阻塞主会话。

## 致谢与设计参考

- 本工具直接参考并演进自 **[Antigravity CLI 压缩后无损回水（Post-Compact Rehydration）与跨 /fork 溯源方案 | AGY Post-Compact Rehydration](https://agy-rehydrate.pages.dev/)**（奠定了 `PreInvocation` 增量尾扫、跨 `/fork` 线性溯源与多步 UTF-8 分箱基础）。
- 交接防重复劳动协议参考了 OpenAI Codex CLI 的检查点 `Compaction / Handoff Prompt` 机制。
- `Episode` 分段衰减目录、高水位单次提醒与 `--expand` / `--search` 按需回查设计参考了 **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)** 的 Compartments 与 `ctx_expand` 架构思想。

## 开发与贡献

内部字节预算常量表、宿主 `protojson` 协议约束与自动化测试说明见 [CONTRIBUTING.md](./CONTRIBUTING.md)。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
