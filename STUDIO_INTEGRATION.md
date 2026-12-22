# OpenScreen Studio 桌面一体版 (V4.0)

本仓库 Fork 自 [getopenscreen/openscreen](https://github.com/getopenscreen/openscreen)（v2.5.0，MIT），采用**低侵入嵌入架构**将原 `openscreen-studio` 配音/字幕工作台整合进同一桌面 App 中：

- **第一步：录屏**（OpenScreen 原生 ScreenCaptureKit / WGC）
- **第二步：运镜与裁剪**（Zoom、裁剪、光标动效、转写）
- **第三步：AI 配音与字幕**（编辑器右上角点 **「AI 配音」**，或 MP4 导出完成弹窗点 **「进入 AI 配音与字幕」**，自动带入当前视频与内存工程快照，100% 精准卡点）

## 首批打包范围

- **macOS Apple Silicon (`arm64`) `.dmg`**（要求 macOS 13.0+）
- **Windows `x64` `.exe`**（NSIS 安装包 + `.blockmap` 差异更新）

内置精简运行时位于 `studio_runtime/`（与上游 `crates/thirdparty/` LGPL FFmpeg 完全隔离）：
- CPython 3.12 (`astral-sh/python-build-standalone`) + `edge-tts` + `pypinyin` + `Pillow`
- 独立静态版 `ffmpeg` + `ffprobe`（含 `libass` 与 `libx264`，用于 96px/64px 独立字幕槽与双语 ASS 压制）

> **关于 F5-TTS 专属克隆音色**：完整 PyTorch + 模型体积超过 2.5 GB，默认不打进基础安装包。普通同事开箱即用内置中英文 Edge-TTS 音色；有本地克隆需求的用户可在 `<userData>/studio/.venv_tts` 或 `~/.openscreen-studio/.venv_tts` 安装 `studio/requirements-voice.txt`（或设置环境变量 `OPENSCREEN_STUDIO_VOICE_PYTHON`），工作台会自动识别启用。

## 本地开发与调试 (macOS arm64)

```bash
# 1. 准备依赖与独立运行时
npm ci
node scripts/prepare-studio-runtime.mjs --platform darwin-arm64

# 2. 启动桌面一体版开发模式
npm run dev
```

独立运行 `studio/` 后端自检：

```bash
studio_runtime/python/bin/python3 studio/studio.py --port 8765 --ffmpeg-dir studio_runtime/bin
```

## 改动隔离原则与上游同步

为了方便后续频繁跟进上游 `getopenscreen/openscreen` 更新，所有业务改动尽量隔离在独立目录和文件内：

- **新增独立模块**：
  - `studio/`（Python 后端与工作台界面，只读打包；用户数据写入 `<userData>/studio/`）
  - `electron/studioSidecar.ts`（Sidecar 进程生命周期、端口管理、工程快照交接）
  - `src/components/studio/StudioOverlay.tsx` + `.module.css`（无缝内嵌工作台层）
  - `scripts/prepare-studio-runtime.mjs`（运行时构建脚本）
  - `.github/workflows/build-studio-app.yml`（macOS arm64 + Windows x64 打包发布流水线）
- **上游最小挂载点**：
  - `electron/main.ts`（注册 IPC + 退出清理）
  - `electron/preload.ts` + `electron/electron-env.d.ts`（暴露 `window.electronAPI.studio`）
  - `src/components/ai-edition/v4/EditorTopBar.tsx` + `.module.css`（右上角 **AI 配音** 按钮）
  - `src/components/ai-edition/ExportDialog.tsx`（MP4 导出完成后的 **进入 AI 配音与字幕** 按钮）
  - `src/components/ai-edition/NewEditorShell.tsx`（挂载 `<StudioOverlay />`）
  - `electron-builder.json5`（打包 `studio/`、`studio_runtime/`，仅打 `mac arm64` 与 `win x64`）

同步上游新版本：

```bash
git fetch upstream
git merge upstream/main
```

## 发布安装包

推送 `v*` 标签（例如 `v4.0.0`）或在 GitHub Actions 手动触发 **Build OpenScreen Studio App**，会自动产出：
- `OpenScreen-Studio-macOS-Apple-Silicon-<version>.dmg` + `OpenScreen-Studio-Mac-arm64-<version>.zip`
- `OpenScreen Studio Setup <version>-x64.exe` + `.blockmap` + `latest.yml`
