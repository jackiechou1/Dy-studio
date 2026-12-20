# 首次使用与迁移

复制整个 dy-studio 至 Windows x64 电脑的 %USERPROFILE%\.codex\skills\ 下，确保只有一层 dy-studio\SKILL.md，重新打开支持本地技能的 Agent。只分享技能文件夹，不分享本机数据目录。请从可信来源获取包；若下载标记导致脚本被拦截，核验来源后在 ZIP 属性中解除锁定并重新解压，遵循组织策略。

## 本地

Windows 10/11 x64，需自带 PowerShell 5.1、curl.exe 和网络；无需预装 Python、pip、FFmpeg。执行 .\dy.cmd doctor 会自动准备 Python，再运行 .\dy.cmd setup 准备 FFmpeg/ffprobe、NumPy 和 OpenCV。全套约 154 MB 下载，使用 python.org 和 PyPI 文件源，固定版本和 SHA256 见 scripts/dependencies.json。校验失败时检查网络代理和缓存；不要跳过校验。Windows N 版或精简系统若有 DLL 缺失，检查媒体功能和微软 VC++ 2015–2022 x64 运行库。中文烧录需可用的中文字体。.\dy.cmd selftest 使用合成素材离线验收，首次可能准备依赖。

- %LOCALAPPDATA%\DyStudio 默认存放 runtime、downloads、data；可在启动前用 DY_STUDIO_HOME 指向可写的本地绝对路径。data 下为 workspace、database 和 exports，备份工程时优先备份 workspace。
- 可在本机该根目录 settings.json 写 {"data":"D:/VideoJobs","distro":"Ubuntu"}，字段均可省略。data 指向包含 workspace 的上级目录。环境变量 DY_STUDIO_DATA 和 DY_WSL_DISTRO 优先。旧工程只需指定数据根，不依赖旧代码。避免同时运行多个写入同一工程的任务。
- 首次准备后本地导入、抽帧、返修和合成不要求云登录。整片制作需要网络、用户视频、参考音、可用的 Google Colab 账号与计算配额。

## 云端

DyClean 2.0 默认本地检查点复用（clean --reuse），不自动上传 Drive 凭据。direct 使用既有 PyTorch、按需准备 Demucs/Whisper，预取固定 SHA-256 的 Big LaMa 模型，不创建旧 VSR 环境。明确授权 --cache-mode rclone 后，direct 仅在指定远端 dyclean-v2/ 缓存该公共模型，命中后仍校验；缓存缺失则从上游获取。旧 VSR 和 IndexTTS 仍走各自的缓存逻辑。缓存不包含原视频与用户音频。模型源：https://github.com/Sanster/models/releases/tag/add_big_lama 。模型与各依赖许可须按实际使用场景自行核查。

Google Colab CLI 官方支持 Linux/macOS。Windows 使用 WSL，不需要本地独显。若未安装，经用户本人确认，在管理员终端运行 wsl --install -d Ubuntu，按系统提示重启并首次打开 Ubuntu 建立普通 Linux 用户。需要 python3、可访问 Windows 数据盘、联网和虚拟化支持。多个发行版先用 wsl -l -q 查看，选择正确的一项并保存到设置。不要把其他账号的 WSL 磁盘、登录凭据或项目打入技能。

运行 .\dy.cmd setup-cloud。会优先检测该发行版用户已有的 colab，否则在 WSL x86_64 普通用户的 ~/.local/share/dy-studio 下借助固定版本 uv 安装 google-colab-cli 0.8.1。首次认证由本人在终端运行 .\dy.cmd sessions 并遵循 CLI 提示。不要复制 OAuth 信息到聊天。T4 额度和可用性取决于账号；超时不是费用上限。检查作业 release.json，本机启用自动申请时仅在上传失败且释放成功后自动重申请一次，其他失败不自动重跑。

默认直传。只有明确需要并同意传输 rclone 配置时，才加 --cache-mode rclone --rclone-remote gdrive:ColabCache。先由用户在本机配置远端，用 --rclone-conf 指向专用最小权限配置或设置 DY_RCLONE_CONF。整个指定配置将临时上传到 VM，勿使用含其他账号的配置。默认不需要 Drive、rclone 或本地模型。

官方说明：https://github.com/googlecolab/google-colab-cli · https://learn.microsoft.com/windows/wsl/install
