"""Headless rclone Google Drive cache helpers for Dy Studio Colab jobs."""
import os
import re
from pathlib import Path

REMOTE_CONF_PATH = '/content/rclone.conf'
DEFAULT_REMOTE = 'gdrive:ColabCache'


def validate_remote(remote: str) -> str:
    remote = (remote or '').strip().rstrip('/')
    if not remote or ':' not in remote or not re.fullmatch(r'[A-Za-z0-9_.\-/:]+', remote):
        raise ValueError(f'Invalid rclone remote: {remote!r} (expected e.g. gdrive:ColabCache)')
    return remote


def resolve_rclone_conf(conf_arg: Path | str | None = None, required: bool = True) -> Path | None:
    candidates: list[Path] = []
    if conf_arg:
        candidates.append(Path(conf_arg))
    env_conf = os.environ.get('DY_RCLONE_CONF')
    if env_conf:
        candidates.append(Path(env_conf))
    home = Path.home()
    candidates.append(home / '.config' / 'rclone' / 'rclone.conf')
    appdata = os.environ.get('APPDATA')
    if appdata:
        candidates.append(Path(appdata) / 'rclone' / 'rclone.conf')

    for c in candidates:
        if c.is_file():
            return c.resolve()

    if required:
        raise FileNotFoundError(
            '未找到 rclone.conf。请先自行完成 Google Drive 授权（例如运行 `rclone config` 创建 remote `gdrive`），'
            '或通过 `--rclone-conf` / 环境变量 `DY_RCLONE_CONF` 指定配置文件路径。'
        )
    return None


def _rclone_helpers_code(remote: str) -> str:
    remote = validate_remote(remote)
    return f"""
# === Headless rclone Drive Cache ===
import shutil as _shutil, subprocess as _sp, os as _os
_RCLONE_CONF = {REMOTE_CONF_PATH!r}
_RCLONE_REMOTE = {remote!r}
_RCLONE_READY = False
def _ensure_rclone():
    global _RCLONE_READY
    if not _os.path.exists(_RCLONE_CONF):
        raise FileNotFoundError('Missing uploaded /content/rclone.conf for rclone cache mode')
    if not _shutil.which('rclone'):
        print('=== Installing rclone ===')
        r = _sp.run('curl -fsSL https://rclone.org/install.sh | bash', shell=True)
        if r.returncode != 0:
            _sp.run('apt-get update -qq && apt-get install -y -qq rclone', shell=True, check=True)
    _RCLONE_READY = True

def _rclone_pull_file(rel_name, local_path):
    _ensure_rclone()
    src = f'{{_RCLONE_REMOTE}}/{{rel_name}}'
    print(f'=== rclone pull: {{src}} -> {{local_path}} ===')
    r = _sp.run([
        'rclone', 'copyto', src, local_path,
        '--config', _RCLONE_CONF,
        '--transfers', '4', '--checkers', '8', '--retries', '3',
    ])
    return r.returncode == 0 and _os.path.exists(local_path) and _os.path.getsize(local_path) > 0

def _rclone_push_file(local_path, rel_name):
    _ensure_rclone()
    dst = f'{{_RCLONE_REMOTE}}/{{rel_name}}'
    print(f'=== rclone push: {{local_path}} -> {{dst}} ===')
    _sp.run([
        'rclone', 'copyto', local_path, dst,
        '--config', _RCLONE_CONF,
        '--transfers', '4', '--checkers', '8', '--retries', '3',
    ], check=True)

def _rclone_pull_dir(rel_dir, local_dir):
    _ensure_rclone()
    _os.makedirs(local_dir, exist_ok=True)
    src = f'{{_RCLONE_REMOTE}}/{{rel_dir}}'
    print(f'=== rclone pull dir: {{src}} -> {{local_dir}} ===')
    r = _sp.run([
        'rclone', 'copy', src, local_dir,
        '--config', _RCLONE_CONF,
        '--transfers', '8', '--checkers', '16', '--retries', '3',
    ])
    return r.returncode == 0

def _rclone_push_dir(local_dir, rel_dir):
    _ensure_rclone()
    dst = f'{{_RCLONE_REMOTE}}/{{rel_dir}}'
    print(f'=== rclone push dir: {{local_dir}} -> {{dst}} ===')
    _sp.run([
        'rclone', 'copy', local_dir, dst,
        '--config', _RCLONE_CONF,
        '--transfers', '8', '--checkers', '16', '--retries', '3',
    ], check=True)

def _cleanup_rclone_conf():
    if _os.path.exists(_RCLONE_CONF):
        _os.remove(_RCLONE_CONF)
        print('✅ 已清理临时 /content/rclone.conf')
"""


