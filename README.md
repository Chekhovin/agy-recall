<p align="center">
  <strong>简体中文</strong> · <a href="./README.en.md">English</a>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall v4.1：面向 Antigravity 的上下文压缩自动存档、重点恢复与翻书式历史回查工具">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-C25934?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-355C8C?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-1E252B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
  <a href="./.github/workflows/ci.yml"><img src="https://img.shields.io/badge/CI-Linux%20%7C%20macOS%20%7C%20Windows-4A7C59?style=flat-square" alt="Cross-platform CI"></a>
</p>

**agy-recall** 是面向 Antigravity（`agy` CLI 与桌面端 2.0）的零依赖压缩记忆插件与按需查回工具。当对话执行 `/compact` 或跨 512K 自动压缩时，它会自动留存一份完整本地存档，把刚改过的代码、拍板过的决定和当前任务清单精简带回新窗口，并让你像翻书一样随时查回任意一段早期历史。在真实 861 步长会话实测中，它将压缩后上下文控制在 512K 窗口的 **12.1%**（`61.8K tokens`），后续 39 次读文件做到 **0 次重复盲读**，并保持 **96.22%** 的缓存命中率。

## 为什么需要它

Antigravity 自带的压缩只保留最近约 10 条提问和一段粗略摘要——刚改过的代码行号、报错退出码、确认过的选项、子代理核查结果、会话 `task.md` 清单乃至 `/fork` 分支前的约定都会丢掉；反过来如果把所有旧文件一股脑全塞回新窗口，又会白白占满空间。

| 对比维度 | 原生 `/compact` / 自动压缩 | 装上 `agy-recall`（`v4.1.0`）后 |
| :--- | :--- | :--- |
| **压缩后留下什么** | 仅剩粗略摘要，改码行号、问答决定与后台任务结果易丢失 | 自动留存 SHA-256 完整本地存档；近期改码、关键决定、子代理结论与已结束的后台任务直接跟进新窗口，多次压缩或跨 `/fork` 也不丢细节 |
| **长参考文档与旧记录** | 读过的行号记录清空，模型常常从头重读 | 近期在改代码保留行号；只读参考书、超 80 步未动的技能与旧改动自动收成**目录与已读/未读行号清单** |
| **找回早期细节与长报错** | 被折叠的步骤或几万字报错栈无法完整找回 | 像翻书一样按需调取：`--list` 看目录、`--select` 读分区、`--expand` 翻历史步数、`--step` 分页读全量长文、`--search` 搜报错 |
| **平时聊天的速度与占用** | 0 额外开销 | 平时每次发消息仅花 **~1 ms** 检查末尾日志，不常驻后台、不多占工具栏空间，实测保持 **96%+** 缓存命中 |

## 30 秒安装与开箱即用

### 1. 三行命令安装

仅使用 Python 3.10+ 标准库，无需安装任何第三方包，支持 Windows、macOS 与 Linux：

```bash
git clone https://github.com/Chekhovin/agy-recall.git
cd agy-recall
python install.py
```

`install.py` 会把脚本复制到 `~/.gemini/config/hooks/agy_recall.py`，并无损写入 `~/.gemini/config/hooks.json`（完整保留你原有的其他配置，自动清理旧版残留项，无需重启客户端即刻生效）。

日常自检或卸载：

```bash
python install.py --check
python install.py --uninstall
```

<details>
<summary>手动配置 <code>~/.gemini/config/hooks.json</code>（不使用安装脚本时）</summary>

将 `agy_recall.py` 放入 `~/.gemini/config/hooks/agy_recall.py`，并在 `~/.gemini/config/hooks.json` 中合并以下配置（macOS / Linux 可将 `python` 换为 `python3`）：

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

### 2. 压缩后会自动发生什么

装好后无需任何手动配置，全程自动运行：

