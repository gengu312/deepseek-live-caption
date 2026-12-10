# DeepSeek 实时同传字幕 (`deepseek-live-caption`)

一款面向 **Apple Silicon macOS (14.2+)** 的轻量原生双语会议实时字幕与逐字稿桌面应用：
**本地 GPU 语音识别（`mlx-audio` · 支持 `Cohere Transcribe 2.0 / Nano` 与 `Qwen3-ASR-1.7B` 一键热切换）+ DeepSeek 极速翻译（`deepseek-flash` / `deepseek-v4-pro`）**。

> **核心定位**：不往会议室里拉机器人（No-Bot）、不装 BlackHole 虚拟声卡、不挑会议平台、共享屏幕自动隐身，本地识音最快 **~60ms**，开 1 小时英文会议仅约 **¥0.2 ~ ¥0.3**。

---

## 本地 ASR 引擎对比与选型（支持界面内一键热切换）

应用内置三档本地 Apple Silicon MLX 语音模型，默认开启 **「⚡ 智能调度」**（`英 → 中` 自动走 60ms 极速 `Cohere 2.0 Nano`，`中 → 英 / 自动 → 中` 自动切 `Qwen3-ASR 1.7B` 保中文口语与热词），也可在状态栏或「⚙ 设置」中随时手动锁定任意档位，**无需重启直接热切换**：

| 引擎档位 | 模型体积 | 实测冷加载 | 10s 英文热识别 | 峰值显存 | 核心优势与推荐场景 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`Cohere 2.0 Nano`** *(默认轻量档)* | **554 MB** | ~0.19 s | **~60 ms** | ~0.65 GB | 极速低占内存、支持 `clean` 自动去口水词（`um / uh`），**首选英文实时会议 & 16GB 内存 Mac** |
| **`Cohere 2.0 (2B)`** *(英文高精档)* | 2.4 GB | ~0.30 s | **~130 ms** | ~2.5 GB | 英文开源第一梯队精度、自动规范化数字/百分比（如 `99.9%`），**适合重度英文跨国会议** |
| **`Qwen3-ASR 1.7B`** *(中文/热词档)* | 3.8 GB | ~2.0 s | ~580 ms | ~5.1 GB | 支持 52 语种与国内方言、**原生 `hotwords` 术语声学偏置**，**首选中文口语 / `中 → 英` / 强术语会议** |

*(注：耗时与显存为 Apple M5 Pro 实测参考值；`Cohere Transcribe 2.0` 系列要求 `mlx-audio >= 0.6.10`。)*

---

## 适用范围：支持哪些会议软件与电脑？

### ✅ 支持全会议软件（系统级收音，不挑平台）
软件直接通过苹果原生 **CoreAudio Process Tap** 捕获系统输出音频，**不依赖网页 DOM 或会议插件**，因此所有能出声音的软件全部通吃：
- **海外会议**：Zoom（桌面客户端 & 网页版）、Google Meet、Microsoft Teams、Slack Huddle、Discord
- **国内会议**：腾讯会议、飞书会议、钉钉会议
- **音视频学习**：YouTube、播客、录屏回放、在线课程等任何桌面/网页声音