def patch_vsr_setup(setup: str, remote: str) -> str:
    """Replace interactive drive.mount cache in VSR setup cell with headless rclone."""
    remote = validate_remote(remote)
    if 'USE_DRIVE_ENV_CACHE = False' not in setup:
        raise ValueError('Expected USE_DRIVE_ENV_CACHE = False before applying rclone patch')
    marker_pull = "if USE_DRIVE_ENV_CACHE and not FORCE_REBUILD_CACHE and os.path.exists(cache_archive) and not os.path.exists(VSR_PY):"
    if marker_pull not in setup:
        raise ValueError('VSR template cache pull marker not found')

    # Inject rclone helpers right after imports / cache_archive definition
    setup = setup.replace(
        "cache_archive = f'{CACHE_DIR}/vsr_env_gpu_{py_tag}.tar.zst'",
        "cache_archive = f'/content/vsr_env_gpu_{py_tag}.tar.zst'\n"
        "cache_rel = f'vsr_env_gpu_{py_tag}.tar.zst'\n"
        + _rclone_helpers_code(remote),
        1,
    )

    old_mount_block = (
        "if USE_DRIVE_ENV_CACHE:\n"
        "    from google.colab import drive\n"
        "    if not os.path.exists('/content/drive/MyDrive'):\n"
        "        drive.mount('/content/drive')\n"
        "    os.makedirs(CACHE_DIR, exist_ok=True)"
    )
    if old_mount_block not in setup:
        raise ValueError('VSR template mount block changed')
    setup = setup.replace(old_mount_block, "# interactive drive.mount disabled (using rclone)", 1)

    old_pull_block = (
        "restored = False\n"
        "if USE_DRIVE_ENV_CACHE and not FORCE_REBUILD_CACHE and os.path.exists(cache_archive) and not os.path.exists(VSR_PY):\n"
        "    print('\\n=== 2/3 命中 Google Drive GPU 环境缓存，正在极速解压到 Colab 本地 SSD... ===')\n"
        "    subprocess.run([\n"
        "        'tar', '--use-compress-program=zstd -d -T0', '-xf', cache_archive, '-C', '/'\n"
        "    ], check=True)\n"
        "    restored = os.path.exists(VSR_PY) and os.path.exists(f'{REPO_DIR}/backend/main.py')\n"
        "    patch_ocr_gpu(REPO_DIR)\n"
        "    subprocess.run([VSR_PY, '-m', 'pip', 'uninstall', '-y', '-q', 'nvidia-nccl-cu12'], check=False)\n"
        "    print(f'✅ 缓存恢复成功！已跳过 git clone 与全部 pip 安装（耗时 {time.time() - t0:.1f}s）')"
    )
    new_pull_block = (
        "restored = False\n"
        "if not FORCE_REBUILD_CACHE and not os.path.exists(VSR_PY):\n"
        "    if _rclone_pull_file(cache_rel, cache_archive):\n"
        "        print('\\n=== 2/3 命中 rclone Drive GPU 环境缓存，正在解压到 Colab 本地 SSD... ===')\n"
        "        subprocess.run([\n"
        "            'tar', '--use-compress-program=zstd -d -T0', '-xf', cache_archive, '-C', '/'\n"
        "        ], check=True)\n"
        "        os.remove(cache_archive)\n"
        "        restored = os.path.exists(VSR_PY) and os.path.exists(f'{REPO_DIR}/backend/main.py')\n"
        "        patch_ocr_gpu(REPO_DIR)\n"
        "        subprocess.run([VSR_PY, '-m', 'pip', 'uninstall', '-y', '-q', 'nvidia-nccl-cu12'], check=False)\n"
        "        print(f'✅ rclone 缓存恢复成功！（耗时 {time.time() - t0:.1f}s）')\n"
        "    else:\n"
        "        print('ℹ️ 远端未发现 VSR 环境缓存包，将首次构建并回传到 Drive')"
    )
    if old_pull_block not in setup:
        raise ValueError('VSR template pull block changed')
    setup = setup.replace(old_pull_block, new_pull_block, 1)

    old_push_block = (
        "        if USE_DRIVE_ENV_CACHE:\n"
        "            print(f'\\n=== 正在打包 GPU 环境缓存到 Google Drive（后续重连 ~25 秒秒开）：{cache_archive} ===')\n"
        "            tmp_pkg = f'/content/vsr_env_gpu_{py_tag}.tar.zst'\n"
        "            subprocess.run([\n"
        "                'tar', '--use-compress-program=zstd -3 -T0', '-cf', tmp_pkg,\n"
        "                '--exclude=*/__pycache__', '--exclude=*.pyc',\n"
        "                REPO_DIR, VENV_DIR\n"
        "            ], check=True)\n"
        "            subprocess.run(['mv', '-f', tmp_pkg, cache_archive], check=True)\n"
        "            gb = os.path.getsize(cache_archive) / (1024**3)\n"
        "            print(f'✅ GPU 缓存包已保存到 Google Drive（{gb:.2f} GB），下次重连新卡自动秒恢复！')"
    )
    new_push_block = (
        "        print(f'\\n=== 正在打包 GPU 环境缓存并通过 rclone 回传：{cache_rel} ===')\n"
        "        subprocess.run([\n"
        "            'tar', '--use-compress-program=zstd -3 -T0', '-cf', cache_archive,\n"
        "            '--exclude=*/__pycache__', '--exclude=*.pyc',\n"
        "            REPO_DIR, VENV_DIR\n"
        "        ], check=True)\n"
        "        gb = os.path.getsize(cache_archive) / (1024**3)\n"
        "        _rclone_push_file(cache_archive, cache_rel)\n"
        "        os.remove(cache_archive)\n"
        "        print(f'✅ GPU 缓存包已回传到 Drive（{gb:.2f} GB），下次新 T4 自动秒恢复！')"
    )
    if old_push_block not in setup:
        raise ValueError('VSR template push block changed')
    setup = setup.replace(old_push_block, new_push_block, 1)

    setup = setup + "\n_cleanup_rclone_conf()\n"
    compile(setup, 'vsr_rclone_setup', 'exec')
    return setup