- **自动存全档、精简带重点**：每次 `/compact` 或自动压缩后，下一轮对话会自动附带恢复卡片（按 `Ctrl+O` 可展开查看）。最近 80 步内修改过的代码（带行号与文件校验值）、已完成或重启关闭的后台任务状态、真实子代理结论（自动滤除自身群聊通知噪音）、确认过的问答决定与 `task.md` 直接保留；只读参考文件、超过 80 步未用的旧技能和早期改动则折叠成精简目录与已读/未读行号清单。
- **三档模式按需切换（环境变量 `AGY_RECALL_PROFILE`）**：
  - `progressive`（**默认推荐**）：最清爽省空间，默认保留最近 3 份在改代码、15 步内刚读过的 1 份活跃技能原文与近 10 条精选对话带进新窗口（自动滤掉“请稍候”类废话并避免历史标题打乱排版），其余文件与旧技能收成目录，常见场景一片就能装完；
  - `balanced`：保留更多近期小文件与近期小技能原文，只把超过 400 行 / 12 KB 的大文档或很久没动的旧记录收成目录；
  - `full`：经典全量直出模式，随时可一键切回。
- **窗口快满时提醒一次**：当对话超过约 88% 容量（默认 `450,000` tokens）时，温和提醒主会话一次（子代理会话自动静音）；可用 `AGY_RECALL_NUDGE=0` 关闭，或用 `AGY_RECALL_HIGH_WATER=460000` 调整提醒线。

### 3. 像翻书一样查回旧记录

平时不跑后台服务，也不往工具栏塞常驻工具占窗口。压缩后首屏顶部会直接给出当前会话专属的查询命令（支持完整会话 ID 或前 8 位前缀，自动跨 `/fork` 父分支查找，也可加 `--format json` 输出结构化结果）：

```bash
# 1. 先翻目录：看看存档里有哪些文件、决定、子代理报告及各自大小
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --list --depth 2

# 2. 按目录取内容：一次把需要的子代理结论或历史决定读出来（可选 --capture-sha256 校验存档）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --select /subagents/0 --select /decisions/0

# 3. 翻看指定历史步数：支持多段步号一次展开（自动跨 /fork 分支寻回）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 10-15,42,60-65

# 4. 分段读完超长单步：几十 KB 的长日志或报错栈按位置翻页读全，不漏一字
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --step 84 --offset 0 --page-bytes 12000

# 5. 按关键词搜历史：可限定只看报错（--errors-only）或按角色筛选（--type USER|ASSISTANT|TOOL|SUBAGENT）
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError" --errors-only --order oldest
```

## 工作原理

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall v4.1 三步工作流程：1. 平时悄无声息（约 1 ms 末尾检查） → 2. 压缩时留全档并带回重点 → 3. 需要细节随时按目录、步号或关键词无损翻查">
</p>

1. **平时悄无声息**：脚本记住上次读到的日志位置，日常每轮对话只检查末尾新增内容；没有发生压缩时约 **1 毫秒**直接返回空结果 `{}`，不拖慢响应，也不打乱模型缓存。
2. **压缩时先存全档、再挑重点带回**：检测到新压缩点时，先串联 `/fork` 历史分支，把完整现场存为带 SHA-256 校验的本地档案 `recall_capture_cp<N>.json`（连续多轮压缩也能直接接续，不会越压越失真）；随后挑出近期在改代码与关键结论生成恢复内容——对于折叠省不下 1 KB 的极小近期文件直接保留原文，把重复长提问与过渡废话清理干净，并将查询命令固定放在第一片最上方（每片严格 `<= 43 KB`，自动处理嵌套代码块，绝不被宿主 48 KiB 上限截断）。
3. **需要细节随时按需翻查**：收进目录的参考文档、旧技能、早期对话与超长报错栈都完整留在本地存档里，模型或你可以随时用上面的命令行工具精准调阅任意片段。

## 效果实测

### 真实 512K 长会话实测（861 步）

在一次真实多代理协作开发长会话（全长 861 步，日志 `2.33 MB`，在第 `585` 步达到 `513,436 tokens` 触发自动压缩）中的实测表现：