### 💻 系统与硬件要求
| 项目 | 要求 |
| :--- | :--- |
| **芯片** | **Apple Silicon（M1 / M2 / M3 / M4 / M5）**（不支持 Intel Mac） |
| **系统** | **macOS 14.2 及以上**（CoreAudio Process Tap 所需最低版本） |
| **依赖** | Xcode Command Line Tools（源码编译需 `swiftc`）、`uv` + `mlx-audio >= 0.6.10`、`ffmpeg` |
| **翻译 Key** | [DeepSeek 开放平台](https://platform.deepseek.com/) API Key（自带即可，按量计费极低） |

*(注：Windows 端暂不支持此 macOS 原生应用，Windows 推荐使用开源项目 `SakiRinn/LiveCaptions-Translator` 或 `fmadore/Live-translation`。)*

---

## 团队上手安装指南（首次约 3 分钟）

### 方式一：直接下载安装包（推荐，免装 Xcode 编译器）

1. 前往 [**GitHub Releases**](https://github.com/gengu312/deepseek-live-caption/releases/latest) 下载最新版 **`DeepSeek-Live-Caption-v*-arm64.dmg`**。
2. 双击 `.dmg`，将 **`DeepSeek 实时字幕.app`** 拖进右侧 **`Applications`** 文件夹。
3. 首次打开若 macOS 提示“无法验证开发者”（开源软件未购苹果开发者签名），在终端执行一次解除隔离属性即可：
   ```bash
   xattr -cr "/Applications/DeepSeek 实时字幕.app"
   ```
4. 安装本地语音运行时与轻量模型（仅 554 MB，只需执行一次）：
   ```bash
   brew install uv ffmpeg
   uv tool install mlx-audio
   # 老用户请执行一次升级以支持 Cohere Transcribe 2.0：
   # uv tool upgrade mlx-audio

   # 推荐：下载极速轻量档 Cohere 2.0 Nano（554 MB）
   uvx --from huggingface_hub hf download \
     mlx-community/cohere-transcribe-2.0-nano-8bit \
     --local-dir ~/.local/share/models/asr/cohere-transcribe-2.0-nano-8bit
   ```

### 方式二：从源码一键编译安装

```bash
# 1. 如未安装 Xcode 命令行工具（swiftc），先装一次
xcode-select --install 2>/dev/null || true

# 2. 安装 uv、ffmpeg 与最新 mlx-audio（>= 0.6.10）
brew install uv ffmpeg
uv tool install mlx-audio || uv tool upgrade mlx-audio

# 3. 克隆仓库并一键编译安装到「应用程序」
git clone https://github.com/gengu312/deepseek-live-caption.git
cd deepseek-live-caption
chmod +x build.sh
./build.sh
```

### 按需补充其他本地模型（可选）

```bash
# 可选 1：Cohere 2.0 全量 8-bit（2.4 GB，英文高精平衡）
uvx --from huggingface_hub hf download \
  mlx-community/cohere-transcribe-2.0-8bit \
  --local-dir ~/.local/share/models/asr/cohere-transcribe-2.0-8bit

# 可选 2：Qwen3-ASR 1.7B bf16（3.8 GB，中文口语/方言/术语热词主力，国内可加 HF_ENDPOINT=https://hf-mirror.com）
HF_ENDPOINT=https://hf-mirror.com uvx --from huggingface_hub hf download \
  mlx-community/Qwen3-ASR-1.7B-bf16 \
  --local-dir ~/.local/share/models/asr/Qwen3-ASR-1.7B-bf16
```

*(模型均存放于本机 `~/.local/share/models/asr/`，原始会议音频全程留在内存处理，绝不上传至任何语音云端。)*

---

## 首次配置教程（1 分钟搞定）

1. **打开软件**：
   ```bash
   open "/Applications/DeepSeek 实时字幕.app"
   ```
   等待状态栏绿灯提示 **`已就绪（本地 Cohere 2.0 Nano，加载 ~0.2s）`**。

2. **填入 DeepSeek API Key 与行业术语词表**：
   - 点击右上角 **「⚙ 设置」**。
   - **DeepSeek API Key**：去 [DeepSeek 开放平台](https://platform.deepseek.com/) 新建一把**专属 Key** 粘贴进去（⚠️ **切勿将个人 Key 截图发群或写进公开文件**）。
   - **本地语音识别模型（ASR）**：按会议语言在 `Cohere 2.0 Nano` / `Cohere 2.0 (2B)` / `Qwen3-ASR 1.7B` 间自由切换（状态栏右侧也可一键热切换）。
   - **口水词自动清理**：Cohere 2.0 系列默认开启 `clean` 模式，自动剔除 `um / uh / you know` 等口语卡顿。
   - **翻译模型**：默认 **`deepseek-flash`**（速度最快、约 ¥0.2~0.3/小时，强烈推荐实时字幕用）；需要更高书面准确度可切 **`deepseek-v4-pro`**。
   - **专有名词 / 行业术语词表**：用逗号分隔填上本次会议会高频出现的公司名、人名、系统名、行业缩写（例如 `ERP, MES, BOM, PO, Sourcing`）。翻译阶段始终生效；选用 `Qwen3-ASR 1.7B` 时还会同步注入声学层 `hotwords`。
   - 点击 **「保存设置」**。配置文件仅保存在本机 `~/.config/deepseek-live-caption/config.json`（权限 `600`，仅当前用户可读）。

3. **点「测试一句」验通全链路**：
   - 点击右上角 **「测试一句」**，软件会自动生成一段模拟会议语音并走完「本地 GPU 识别 → DeepSeek 翻译 → 界面出双语字幕 → 逐字稿落盘」完整流程，同时展示 `ASR xxms · DeepSeek xxms` 实时耗时。

4. **首次授权系统录音权限**：
   - 点击左上角绿色 **「▶ 开始监听」**。
   - macOS 会弹出一次 **「系统音频录制」权限请求**，点击 **「允许」**。
   - 如果此前手滑点了拒绝：打开 **系统设置 → 隐私与安全性 → 录屏与系统录音**，在下方「仅系统音频录制」区域勾选 **`DeepSeek 实时字幕`**，然后 `⌘Q` 彻底退出软件并重新打开即可。

---

## 开会实战使用说明

### 界面按钮一览

| 控件 | 作用 | 开会推荐设置 |
| :--- | :--- | :--- |
| **`▶ 开始监听` / `⏹ 停止监听`** | 一键启停系统收音与实时翻译 | 进会前点击开始，散会点停止（会自动把最后半句收尾落盘） |
| **音源选择** | `仅系统声音` / `系统 + 麦克风` | **只听对方发言**：选 `仅系统声音`（最干净）；**戴耳机且也要记录自己发言**：选 `系统 + 麦克风` |
| **翻译方向** | `英 → 中` / `自动 → 中` / `中 → 英` | 全英文外宾会议选 **`英 → 中`**；中英混杂会议选 **`自动 → 中`**；中文发言选 **`中 → 英`**（推荐切 `Qwen3-ASR 1.7B`） |
| **状态栏 ASR 模型下拉** | 一键热切换本地语音识别引擎 | `✓` 表示本机已安装可秒切；`↓` 表示首次切换将自动联网下载 |
| **`🛡 投屏隐身：开`** | 控制窗口是否对共享屏幕/录屏软件隐藏 | **强烈建议保持开启**：共享整个屏幕演示产品时，对方完全看不到这个悬浮窗 |
| **`原文：开`** | 译文下方是否显示原文 | 建议开启，遇到专有名词或口音词时可一眼核对原文 |
| **`◐ 跟随` / `🌙 深色` / `☀ 浅色`** | 一键切换深浅色外观（支持跟随 macOS 系统自动切换） | 按个人习惯与会议室光线自由切换，标题栏与字幕卡片同步变色 |
| **`A-` / `A+`** | 调整中文字号（16px ~ 42px） | 按屏幕分辨率调到顺眼大小；窗口边缘可自由拖拽缩放 |
| **`音量` 指示条** | 实时显示当前捕获到的声音电平 | **排障第一眼看这里**：对方说话时绿条跳动即代表系统收音正常 |
| **`📄 逐字稿`** | 在访达中一键定位当前会议 Markdown 逐字稿 | 每次打开软件会自动在 `~/Documents/MeetingTranscripts/` 创建带时间戳的双语 `.md` 文件，每句实时写入不丢失 |
| **`清屏`** | 清空界面显示卡片 | 仅清界面，**不会删除**已保存的 Markdown 逐字稿文件 |

---

## 常见问题排查（FAQ）

1. **切换到 Cohere 2.0 提示加载失败？**
   - 请在终端执行 `uv tool upgrade mlx-audio`，确认版本 **`>= 0.6.10`**（内置 `cohere_asr_v2` 引擎）。
2. **点了「开始监听」但「音量」条完全不动？**
   - 检查是否已在 **系统设置 → 隐私与安全性 → 录屏与系统录音** 允许 `DeepSeek 实时字幕` 的系统录音权限；授权后需 **`⌘Q` 重启 App** 才生效。
3. **顶部提示 DeepSeek `401` / `402` / `429`？**
   - `401`：API Key 填错或已吊销，点「⚙ 设置」更新即可；
   - `402`：DeepSeek 账户余额不足，去开放平台充值；
   - `429`：短时间并发限流，稍等几秒会自动恢复。
4. **如何更新到最新版本？**
   ```bash
   cd deepseek-live-caption
   git pull
   ./build.sh
   ```
   更新不会覆盖你本机 `~/.config/deepseek-live-caption/config.json` 里的 Key 和术语表。

---

## 工作原理与可选环境变量

```text
Zoom / Meet / 系统声音 (+ 可选麦克风)
        │  CoreAudio Process Tap (原生 Swift，16kHz Mono PCM16)
        ▼
  智能端点切句 VAD（停顿 0.7s 或最长 6.5s 自动切分）
        │  内存直传 float32 波形（零磁盘临时文件）
        ▼
  本机 GPU 语音识别（mlx-audio · Cohere 2.0 Nano / 2.0 / Qwen3-ASR 1.7B）
        │  纯文本 + 自定义术语词表 + 最近 3 句上下文
        ▼
  DeepSeek API（deepseek-flash / deepseek-v4-pro）
        ├──▶ 透明置顶悬浮双语字幕（支持投屏隐身 + 耗时显示）
        └──▶ ~/Documents/MeetingTranscripts/*.md（实时落盘）
```

- `ASR_MODEL_PATH`：强制指定自定义本地 ASR 模型目录或 HuggingFace 仓库 ID（优先级高于界面选择）。
- `DEEPSEEK_CAPTION_PYTHON`：自定义运行 `worker.py` 的 Python 路径（默认自动检测 `~/.local/share/uv/tools/mlx-audio/bin/python`）。
- `INSTALL_DIR`：自定义 `./build.sh` 安装路径（默认 `/Applications`）。

## 隐私与安全

- API Key 与个人术语表仅存于 `~/.config/deepseek-live-caption/config.json`（`0600` 权限），不入库、不上传。
- 仅识别后的纯文本发送至 DeepSeek API；原始会议音频全程留在本地内存处理、不上传。
- 外部/跨国会议留存逐字稿时，请遵守所在地区及对方企业的隐私合规与告知规范。

## License

[MIT](LICENSE)
