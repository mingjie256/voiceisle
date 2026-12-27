<div align="center">

<img src="assets/voiceisle_logo.png" width="96" alt="声屿 · VoiceIsle Logo" />

# 声屿 · VoiceIsle

**看得懂屏幕、听得懂语音、点得准按钮 — Windows / macOS 全双工语音桌面智能体**

[参与贡献](CONTRIBUTING.md) · [安全说明](SECURITY.md)

![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20%7C%20macOS%2012%2B-8E8E93?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-2C2C2E?style=flat-square)
![Theme](https://img.shields.io/badge/Theme-Gray%20%7C%20White%20%7C%20Black-111111?style=flat-square)

</div>

---

## 预览

<table>
<tr>
<td align="center" width="50%">
<img src="assets/voiceisle_hud.png" width="520" alt="声屿 · VoiceIsle 单色灵动岛" /><br/>
<b>灰白黑极简灵动岛</b><br/>
一条细线、一颗状态点，不抢屏幕注意力
</td>
<td align="center" width="50%">
<img src="assets/voiceisle_settings.png" width="420" alt="声屿 · VoiceIsle 设置面板" /><br/>
<b>原版布局 · 深色极简外观</b><br/>
网关 / ASR / 档位 / 热键 / 日志一屏配置
</td>
</tr>
</table>

---

## 它是什么

**声屿（VoiceIsle）** 是一个面向 Windows 与 macOS 的轻量、全双工语音桌面智能体。按住 **F8** 或 **Option + 空格** 说话，它就会看当前屏幕、理解你的语音指令，并通过原生输入事件操作桌面应用。

它基于 **[灵言 · Lingora](https://github.com/asd550511919-gif/lingora)**（MIT）继续开发，在本仓库中完成了 macOS 原生适配、**通用点击准确性增强**、**任务中语音互斥与「插话」按钮**，以及**灰白黑极简主题**。

核心能力：

- **真·全双工语音**：闲时连续聆听（F9 开关），按住说话（PTT），`Esc × 2` 急停
- **零冗余模型配置**：只配一个 OpenAI Responses 兼容网关 + 任意 ASR，无需双工实时模型
- **原生桌面执行**：Windows 走 `sayhand.exe`；macOS 使用原生 CGI/AppleScript/截图链路
- **点得更准（macOS 增强）**：`click_text` 用 Apple Vision OCR 找文字中心；模型给出的粗略坐标会自动吸附到附近小按钮的文字框；点完画面没变化会自动放大出红十字修正图，**绝不盲目重复同一坐标**
- **任务中不打扰**：执行任务时自动暂停连续聆听并屏蔽语音输入；只有点顶部**「插话」**按钮后才接受新的对话，任务结束后自动恢复连续聆听
- **极简外观**：灵动岛、标注卡片、设置窗口统一为灰白黑单色，保留原来的窗口布局
- **本地安全锁**：只读模式（只看不点）、语音播报、个人声纹锁、空白屏幕/锁屏自动静音、本地桥接只监听 `127.0.0.1`
- **关键日志**：顶部 HUD + 设置窗底部日志区实时显示 ASR、模型、权限和任务状态

---

## 架构

```mermaid
flowchart TD
    subgraph IN["输入"]
        MIC["🎤 麦克风 / PTT（F8 · Option+空格）"]
        TXT["⌨️ 文本指令"]
        HOT["🔥 热键：F9 连续聆听 · Esc×2 急停 · 插话"]
    end

    MIC --> VAD["本地 VAD + 可选声纹锁（FireRedVAD · ERes2NetV2）"]
    TXT --> BRIDGE
    VAD --> ASR["/v1/audio/transcriptions 或 /v1/tools/asr"]
    ASR --> BRIDGE["voiceisle_bridge.py\n本地 OpenAI 兼容桥接"]

    BRIDGE --> VS["语音助手大脑（网关模型）"]
    BRIDGE --> GW["OpenAI Responses 兼容网关"]

    subgraph EXEC["桌面执行层"]
        WIN["Windows: sayhand.exe"]
        MAC["macOS: voiceisle_mac_agent.py\nscreen → model → tool → CGEvent / AppleScript"]
        OCR["Apple Vision OCR\nclick_text · snap_click_to_text"]
    end

    GW --> VS
    VS --> WIN
    VS --> MAC
    MAC --> OCR
    MAC --> ACT["点击 / 输入 / 滚动 / 快捷键 / 打开 App"]

    subgraph SAFE["本地安全层"]
        RO["只读模式硬锁"]
        GUARD["任务中语音屏蔽 · 插话开关"]
        FP["声纹锁 / 锁屏静音"]
        KILL["Esc ×2 急停"]
    end

    HOT --> GUARD
    GUARD --> BRIDGE
    BRIDGE --> RO --> WIN
    BRIDGE --> RO --> MAC
    RO --> HUD["声屿灵动岛 · 标注 · 设置窗"]
    BRIDGE --> HUD
```

---

## 文件结构

```text
voiceisle/
├── voiceisle.py                     # 入口：按平台自动选择 Windows 浮岛 / macOS 原生应用
├── voiceisle_platform.py            # 平台公共辅助
├── voiceisle_asr.py                 # ASR 适配（OpenAI Whisper / MiMo Chat / 自定义）
├── voiceisle_audio.py               # 语音引擎：VAD / 声纹 / PTT / 连续聆听
├── voiceisle_bridge.py              # 本地 OpenAI 兼容桥接（127.0.0.1:18779）
├── voiceisle_fastlane.py            # 常用桌面指令快速通道与安全过滤
├── voiceisle_island.py              # Windows 灵动岛 + 托盘
├── voiceisle_ui.py                  # Windows 设置窗口
├── voiceisle_win32.py               # Windows 原生能力封装
├── voiceisle_mac_app.py             # macOS 主应用：HUD / 设置窗 / 状态栏 / 权限检查
├── voiceisle_mac_hud.py             # macOS 灵动岛绘制（灰白黑极简主题）
├── voiceisle_mac_agent.py           # macOS 桌面执行内核（替代 sayhand.exe）
├── voiceisle_mac_input.py           # macOS 键鼠事件（Quartz CGEvent）
├── voiceisle_mac_ocr.py             # Apple Vision OCR：找文字、click_text、点击吸附
├── voiceisle_mac_screen.py          # macOS 屏幕抓图
├── voiceisle_mac_voice.py           # macOS 语音输入（PTT / 连续聆听）
├── voiceisle_mac_hotkeys.py         # macOS 全局热键（F8 / Option+Space / F9 / Esc×2）
├── voiceisle_mac_marks.py           # 桌面标注 / 回复卡片
├── voiceisle_macos.py               # macOS 平台封装（权限 / 屏幕 / 进程）
├── models/                          # 本地 ONNX 模型（模型权重不入库）
├── prompts/
│   ├── gateway_pro/                 # 主力档：高精平衡
│   ├── gateway_fast/                # 极速档
│   ├── gateway_kimi/                # 亚像素精准档
│   ├── gateway_ptt/                 # 按键说话档
│   ├── live/                        # 连续聆听提示词
│   └── mac/                         # macOS 系统提示词与工具说明
├── scripts/
│   ├── download_models.py           # 下载本地 VAD / 声纹模型
│   └── create_shortcut.ps1          # Windows 快捷方式
├── tests/                           # 单元测试与 macOS 集成测试
├── settings.toml                    # 档位与模型配置
├── requirements.txt
├── pyproject.toml
└── assets/
```

---

## 快速开始（Windows）

### 1) 环境

- Windows 10 / 11 x64
- Python 3.11+（推荐 3.12）
- 从 [Lenfaa/sayhand](https://github.com/Lenfaa/sayhand) 编译或下载 `sayhand.exe`，放到项目根目录

```bat
git clone https://github.com/mingjie256/voiceisle.git
cd voiceisle
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python scripts\download_models.py
python voiceisle.py
```

### 2) 配置

打开设置窗口，填写：

- **网关 Base URL**：任意 OpenAI Responses 兼容网关（如 `https://api.openai.com` / 你的中转网关）
- **网关 API Key**
- **ASR URL / 模型 / API Key**（OpenAI Whisper 兼容或 MiMo Chat 兼容）
- **对话档位**：`gateway_pro`（推荐）
- 需要时可勾选 **只读模式（不点击/不输入）**、**语音播报（TTS）**、**启动时自动连续聆听**

也可以参考 `.env.example` 在项目目录写入 `.env`。密钥仅保存在本机，`.env`、模型权重、个人声纹均已加入 `.gitignore`。

---

## macOS 版使用说明

macOS 版无需 `sayhand.exe`，也不要求 `onnxruntime`（未安装时 VAD 自动退化为能量检测）。

### 1) 安装依赖

```bash
cd voiceisle
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python voiceisle.py
```

首次启动会申请以下权限，请在「系统设置 → 隐私与安全性」中授权后重启应用：

- **辅助功能**：发送键盘/鼠标事件（CGEvent）
- **屏幕录制**：抓取当前屏幕画面
- **麦克风**：语音输入

设置窗口内点击 **显示权限检查** 可确认各项权限状态。

### 2) 操作方式

| 操作 | 功能 |
|---|---|
| 按住 **F8** 或 **Option + 空格** | 按键说话（PTT）；松开后自动发送。MacBook 若把 F8 用作媒体键，请按 **Fn + F8**，或在「键盘」设置中开启「将 F1、F2 等键用作标准功能键」 |
| **F9** | 开启 / 关闭连续聆听 |
| 连按两次 **Esc** | 紧急停止当前执行 |
| 点击顶部灵动岛 | 打开设置窗口（网关 / ASR / 文本指令） |
| 设置窗 **开始/停止连续聆听** | 手动切换连续聆听 |
| 顶部 **静音** | 切换麦克风静音 |
| 顶部 **急停** | 立即中止执行与语音播报 |

### 3) ASR 配置

在设置窗口填写 ASR URL、模型和 API Key。以 MiMo Chat ASR 为例：

```text
ASR URL   https://www.apigoto.com/v1/chat/completions
ASR 模型  mimo-v2.5-asr
语言      zh
```

程序会根据 URL 自动识别 OpenAI Whisper `/v1/audio/transcriptions` 或 MiMo Chat `/v1/chat/completions` 两种协议。

### 4) 任务中语音互斥

当声屿已经开始执行一个任务时：

- 顶部灵动岛显示 **「任务中」**，并出现 **「插话」** 按钮
- 自动暂停连续聆听并**屏蔽所有语音输入**，期间你说话不会打断当前任务
- 只有点击 **「插话」** 后才会重新开启聆听，把新的话作为补充对话提交
- 任务结束后自动恢复原来的连续聆听状态

### 5) 点击准确性增强

macOS 版在模型工具之外增加了三步纠偏：

1. **`click_text`**：先对当前截图做 Apple Vision OCR，直接点击「发送 / 保存 / 确定」等文字的中心
2. **点击自动吸附**：模型给出粗略 `act` 点击坐标时，若附近 32px 内存在短文字控件，自动吸附到文字中心并执行
3. **点击变化检测**：点击前后画面几乎无变化时，自动截取点击点周围的放大图（带红十字），提示模型不要重复同一坐标

---

## 测试

```bash
# 全部单元测试
python -m unittest discover -s tests -v

# 只跑核心 / macOS 集成测试
python -m unittest tests.test_core -v
python -m unittest tests.test_mac_integration -v
```

GitHub Actions 在 Windows 与 macOS 上运行平铺的 `py_compile` 检查和单元测试（见 `.github/workflows/ci.yml`）。

---

## 常见问题

**Q：F8 / Option + 空格没有反应？**
A：确认设置窗口显示「引擎已就绪」，且权限检查中「辅助功能」为开启状态；如果连续聆听正在运行，PTT 会自动暂存连续聆听并在松开后恢复。MacBook 需要 `Fn + F8` 或开启标准功能键。

**Q：点了按钮但没点中？**
A：优先让模型使用 `click_text`；普通 `act` 点击也会自动吸附附近文字控件。如果仍失败，把当前屏幕和指令通过文本指令发出来，或检查是否启用了只读模式。

**Q：API Key 会保存到哪里？**
A：macOS 优先保存在系统钥匙串；不可用时退回到 `~/.voiceisle/` 下权限为 0600 的本地加密文件。`.env` 已被忽略，不会进入 git。

**Q：Windows 版从哪里获取 `sayhand.exe`？**
A：见上游 [Lenfaa/sayhand](https://github.com/Lenfaa/sayhand) 的 Release，放到本仓库根目录即可。

---

## 许可证与致谢

本项目以 **MIT License** 开源。原始版权归 **Lingora Contributors (asd550511919-gif)** 所有；VoiceIsle 的修改部分由 VoiceIsle Contributors 维护。

特别致谢：

- **[灵言 · Lingora](https://github.com/asd550511919-gif/lingora)** — 原始项目与本分支基础
- **[Lenfaa/sayhand](https://github.com/Lenfaa/sayhand)** — Windows 原生桌面执行内核
- **[starixs/StarDive](https://github.com/starixs/StarDive)** — 音频与 Win32 工程参考
- **FireRedVAD / 3D-Speaker ERes2NetV2** — 本地语音模型
- 所有上游依赖与社区贡献者

完整第三方声明见 [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md)。
