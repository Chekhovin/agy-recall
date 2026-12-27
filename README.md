<p align="center">
  <strong>简体中文</strong> · <a href="./README.en.md">English</a>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall v4.2.4：面向 Antigravity 的上下文压缩自动存档、重点恢复、空闲唤醒守卫与翻书式历史回查工具">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-C25934?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-355C8C?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-1E252B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
  <a href="./.github/workflows/ci.yml"><img src="https://img.shields.io/badge/CI-Linux%20%7C%20macOS%20%7C%20Windows-4A7C59?style=flat-square" alt="Cross-platform CI"></a>
</p>

**agy-recall** 是面向 Antigravity（`agy` CLI 与桌面端 2.0）的零依赖压缩记忆插件与按需查回工具。当对话执行 `/compact` 或跨 512K 自动压缩时，它会自动保存结构化本地快照，把刚改过的代码、拍板过的决定和当前任务清单精简带回新窗口，并让你像翻书一样从原始日志查回早期历史。在真实 861 步长会话实测中，它将压缩后上下文控制在 512K 窗口的 **12.1%**（`61.8K tokens`），后续 39 次读文件做到 **0 次重复盲读**，并保持 **96.22%** 的缓存命中率。

> [v4.2.4 更新记录](CHANGELOG.md#424---2026-12-28)：修复 10 项功能问题，优化大量未决工具调用下的历史检索。现有配置无需修改。

## 为什么需要它

Antigravity 自带的压缩只保留最近约 10 条提问和一段粗略摘要——刚改过的代码行号、报错退出码、确认过的选项、子代理核查结果、会话 `task.md` 清单乃至 `/fork` 分支前的约定都会丢掉；反过来如果把所有旧文件一股脑全塞回新窗口，又会白白占满空间。

| 对比维度 | 原生 `/compact` / 自动压缩 | 使用 `agy-recall v4.2.4` |
| :--- | :--- | :--- |
| **压缩后留下什么** | 仅剩粗略摘要，改码行号、问答决定与后台任务结果易丢失 | 本地快照保留结构化状态，原始会话日志保留逐步记录，工作区文件和技能全文从磁盘读取 |
| **长参考文档与旧记录** | 读过的行号记录清空，模型常常从头重读 | 近期在改代码保留行号，刚读过的活跃技能保留原文；只读参考书、超 80 步未动的旧技能与旧改动自动收成**目录与已读/未读行号清单** |
| **找回早期细节与长报错** | 被折叠的步骤或几万字报错栈无法完整找回 | 像翻书一样按需调取：`--list` 看目录、`--select` 读分区、`--expand` 翻历史步数、`--step` 分页读全量长文、`--search` 搜报错 |
| **后台空闲唤醒与日常开销** | 空闲通知可能触发长上下文重读 | 在同一 Hook 进程核对两份日志和待投递队列。证据不足就放行，无需常驻后台或额外工具定义 |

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

`--check` 从配置目录运行 `hooks.json` 中注册的 `PreInvocation` 命令，沿用注册的超时设置，并检查命令是否以状态码 `0` 返回 `{}`。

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

- **自动保存快照、带回重点**：双日志对齐、快照与状态保存成功后，恢复卡片（`Ctrl+O` 展开）展示近期修改、后台结果、子代理结论、确认的决定和 `task.md`。问答与写入须匹配 `DONE`。具名回执可以跨轮次或压缩点补到；匿名回执只在同批且无歧义时按序匹配。即使两批都没有 ID，也不会用上一批的迟到结果确认下一批的问答或写入。多个未决调用共用同一个 ID 时也不确认，等歧义解除后可正常复用。
- **核对已读行**：回放时将历史读取正文与当前文件逐行比对，优先认可与磁盘原文一致的 `2026:` 等数字标题，同时保留前导空行和 `2:` 这样的编号空行。解析出的行号超出请求范围时不记为已读。失败或未确认的写入不会清空已读范围。内容不符不计入已读，追加的行不会因文件变长被算作已读。旧日志只有合法窗口头时沿用声明区间，无法验证旧正文。文件和技能片段来自当前磁盘，不是历史文件备份。
- **三档模式按需切换（环境变量 `AGY_RECALL_PROFILE`）**：
  - `progressive`（**默认推荐**）：最多内联 3 份近期改动的代码和 10 条对话。在技能与 Brain 工件共享的 `7,500 B` 预算内，强制为 15 步内的 1 份活跃技能保留内联位置，技能片段上限为 `3,500 B`。额外的小型近期技能若折叠节省不足 `1,000 B`，也可在预算内保留。
  - `balanced`：保留更多近期小文件与近期小技能原文，只把超过 400 行 / 12 KB 的大文档或很久没动的旧记录收成目录；
  - `full`：经典全量直出模式，随时可一键切回。
- **高水位提醒**：主会话每个压缩周期最多提醒一次（默认 `450,000` tokens）。提醒、守卫和恢复卡优先使用显式身份。身份不明时最多探测日志开头 128 KiB；遇到截断的长记录时，按可见的顶层类型区分用户输入和模型响应。无法确认主会话时不提醒、不拦截。可用 `AGY_RECALL_NUDGE=0` 关闭，或用 `AGY_RECALL_HIGH_WATER=460000` 调整阈值。
- **空闲守卫**：仅在主会话 `invocationNum == 0` 时判断纯空闲通知。宿主与请求的根会话标识冲突时放行，不计观察次数，也不发高水位提醒。冲突本身不能证明是子代理，自发消息和 Swarm 广播不会作为父代理任务写入恢复卡。先查压缩日志和 Antigravity `2.38+` 的待投递队列，拦截或观察计数前再比对完整日志尾部。`observe` 只统计本应拦截的轮次，模拟冷却但不延迟切回 `block` 后的真实拦截。出现新输入、任务完工、日志不一致或无法保存冷却记录时放行。可设置 `AGY_RECALL_IDLE_GUARD=block|observe|off`（默认 `block`）和 `AGY_RECALL_IDLE_COOLDOWN_SEC=300`。

### 3. 像翻书一样查回旧记录

恢复卡片顶部提供当前会话的回查命令，支持 `/fork` 祖先与 `--format json`。将示例中的 `7739f9f1` 换成完整 ID 或唯一前缀。多个会话匹配时不会自动选最新的；请改用完整 ID，仍有歧义时用 `--transcript <完整日志路径>` 代替 `--cid`。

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

`--type TOOL` 和 `--expand` 能识别发送者与任务 ID 一致的后台完工消息；命令头中的非零退出码（含 LF、CRLF 或无末尾换行）可用 `--errors-only` 找到。`--expand` 保留没有正文的失败命令。已关联到读文件、问答等非命令工具的正文，即使形似退出码也按原文处理。无法关联调用的旧日志仍按命令头识别。异常工具字段不会阻断后续正常步骤的检索，`--step` 仍保留原始内容。无快照回放与落盘快照使用相同的 `/tool_arcs` 筛选规则：普通结果只看最近 10 步，排除成功的纯读取；与后台完工记录合并后保留最近 8 条，并另列全部运行中任务。`--type SUBAGENT` 排除普通系统通知、任务完成、自发消息和 Swarm 广播。

`--page-bytes` 限制每页正文的 UTF-8 字节数，`--max-output-bytes` 限制整个响应（含元数据、转义和末尾换行）。沿用 `next_offset` 续读，不要自行累加页长。预算不足以容纳元数据或下一个完整字符时会以非零状态退出，请调大相应预算。

## 工作原理

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall 三步工作流程：校验压缩日志，压缩后保存快照，再按需查回细节">
</p>

1. **核对历史**。按顶层 `step_index` 判断检查点是否过旧，不依赖字段顺序。跳过无法解析的历史行，但将其原始字节纳入检查点前缀校验。补写或修复历史后重新核对快照；固定过期摘要的查询会报错。只有 JSON 键序、空白、转义或换行变化时，规范化历史摘要相同就只刷新快照，不重发卡片。
2. **先存快照，再带回重点**。脚本串联 `/fork` 历史分支，生成带 SHA-256 摘要的 `recall_capture_cp<N>.json`。保留最近 3 份，编号回退时也保留当前快照，默认按完整日志的检查点顺序从后往前找已保存的快照，不按文件修改时间选取，也不必等状态写入成功。快照保存用户请求时间线、决定、子代理摘要、文件和技能的元数据与大纲、阶段目录、最近最多 8 条已关闭的工具调用记录（每条输出最多 `8,000 B`），以及所有可识别的运行中后台任务。恢复卡片把查询命令放在第一片顶部，每片不超过 `43 KB`。
3. **按数据来源查询**。用 `--list` 和 `--select` 浏览结构化快照。用 `--expand` 或 `--search` 在 `transcript_full.jsonl` 中定位原始历史，再用 `--step` 逐步读取或无损分页还原超长报错栈。用 `read_file` 从磁盘读取工作区文件和技能全文。

## 效果实测

### 真实 512K 长会话实测（861 步）

在一次真实多代理协作开发长会话（全长 861 步，日志 `2.33 MB`，在第 `585` 步达到 `513,436 tokens` 触发自动压缩）中的实测表现：

| 实测维度 | 真实长会话数据（861 步 @ 第 585 步自动压缩） | 实际效果 |
| :--- | :--- | :--- |
| **窗口空间瘦身** | `513,436 tokens` → 压缩后含恢复内容共 **`61,810 tokens`**（仅占 512K 窗口 **`12.1%`**）；本地存档 `81,453 B`，分 2 片（`41,034 B` + `20,915 B`）送达 | **腾出 `88.0%` 窗口空间**，全程零截断 |
| **避免重复读文件** | 压缩后连续 **39 次** `read_file` 中，已带回的代码行区间做到 **`0` 次重复重读**（仅精准补读未内联的中间 `65–160` 行） | **省去无效读盘与来回试探** |
| **跨压缩翻查旧记录** | 压缩近 200 步后用一次 `--search` 检索环境变量定义，直接命中压缩前第 `581/584` 步原始记录 | **陈年细节按需一查即准** |
| **稳定度与缓存命中** | 仅注入 1 次，后续 77 轮 0 重复触发、0 报错；恢复后 77 轮缓存命中率 **`96.22%`**（全段 78 轮 **`96.01%`**，连续 46 轮最高 **`99.19%`**） | **一次恢复长期稳定，不抖动缓存** |

### 可复现本地基准（v4.2.4）

`benchmarks/replay_bench.py` 在隔离临时目录运行四个合成场景。下表为 Python 3.15.3 / Windows 上 5 次运行的构建耗时中位数。上面的 861 步数据是一次历史实测，不代表每次会话的缓存命中率。

| 测试场景 | `full`（全量模式） | `balanced`（均衡模式） | `progressive`（默认） | `progressive` 相比 `full` | `progressive` 构建耗时中位数（ms） |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. 重度改码 + 4,600 行参考文档 + 早期技能** | 46,086 B (2 片) | 34,486 B (1 片) | **14,474 B (1 片)** | **−68.6%** | 17.2 ms |
| **2. 极短会话（小文件直接保留原文）** | 2,844 B (1 片) | 2,848 B (1 片) | **2,851 B (1 片)** | +0.2% | 3.3 ms |
| **3. 子代理排查 `node_modules` 依赖** | 5,588 B (1 片) | 5,592 B (1 片) | **2,899 B (1 片)** | **−48.1%** | 4.3 ms |
| **4. 28 KB 超长报错栈 + 分页完整还原** | 4,868 B (1 片) | 4,872 B (1 片) | **4,875 B (1 片)** | +0.1% | 3.9 ms |

- 场景 4 中，用 `--step` 分 **3 页** 重建完整的 **28,838 B** 报错步骤，并与合成样例的预期内容逐字节比对，同时校验 SHA-256。
- 各档位每轮都从没有快照的状态开始，构建耗时包含快照写入。表中的字节数是注入宿主的 UTF-8 文本大小，后续查回和模型调用会另外消耗时间与 Token。场景 2 中的小文件直接保留原文，场景 1、3 中默认 `progressive` 将恢复内容控制在一片。
- **未决调用检索**：同一命令还会在日志末尾查找一条用户消息。500、1,000、2,000、4,000 个调用未收到回执时，检索中位数分别为 4.81、9.43、24.09、40.27 ms；4,000 个调用全部收到回执时为 66.60 ms（日志多 4,000 行）。按 ID 索引未决调用，避免每批重复遍历积压记录。计时不含样本生成或 Python 启动，不是跨机器性能保证。

```bash
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

## 边界说明

- Antigravity 目前没有独立的“压缩完成后”回调。执行手动 `/compact` 后，插件通常在下一句提问时补上恢复卡片。对话中途触发自动压缩时，客户端先运行插件，再写入压缩点，此时模型先看到自带摘要。完整日志出现对应的压缩点后，插件会在下一次工具调用或追问时补上卡片。
- **并发与重试**：每个会话用 `recall_state.lock` 互斥。锁忙时返回 `{}`，进程退出释放锁，文件可保留。快照或状态写入失败时不发卡片。首次状态提交失败且成功保存 `recall_state.retry` 后，即使已超过 8 步，核对快照摘要、会话、检查点及原始或规范化历史均相符时仍可补发。 双日志未对齐时，待处理点绑定压缩日志截至该检查点的规范化摘要；仅步号相同不能让另一段过期历史获得补发资格。
- **旧版升级**：旧快照仍可查。缺少规范化摘要时，校验旧快照和原始日志前缀；两份日志都被重排时，尝试按常见旧版 JSONL 格式验证整段历史。确认相同后先保存去重依据，再刷新快照。磁盘文件或输出档位的变化本身不触发重发。若无法证明等价且没有送达标记，宁可重新发送，也不静默漏掉计划变化。旧回执规则生成的快照在下次压缩时从日志重放。
- **故障放行**：Hook 捕获异常时输出 `{}` 并正常退出。若宿主强制终止进程，则无法保证输出或退出码。

## 致谢与灵感来源

- 底层日志增量检查、跨 `/fork` 历史串联与安全分片机制演化自 **[Antigravity CLI 压缩后无损回水与跨 /fork 溯源方案 | AGY Post-Compact Rehydration](https://agy-rehydrate.pages.dev/)**。
- 先存完整快照、像翻书一样按目录查回（`--list` / `--select` / `--step`）、小文件免折腾保留原文以及诚实展示小会话反例的做法，深度参考了 **[LoopX 上下文交付指南与《Agent 读上下文，也需要一套“查书”的方法》](https://loopx-project.github.io/loopx/blog/zh/context-delivery/)**。
- 防重复劳动的交接提示参考了 OpenAI Codex CLI 的 `Compaction / Handoff Prompt` 设计。
- 历史分段目录、高水位单次提醒与按步展开思路参考了 **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)**。
- 后台空闲唤醒守卫（`transcript` 尾部与 `messages/undelivered` 双源核验、冷却防自旋与 `terminationBehavior: "terminate"` 拦截思路）受 **[zou172866/Antigravity-agy-dart](https://github.com/zou172866/Antigravity-agy-dart)**（MIT License）启发并独立重构为纯 Python 标准库实现。

## 贡献与开源协议

各档位详细预算参数、宿主协议约束、单元测试与基准说明见 [CONTRIBUTING.md](./CONTRIBUTING.md)，版本更新记录见 [CHANGELOG.md](./CHANGELOG.md)。本项目基于 [MIT License](./LICENSE) 开源。