| 实测维度 | 真实长会话数据（861 步 @ 第 585 步自动压缩） | 实际效果 |
| :--- | :--- | :--- |
| **窗口空间瘦身** | `513,436 tokens` → 压缩后含恢复内容共 **`61,810 tokens`**（仅占 512K 窗口 **`12.1%`**）；本地存档 `81,453 B`，分 2 片（`41,034 B` + `20,915 B`）送达 | **腾出 `88.0%` 窗口空间**，全程零截断 |
| **避免重复读文件** | 压缩后连续 **39 次** `read_file` 中，已带回的代码行区间做到 **`0` 次重复重读**（仅精准补读未内联的中间 `65–160` 行） | **省去无效读盘与来回试探** |
| **跨压缩翻查旧记录** | 压缩近 200 步后用一次 `--search` 检索环境变量定义，直接命中压缩前第 `581/584` 步原始记录 | **陈年细节按需一查即准** |
| **稳定度与缓存命中** | 仅注入 1 次，后续 77 轮 0 重复触发、0 报错；恢复后 77 轮缓存命中率 **`96.22%`**（全段 78 轮 **`96.01%`**，连续 46 轮最高 **`99.19%`**） | **一次恢复长期稳定，不抖动缓存** |

### 可复现本地基准（v4.1.0）

仓库自带脱敏合成基准 `benchmarks/replay_bench.py`（在隔离临时目录运行，不读取本机任何真实会话）。在 Python 3.14 / Windows 下的 5 次中位实测结果：

| 测试场景 | `full`（全量模式） | `balanced`（均衡模式） | `progressive`（v4.1 默认） | 默认模式相比 `full` | 本地构建耗时 |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. 重度改码 + 4,600 行参考文档 + 早期技能** | 45,797 B (2 片) | 34,212 B (1 片) | **12,309 B (1 片)** | **−73.1%** | 6.2 ms |
| **2. 极短会话（小文件直接保留原文）** | 2,561 B (1 片) | 2,579 B (1 片) | **2,568 B (1 片)** | +0.3% | 1.7 ms |
| **3. 子代理排查 `node_modules` 依赖** | 5,304 B (1 片) | 5,323 B (1 片) | **2,616 B (1 片)** | **−50.7%** | 1.8 ms |
| **4. 28 KB 超长报错栈 + 分页完整还原** | 4,585 B (1 片) | 4,603 B (1 片) | **4,592 B (1 片)** | +0.2% | 1.6 ms |

- 场景 4 中，用 `--step` 分 **3 页** 将 **28,838 B** 原始长报错一字不差拼回，并通过 SHA-256 逐字节比对一致。
- **实事求是说明**：上表统计的是注入文本字节数与本地脚本耗时，不等同于模型端到端总 Token 消耗；如场景 2 所示，对话很短、文件很小时拆成目录并不省空间，此时脚本会自动直接保留原文，而在重度多轮编码场景（场景 1、3）中默认 `progressive` 能把恢复内容压进清爽的一片。

```bash
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

## 边界说明

- **手动 `/compact` 与自动压缩的生效时机**：Antigravity 目前没有独立的“压缩完成后”回调。手动输入 `/compact` 后，你的下一句提问**当轮就能拿到完整恢复内容**；如果是对话中途自动触发压缩，客户端会在同一次调用里先跑插件再写入压缩点并直接调一次模型，因此当步先看自带摘要，紧接着下一步工具调用或追问就会自动补齐完整现场。
- **故障自动放行，绝不卡住对话**：遇到任何日志格式异常、权限限制或超时，脚本都会静默返回 `{}` 并以状态码 `0` 退出，不影响正常使用。

## 致谢与灵感来源

- 底层日志增量检查、跨 `/fork` 历史串联与安全分片机制演化自 **[Antigravity CLI 压缩后无损回水与跨 /fork 溯源方案 | AGY Post-Compact Rehydration](https://agy-rehydrate.pages.dev/)**。
- 先存完整快照、像翻书一样按目录查回（`--list` / `--select` / `--step`）、小文件免折腾保留原文以及诚实展示小会话反例的做法，深度参考了 **[LoopX 上下文交付指南与《Agent 读上下文，也需要一套“查书”的方法》](https://loopx-project.github.io/loopx/blog/zh/context-delivery/)**。
- 防重复劳动的交接提示参考了 OpenAI Codex CLI 的 `Compaction / Handoff Prompt` 设计。
- 历史分段目录、高水位单次提醒与按步展开思路参考了 **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)**。

## 贡献与开源协议

各档位详细预算参数、宿主协议约束、单元测试与基准说明见 [CONTRIBUTING.md](./CONTRIBUTING.md)，版本更新记录见 [CHANGELOG.md](./CHANGELOG.md)。本项目基于 [MIT License](./LICENSE) 开源。
