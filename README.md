# Dy Studio (`dy-studio`) · DyClean 2.0

Windows x64 便携式 Agent Skill，用于将英文短视频制作成中文解说短片：支持 **DyClean 2.0 去硬字幕**、**Demucs 人声/背景分离**、**Whisper 英文转写**、**中文改稿**、**IndexTTS-2.5 音色克隆配音**、**抖音短句字幕烧录**、**视觉质检** 与 **断点续作**。

本地零 GPU 依赖（自动按 SHA-256 准备独立 Python 与媒体工具），云端通过 WSL 调用 Google Colab T4，且所有运行环境、凭据与项目数据均保存在技能目录之外。

---

## 核心流程与命令矩阵

所有操作均通过根目录入口 `.\dy.cmd` 执行：

| 阶段 | 命令 | 说明 |
| :--- | :--- | :--- |
| 环境检查 | `.\dy.cmd doctor` / `.\dy.cmd setup` | 首次准备独立 Python 3.12.10、FFmpeg/ffprobe、NumPy、OpenCV（均校验 SHA-256） |
| 离线自测 | `.\dy.cmd selftest` | 使用合成素材跑全链路离线回归测试，不联网、不申请 GPU |
| 云端准备 | `.\dy.cmd setup-cloud` / `.\dy.cmd sessions` | 在 WSL `x86_64` 普通用户中安装 `google-colab-cli==0.8.1`，首次认证由本人在终端完成 |
| 导入素材 | `.\dy.cmd import --file "<原片绝对路径>"` | 创建项目并返回 `<ID>`（支持 `.mp4/.mov/.avi/.webm/.mkv/.m4v`） |
| 去字幕与转写 | `.\dy.cmd clean <ID> --with-asr --reuse` | 默认走 DyClean 2.0 `direct` + `smart`（Big LaMa 局部修复 + Demucs + Whisper `small.en`） |
| 单独转写 | `.\dy.cmd transcribe <ID>` | 复用已有英文人声或原片音轨单独跑 Whisper 转写 |
| 抽帧核对 | `.\dy.cmd frames <ID>` | 生成 `frames.jpg` 供改稿核对画面 |
| 写入分镜 | `.\dy.cmd script <ID> --file "<分镜JSON>"` | 导入 UTF-8 分镜数组（`start`/`end`/`text`/`emo`/`emo_alpha`） |
| 试听 / 配音 | `.\dy.cmd preview <ID>` / `.\dy.cmd dub <ID> --voice "<参考音>" --rate 0.92` | 在 Colab T4 运行 IndexTTS-2.5，仅上传参考音与分镜，回传校验并解包 |
| 本地返修 | `.\dy.cmd refine <ID> --clean-mode quality [--activate]` | 生成候选底片；未加 `--activate` 不会覆盖交付目录，确认后可执行 `.\dy.cmd activate <ID>` |
| 渲染交付 | `.\dy.cmd render <ID> --y 0.70 [--accept-review]` | 本地混音、烧录短句 ASS 字幕、解码校验并交付至 `Desktop/tests/DyStudio_<片名>` |
| 查询与释放 | `.\dy.cmd list` / `.\dy.cmd status <ID>` / `.\dy.cmd stop dy<任务号>` | 查看项目与检查点；仅停止指定任务号 |
| 批量处理 | `.\dy.cmd batch-new` / `batch-clean` / `batch-dub` / `batch-render` / `batch-status` / `batch-list` | 两阶段单会话复用 T4（>3 分钟长片自动切分 2 条/会话，共享音色去重上传，Phase 1 后停下复核改稿） |

详细参数、回退模式与环境恢复说明见 [references/quality.md](./references/quality.md) 与 [references/setup.md](./references/setup.md)，技能指令入口见 [SKILL.md](./SKILL.md)。

---

## 目录结构

