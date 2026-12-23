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
| **🧬 ModelTrace 深度验真** | 揪出调包与跨家族换皮 | 内置开源 [ModelTrace](https://github.com/xqy2006/ModelTrace)（MIT）22 模型公开基准库，支持 3 轮联合开集归因、GitHub 一键同步与本地自建官方基准库 |
| **🐦 鹈鹕骑车 SVG 盲测** | 肉眼识破降智与缩水 | 经典 *Pelican Riding a Bicycle* 矢量绘图盲测，自动渲染横向对比画廊、支持浅/深/棋盘底色、盲测洗牌揭晓、与 `★` 基准并排放大对比、SVG 结构复杂度评分 |

### 3. 实用效率与交互
- **实时拉取 `/v1/models`**：点击「📡 同步厂商模型」或单行「同步模型」，免费拉取各厂商实际支持的模型列表并缓存到本地，也可随时手动指定模型 ID。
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
- **指纹库更新与自建**：点击工具顶部「🔄 更新指纹库」可直接从 GitHub 上游 `xqy2006/ModelTrace` 同步最新公开库；对于公开库尚未收录的新模型，可将自己官方账号的实测结果录入本地 `custom_bank.json` 作为私有基准长期比对。

---

## 快速开始

### 方式一：直接运行打包版（推荐）
1. 从 Releases 下载或直接使用构建好的 `ccswitch-sniffer.exe`。
2. 双击启动，程序会自动弹出独立应用窗口并自动探测本机 CC Switch 数据库；如果你的数据库在非默认目录，点击界面提示的 **「📂 浏览选择 cc-switch.db」** 即可。
3. 在顶部选择目标应用，勾选要测试的供应商，点击上方任一场景卡片的 `▶ 测` 即可开始嗅探。

> **提示**：发起实际测速会向所选供应商发送真实推理请求并消耗少量额度；仅点击「📡 同步厂商模型」为免费只读查询。也支持通过环境变量 `CC_SWITCH_DB=/path/to/cc-switch.db` 启动时直接指定数据库。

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

# 打包为单文件 Windows 可执行程序（输出位于 dist/ccswitch-sniffer.exe）
pip install pyinstaller
python -B -m PyInstaller --noconfirm ccswitch-sniffer.spec
```

---

## 项目结构

```text
.
├── server.py               # 本地 HTTP/SSE/NDJSON 后端、多协议测速引擎、DB 自动探测、SVG 评分与生命周期管理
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
