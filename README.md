# DeepSeek 实时同传字幕 (`deepseek-live-caption`)

一款面向 **Apple Silicon macOS (14.2+)** 的轻量原生双语会议实时字幕与逐字稿桌面应用：**本地 GPU 语音识别（`mlx-audio` + `Qwen3-ASR-1.7B`）+ DeepSeek 极速翻译（`deepseek-flash` / `deepseek-v4-pro`）**。

完全独立运行，不依赖任何第三方会议机器人（No-Bot），不依赖 BlackHole 虚拟声卡，也不依赖其它字幕软件；支持 **Zoom、Google Meet、Teams、腾讯会议** 以及任何播放音频的桌面应用或网页。

## 核心特性

- **原生系统音频捕获（免虚拟声卡）**：基于 macOS 14.2+ CoreAudio Process Tap 直接捕获系统输出音频，支持「仅系统声音」和「系统声音 + 麦克风」双模式。
- **投屏隐身（默认开启）**：基于 `NSWindow.sharingType = .none`，在 Zoom / Google Meet 共享屏幕时对方完全看不到你的字幕悬浮窗，避免穿帮。
- **本地 GPU 识音 + DeepSeek 极速翻译**：
  - 原始会议音频全程留在本机由 `Qwen3-ASR-1.7B`（MLX GPU）识别，不上传音频文件；
  - 仅将识别后的文本携带最近 3 句上下文与自定义行业术语词表发往 DeepSeek API，低延迟（~0.5s）、超低成本（`deepseek-flash` 约 ¥0.2~0.3/小时）。
- **实时双语 Markdown 逐字稿**：每翻译完一句即时落盘至 `~/Documents/MeetingTranscripts/YYYY-MM-DD_HH-MM-SS_会议逐字稿.md`，会后可直接用于整理纪要。
- **全中文悬浮交互界面**：支持置顶跨桌面显示、英→中 / 自动→中 / 中→英切换、双语/纯译文切换、字号调节、音量监控与一键端到端模拟测试。

## 架构概览

```text
Zoom / Meet / 系统声音 (+ 可选麦克风)
        │  CoreAudio Process Tap (原生 Swift，16kHz Mono PCM16)
        ▼
  智能端点切句 VAD（停顿 0.7s 或最长 6.5s 自动切分）
        │
        ▼
  本机 GPU 语音识别（mlx-audio · Qwen3-ASR-1.7B-bf16）
        │  纯文本 + 术语词表 + 最近 3 句上下文
        ▼
  DeepSeek API（deepseek-flash / deepseek-v4-pro）
        ├──▶ 透明置顶悬浮双语字幕（支持投屏隐身）
        └──▶ ~/Documents/MeetingTranscripts/*.md（实时落盘）
```

## 环境要求

- **硬件与系统**：Apple Silicon Mac（M1/M2/M3/M4/M5），macOS 14.2 及以上
- **编译工具**：Xcode Command Line Tools（提供 `swiftc`）
- **音频工具**：`ffmpeg`（仅用于「测试一句」功能，可用 `brew install ffmpeg` 安装）
- **本地 ASR 运行时**：[`mlx-audio`](https://github.com/Blaizzy/mlx-audio)（推荐使用 `uv tool install mlx-audio` 安装）
- **DeepSeek API Key**：在 [DeepSeek 开放平台](https://platform.deepseek.com/) 申请

## 快速构建与安装

```bash
# 1. 安装本地 MLX 语音运行时（若尚未安装）
uv tool install mlx-audio
brew install ffmpeg

# 2. 克隆仓库并一键编译安装到 /Applications/DeepSeek 实时字幕.app
git clone https://github.com/gengu312/deepseek-live-caption.git
cd deepseek-live-caption
chmod +x build.sh
./build.sh

# 3. 启动应用
open "/Applications/DeepSeek 实时字幕.app"
```

### 首次使用配置

1. 打开软件后点击右上角 **「⚙ 设置」**，填入你的 **DeepSeek API Key**、选择模型（推荐 `deepseek-flash`）并按需填写专有名词/术语词表（逗号分隔），点击保存。
   - 配置仅保存在本机 `~/.config/deepseek-live-caption/config.json`（权限 `0600`），不会写入仓库。
2. 点击 **「测试一句」** 验证本地语音识别与 DeepSeek 翻译全链路。
3. 点击左上角绿色 **「▶ 开始监听」**，首次使用 macOS 会弹出「系统音频录制」权限请求，点击允许即可实时出字幕。

## 可选环境变量

- `ASR_MODEL_PATH`：指定本地预下载的 ASR 模型目录（默认优先读取 `~/.local/share/models/asr/Qwen3-ASR-1.7B-bf16`，若不存在则自动从 HuggingFace 加载 `mlx-community/Qwen3-ASR-1.7B-bf16`）。
- `DEEPSEEK_CAPTION_PYTHON`：指定运行 `worker.py` 的 Python 可执行文件路径（默认自动检测 `~/.local/share/uv/tools/mlx-audio/bin/python`）。
- `INSTALL_DIR`：构建脚本安装目录（默认 `/Applications`）。

## 隐私与安全

- API Key 与个人术语表保存在 `~/.config/deepseek-live-caption/config.json`（`0600` 权限），严禁提交到任何代码仓库。
- 仅识别后的文本发送至 DeepSeek API；原始会议音频不会上传。
- 跨国/外部会议如涉及录屏或逐字稿留存，请遵守所在地区及对方企业的合规与告知要求。

## License

[MIT](LICENSE)
