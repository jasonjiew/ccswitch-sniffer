# ccswitch-sniffer

**CC Switch 供应商嗅探、测速与防降智验真工具**

零侵入（只读模式）自动发现并读取本地 CC Switch 数据库，一站式完成多应用 AI 供应商的 **连通性嗅探、首字/吞吐测速、协议指纹聚类、ModelTrace 模型真伪验真** 以及 **鹈鹕骑车 SVG 降智盲测**。

---

## 核心特性

### 1. 多应用支持、自动目录探测与只读安全
- 支持 **Codex、Claude Code、Claude Desktop、OpenCode、DSH、ZCode、Gemini CLI** 共 7 类 CC Switch 应用配置。
- **自动探测 + 手动选择 CC Switch 目录**：分发给同事使用时无需固定路径——工具会自动依次扫描自定义配置、环境变量 `CC_SWITCH_DB`、默认 `~/.cc-switch/cc-switch.db`、`%APPDATA%` / `%LOCALAPPDATA%`、`Documents` 及程序同级目录；若未自动找到或想切换其他库，可直接点击左上角状态徽章打开 **「📂 CC Switch 数据库路径设置」**，通过系统文件选择器挑选 `cc-switch.db` 或粘贴所在目录（自动记忆保存）。
- 自动兼容 **OpenAI Responses、OpenAI Chat Completions、Anthropic Messages、Google Gemini SSE** 四大流式协议与认证方式（含 Codex ChatGPT OAuth 令牌热读取）。
- **严格只读** 打开 SQLite 数据库，绝不修改任何 CC Switch 配置；所有 API Key 仅在本地 `127.0.0.1` 后端内存中使用，前端与导出报告均不含任何密钥。