def patch_index_setup(setup: str, remote: str) -> str:
    """Replace interactive drive.mount cache in IndexTTS setup cell with headless rclone."""
    remote = validate_remote(remote)
    if 'USE_DRIVE_CACHE = False' not in setup:
        raise ValueError('Expected USE_DRIVE_CACHE = False before applying rclone patch')

    setup = setup.replace(
        "env_archive = f'{CACHE_DIR}/indextts25_venv.tar.zst'",
        "env_archive = '/content/indextts25_venv.tar.zst'\n"
        "env_rel = 'indextts25_venv.tar.zst'\n"
        "ckpt_rel = 'IndexTTS25_Checkpoints'\n"
        + _rclone_helpers_code(remote),
        1,
    )

    old_mount_block = (
        "if USE_DRIVE_CACHE:\n"
        "    from google.colab import drive\n"
        "    if not os.path.exists('/content/drive/MyDrive'):\n"
        "        drive.mount('/content/drive')\n"
        "    os.makedirs(CACHE_DIR, exist_ok=True)\n"
        "    CKPT_DIR = f'{CACHE_DIR}/IndexTTS25_Checkpoints'\n"
        "else:\n"
        "    CKPT_DIR = f'{REPO_DIR}/checkpoints'"
    )
    if old_mount_block not in setup:
        raise ValueError('Index template mount block changed')
    setup = setup.replace(old_mount_block, "CKPT_DIR = f'{REPO_DIR}/checkpoints'", 1)

    old_pull_block = (
        "restored = False\n"
        "if USE_DRIVE_CACHE and not FORCE_REBUILD_CACHE and os.path.exists(env_archive) and not os.path.exists(VENV_PY):\n"
        "    print('\\n=== 2/3 命中 Google Drive 环境缓存，正在极速解压到 Colab 本地 SSD... ===')\n"
        "    subprocess.run([\n"
        "        'tar', '--use-compress-program=zstd -d -T0', '-xf', env_archive, '-C', '/'\n"
        "    ], check=True)\n"
        "    restored = os.path.exists(VENV_PY)\n"
        "    print(f'✅ 环境恢复成功！已跳过 uv sync（耗时 {time.time() - t0:.1f}s）')"
    )
    new_pull_block = (
        "restored = False\n"
        "if not FORCE_REBUILD_CACHE and not os.path.exists(VENV_PY):\n"
        "    if _rclone_pull_file(env_rel, env_archive):\n"
        "        print('\\n=== 2/3 命中 rclone Drive IndexTTS 环境缓存，正在解压到 Colab 本地 SSD... ===')\n"
        "        subprocess.run([\n"
        "            'tar', '--use-compress-program=zstd -d -T0', '-xf', env_archive, '-C', '/'\n"
        "        ], check=True)\n"
        "        os.remove(env_archive)\n"
        "        restored = os.path.exists(VENV_PY)\n"
        "        print(f'✅ rclone 环境恢复成功！（耗时 {time.time() - t0:.1f}s）')\n"
        "    else:\n"
        "        print('ℹ️ 远端未发现 IndexTTS 环境缓存包，将首次构建并回传到 Drive')"
    )
    if old_pull_block not in setup:
        raise ValueError('Index template pull block changed')
    setup = setup.replace(old_pull_block, new_pull_block, 1)

    old_push_block = (
        "        if USE_DRIVE_CACHE:\n"
        "            print(f'\\n=== 正在打包环境缓存到 Google Drive（后续重连将 30 秒秒开）：{env_archive} ===')\n"
        "            tmp_pkg = '/content/indextts25_venv.tar.zst'\n"
        "            # 必须把 uv 管理的 Python 3.11 本体一并打包，防止跨会话解压后 .venv/bin/python 断链\n"
        "            pack_targets = [REPO_DIR]\n"
        "            uv_py_dir = os.path.expanduser('~/.local/share/uv/python')\n"
        "            if os.path.exists(uv_py_dir):\n"
        "                pack_targets.append(uv_py_dir)\n"
        "            subprocess.run([\n"
        "                'tar', '--use-compress-program=zstd -3 -T0', '-cf', tmp_pkg,\n"
        "                '--exclude=/content/index-tts/checkpoints', '--exclude=*/__pycache__',\n"
        "                *pack_targets\n"
        "            ], check=True)\n"
        "            subprocess.run(['mv', '-f', tmp_pkg, env_archive], check=True)\n"
        "            gb = os.path.getsize(env_archive) / (1024**3)\n"
        "            print(f'✅ 环境缓存包已保存（{gb:.2f} GB）')"
    )
    new_push_block = (
        "        print(f'\\n=== 正在打包 IndexTTS 环境缓存并通过 rclone 回传：{env_rel} ===')\n"
        "        pack_targets = [REPO_DIR]\n"
        "        uv_py_dir = os.path.expanduser('~/.local/share/uv/python')\n"
        "        if os.path.exists(uv_py_dir):\n"
        "            pack_targets.append(uv_py_dir)\n"
        "        subprocess.run([\n"
        "            'tar', '--use-compress-program=zstd -3 -T0', '-cf', env_archive,\n"
        "            '--exclude=/content/index-tts/checkpoints', '--exclude=*/__pycache__',\n"
        "            *pack_targets\n"
        "        ], check=True)\n"
        "        gb = os.path.getsize(env_archive) / (1024**3)\n"
        "        _rclone_push_file(env_archive, env_rel)\n"
        "        os.remove(env_archive)\n"
        "        print(f'✅ 环境缓存包已回传到 Drive（{gb:.2f} GB）')"
    )
    if old_push_block not in setup:
        raise ValueError('Index template push block changed')
    setup = setup.replace(old_push_block, new_push_block, 1)

    old_ckpt_block = (
        "if not os.path.exists(os.path.join(CKPT_DIR, 'config.yaml')):\n"
        "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-U', 'huggingface_hub'], check=True)\n"
        "    from huggingface_hub import snapshot_download\n"
        "    snapshot_download(repo_id='IndexTeam/IndexTTS-2.5', local_dir=CKPT_DIR)\n"
        "else:\n"
        "    print(f'✅ 权重已存在于 {CKPT_DIR}，秒级跳过下载！')"
    )
    new_ckpt_block = (
        "if not os.path.exists(os.path.join(CKPT_DIR, 'config.yaml')):\n"
        "    _rclone_pull_dir(ckpt_rel, CKPT_DIR)\n"
        "if not os.path.exists(os.path.join(CKPT_DIR, 'config.yaml')):\n"
        "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-U', 'huggingface_hub'], check=True)\n"
        "    from huggingface_hub import snapshot_download\n"
        "    snapshot_download(repo_id='IndexTeam/IndexTTS-2.5', local_dir=CKPT_DIR)\n"
        "    _rclone_push_dir(CKPT_DIR, ckpt_rel)\n"
        "else:\n"
        "    print(f'✅ 权重已就绪：{CKPT_DIR}')"
    )
    if old_ckpt_block not in setup:
        raise ValueError('Index template checkpoint block changed')
    setup = setup.replace(old_ckpt_block, new_ckpt_block, 1)

    setup = setup + "\n_cleanup_rclone_conf()\n"
    compile(setup, 'index_rclone_setup', 'exec')
    return setup