```text
dy-studio/
├── dy.cmd                         # Windows 入口（自动准备独立 Python 3.12.10）
├── SKILL.md                       # Agent Skill 主指令
├── agents/
│   └── openai.yaml                # Codex 技能界面元数据
├── references/
│   ├── setup.md                   # 首次安装、迁移、WSL 与 Colab 说明
│   └── quality.md                 # DyClean 2.0 原理、质量边界、返修与合成说明
└── scripts/
    ├── bootstrap.ps1              # 独立 Python 下载与 SHA-256 校验脚本
    ├── start.py                   # 隔离启动入口
    ├── portable.py                # 本地依赖准备、WSL/Colab CLI 调度与命令路由
    ├── studio.py                  # 项目目录与 SQLite 索引管理
    ├── dy.py                      # 状态机、检查点、分片传输、释放复核、渲染与交付
    ├── batch.py                   # 批量两阶段流水线（时长智能切分、单会话复用、共享音色去重）
    ├── defaults.json              # 默认参数（字幕字体/字号/位置/高亮、混音 dB、CRF）
    ├── dependencies.json          # 固定版本依赖与 SHA-256 清单
    ├── selftest.py                # 离线集成与回归测试
    ├── cloud/
    │   ├── fast_build.py          # DyClean 2.0 云端单单元打包与代码指纹
    │   ├── fast_job.py            # Colab 端并行准备、LaMa、Demucs 与 Whisper
    │   ├── agent.py               # 旧版 VSR 流程构建器（--pipeline vsr 回退）
    │   ├── rclone_cache.py        # 可选 rclone 缓存辅助
    │   ├── Index.template.ipynb   # IndexTTS-2.5 云端模板
    │   └── VSR.template.ipynb     # 旧版 VSR 云端模板
    └── engines/
        ├── dyclean.py             # 字幕样式检测、字形遮罩、邻帧投票与启发式质检
        ├── direct.py              # Big LaMa 局部裁剪批处理与遮罩外零修改校验
        ├── delivery.py            # HTML 质检报告与异常片段对比视频生成
        ├── dy_ass.py              # 抖音竖屏短句 ASS 字幕生成（支持字体/字号/高亮配置）
        └── colab_guard.py         # 旧版 VSR 路径保护注入
```

---

## 安装方式

将整个 `dy-studio` 目录复制到支持本地 Skill 的 Agent 技能目录（确保仅有一层 `dy-studio/SKILL.md`），重启或新开会话即可发现：

- **Codex**：`%USERPROFILE%\.codex\skills\dy-studio`
- **Antigravity**：`%USERPROFILE%\.gemini\config\skills\dy-studio`（也可与 Codex 目录建立目录符号链接共享同一份副本）

---

## 运行环境与数据隔离

- **本地要求**：Windows 10/11 x64，自带 PowerShell 5.1、`curl.exe` 与可用网络；无需预装 Python、pip 或 FFmpeg。
- **云端要求**：Windows WSL（`x86_64` 普通用户）+ Google Colab 账号与 T4 配额；默认不上传 Drive / rclone 凭据。
- **数据外置**：运行环境、下载缓存与项目数据默认存放在 `%LOCALAPPDATA%\DyStudio`（可通过环境变量 `DY_STUDIO_HOME` / `DY_STUDIO_DATA` / `DY_WSL_DISTRO` 或外部 `settings.json` 覆写）。本机自动授权配置 `colab-auto.json` 同样位于技能目录外，不会随仓库分发。
- **字幕适用范围**：DyClean 2.0 建议输入 **SDR、恒帧率（CFR）、无旋转标记、偶数宽高、居中单行亮字深描边** 视频；样式不明确时会保留原画并标记 `NEEDS_REVIEW`。

---

## 离线测试

```powershell
.\dy.cmd selftest
```

覆盖 DyClean 2.0 `direct` 局部修复与零越界校验、非 `.mp4`（`.mov`）分片上传与远端重组、`stop` 失败重试与 `sessions` 只读复核、未激活 `refine` 交付隔离、质检门禁、字幕配置透传及 `clean --reuse` 复用逻辑。