### 2. 四大一键嗅探场景
| 场景模式 | 用途 | 核心能力 |
| :--- | :--- | :--- |
| **⚡ 极速延迟测速** | 日常挑最快线路 | 并行探测可用性、TTFB、首字延迟（TTFT）、总耗时、真实解码 TPS、假流式/隐藏思考识别 |
| **🛡 协议与防降级体检** | 核查中转站协议与基础智力 | 精确算术/字符串反转/斐波那契校验、协议指纹哈希、CF 边缘节点、两两文本与协议相似度矩阵 |
| **🧬 ModelTrace 深度验真** | 揪出调包与跨家族换皮 | 内置开源 [ModelTrace](https://github.com/xqy2006/ModelTrace)（MIT）23 模型公开基准库，支持 3 轮联合开集归因、GitHub 一键同步与本地自建官方基准库 |
| **🐦 鹈鹕骑车 SVG 盲测** | 肉眼识破降智与缩水 | 经典 *Pelican Riding a Bicycle* 矢量绘图盲测，自动渲染横向对比画廊、支持浅/深/棋盘底色、盲测洗牌揭晓、与 `★` 基准并排放大对比、SVG 结构复杂度评分 |

### 3. 实用效率与交互
- **实时拉取 `/v1/models`**：点击「同步模型」或单行「同步模型」，免费拉取各厂商实际支持的模型列表并缓存到本地，也可随时手动指定模型 ID。
- **开箱即用单文件分发**：打包后的单个 `ccswitch-sniffer.exe` 已内嵌全部前端与 ModelTrace 指纹库，无需安装 Python，双击以独立桌面应用窗口打开；关闭窗口后后台服务会在约 2~3 秒内自动退出。
- **离线报告导出**：支持一键导出无密钥脱敏的纯静态 HTML 报告（包含测速榜单与鹈鹕 SVG 对比画廊）及 JSON 原始数据。
- **精细控制**：支持并发数、测试轮次、推理强度（`reasoning.effort`）、系统/直连/自定义代理持久化、单行独立中止、历史测速快照回看与即时搜索筛选。

---

## 开源模型指纹库说明与引用

本项目的「🧬 ModelTrace 深度验真」能力直接引用并内置了开源项目 **[xqy2006/ModelTrace](https://github.com/xqy2006/ModelTrace)**（MIT License）的模型指纹核心算法与公开基准库：

- **引用文件**：
  - `modeltrace/fingerprint-core.js`：ModelTrace v6 数值分布特征提取与开集归因计算核心。
  - `modeltrace/unified_bank.json`：官方 GPT / Claude 系列多模型公开指纹基准库。
  - `modeltrace/LICENSE`：保留原作者 MIT 许可证声明。
- **工作原理与隐私**：通过让模型直接生成 308~342 个 `[1, 355]` 区间整数序列，在本地浏览器端比对模型固有的数值先验分布特征与公开基准库，计算开集归因概率与未知模型概率 `pU`，全程本地离线计算，不向第三方上传你的 API Key 或测试记录。
- **指纹库更新与自建**：点击工具顶部「指纹库」可直接从 GitHub 上游 `xqy2006/ModelTrace` 同步最新公开库；对于公开库尚未收录的新模型，可将自己官方账号的实测结果录入本地 `custom_bank.json` 作为私有基准长期比对。

---

## 快速开始

### 方式一：直接运行打包版（推荐）
1. 从 Releases 下载或直接使用构建好的 `ccswitch-sniffer.exe`。
2. 双击启动，程序会打开独立窗口并自动探测本机 CC Switch 数据库。顶部「CC Switch 配置」角标显示当前应用的厂商数。点击可查看可测厂商数、全库记录数和只读路径，也可以浏览文件或粘贴目录后按回车切换。
3. 选择目标应用，勾选要测试的供应商。宽屏下测试配置在左侧，窄屏下位于顶部。点击场景名称可先查看或调整参数，再点「开始测试」。点击场景旁的三角按钮或「一键运行」会按预设立即发起请求。
4. 在「测速榜单」按 `/` 搜索厂商、模型或地址。「未测」可筛出还没有结果的厂商。筛选保留原有勾选，点击「仅选匹配项」可将测试范围限定为当前匹配的可测厂商。点击顶部速度指标可清除筛选并按该项排序。点击「可用率」可查看失败项，点击「协议指纹」可打开比对页。
5. 点击星标固定比对基准，再点一次恢复自动选择。点击榜单相似度或矩阵分数可直达评分明细。切换轮次可查看该轮的字段和输出，勾选「仅显示差异字段」仍保留两侧正文。可交换 A、B 或返回榜单。
6. 在「实时输出」筛选运行中或失败的厂商。长输出卡片预览前 2,000 个字符，点击「详情」查看完整输出。「复制」保留完整正文。顶部「导出」菜单可保存 HTML 或 JSON。
7. 顶部「指纹库」角标显示公开和自建条目总数。同一模型在两库中各占一条。点击可查看各库数量、按系列筛选、搜索和复制公开模型 ID，或同步公开库。角标显示「…」时正在读取或同步，「!」表示读取失败或未找到数据库。同步失败但旧库仍可用时，角标保留数量并显示为橙色。

**如何看评分**

- 混合测试时，可切换「排名范围」。顶部速度指标、榜单名次和图表只统计同组结果，可用率和指纹概况保留全局统计。假流式或缺少解码时长的回答按端到端速度显示。仅当全组都无法测得解码速度时，才按端到端速度排名。
- 普通探针按协议 55% 和正文 45% 计算相似度。实返模型、响应 ID 样式、输出 ID 前缀、事件序列中，至少两项需双方均有记录。多轮按轮次编号配对，对共同成功轮的未取整得分求均值，标明配对数与计划轮数，矩阵中星号表示轮次不全。任一轮截断、配对缺少有效正文或协议证据、探针不同或无法确认自定义提示词相同时，不给综合分。相似度无法证明模型身份。
- ModelTrace 的公开库归因、协议相似度和数字分布相似度分别展示。按指纹列排序时看公开库中请求模型的概率，库外模型不参排。最高候选可能是其他模型，拒绝归因表示证据不足。归因与数字比对都剔除截断、无效、过短和完全重复的数字序列。矩阵和自建库使用实测数字频率计算 Jensen–Shannon 相似度，自建库会排除与已记录样本哈希相同的轮次。样本量会影响结果。
- ModelTrace 也会排除整轮重复同一个数字，或按 2 至 8 个数字的固定周期循环的输出。此规则同样用于自建库新样本，已有库文件保持原样。
- Pelican SVG scores are code structure references. Static output scores up to 100. Animated output scores up to 73, using structure 55, valid declarative animation 8, infinite looping 6, and up to 4 for extra targets. The score does not judge whether the pelican or bicycle is correct, visual quality, or natural motion. Complex CSS may be missed. Stored older results are re-scored locally when their full SVG text is available.
- SVG 盲测会在画廊和放大预览中隐藏名称、分数及耗时。点击「喜欢」标记作品，揭晓后可按原编号核对厂商和分数。标记仅保留在本次页面中，重新测试或切换快照会重置。并排预览时，左右方向键切换左图，右图保持固定。

**资源占用和升级说明**

- Windows 独立窗口优先使用 Chrome 和专用目录 `app-profile-chrome`。仅安装 Edge 时复用常规 Edge 环境打开应用窗口，避免旧版独立配置下通知数据库反复恢复产生的后台读写。升级前请先关闭旧窗口。
- 原有 `app-profile` 目录保留。浏览器中保存的历史、主题和代理偏好按浏览器配置和本地端口隔离，不会自动迁移到新窗口。CC Switch 数据库、模型缓存和本地自建指纹库仍沿用原路径。
- 页面仅渲染当前视图，切到后台会暂停实时界面刷新。测试计时和结果采集继续进行。SVG 画廊自动播放屏幕内的声明式动画，滚出视口或打开弹窗后释放后台预览。画廊与放大预览共用播放开关。开启系统「减少动态效果」时默认静止。JS 沙箱需在当前页面手动开启。
- 普通测速只读取公开指纹库摘要。首次分析 ModelTrace 结果或恢复相关历史时才加载完整库，优先在单个后台线程归因。多轮测试结束或手动停止后，使用已完成的有效样本统一计算。切换历史或重复选择相同阈值时复用本次会话的计算结果。
- 每轮请求只从 CC Switch 读取目标厂商的配置。大型模型下拉列表在点击或键盘聚焦时填入完整选项。
- 浏览器空间不足时，部分历史快照或最新结果可能只保留在当前窗口。看到空间提示后，请在关闭前导出所需结果。

> **提示**：发起实际测速会向所选供应商发送真实推理请求并消耗少量额度；仅点击「同步模型」为免费只读查询。也支持通过环境变量 `CC_SWITCH_DB=/path/to/cc-switch.db` 启动时直接指定数据库。

### 方式二：从源码运行（Python 3.11+）

```bash
pip install urllib3
python server.py --open
```

或者在 Windows 下直接双击 `start.bat` 启动，`stop.bat` 停止后台服务。

---

## 本地开发、测试与打包

项目全部单元测试均使用本地模拟流与临时 SQLite 库，**不会**向任何外部供应商发出真实请求：

```bash
# 运行完整单元测试（协议解析、模型同步、SVG 评分、DB 自动探测、生命周期、错误分类）
python -B -m unittest test_adapters -v

# 可选的界面回归测试，需开发环境安装 Node.js、Playwright 和 Chromium
# 测试拦截所有 HTTP 请求，无需启动本地服务或配置供应商
node test_ui.cjs

# 打包为单文件 Windows 可执行程序（输出位于 dist/ccswitch-sniffer.exe）
pip install pyinstaller
python -B -m PyInstaller --noconfirm ccswitch-sniffer.spec
```

---

## 项目结构

```text
.
├── server.py               # 本地 HTTP/SSE/NDJSON 后端、多协议测速引擎、DB 自动探测、SVG 评分与生命周期管理
├── svg_motion.py           # SMIL 与 CSS 动画的离线检测
├── adapters.py             # CC Switch 多应用配置读取、端点拼接、模型列表解析与协议适配
├── index.html              # 零构建单文件前端工作台（测速榜单、SVG 盲测画廊、ModelTrace 归因、DB 路径选择器）
├── modeltrace/             # 引用的开源 ModelTrace 指纹核心算法与公开基准库（xqy2006/ModelTrace · MIT）
├── test_adapters.py        # 离线回归测试集
├── ccswitch-sniffer.spec   # PyInstaller 单文件打包配置
├── start.bat / stop.bat    # Windows 源码快捷启停脚本
└── README.md
```

---

## 致谢与许可

- 模型指纹开集归因算法与公开基准库引用自开源项目 **[xqy2006/ModelTrace](https://github.com/xqy2006/ModelTrace)**（MIT License），完整许可见 [modeltrace/LICENSE](modeltrace/LICENSE)。
- 鹈鹕骑自行车 SVG 基准灵感来自 Simon Willison 的经典 LLM 绘图测试。
