"""Private Windows tools, optional WSL Colab transport, and portable command router."""
import hashlib,json,os,re,shutil,subprocess as sp,sys,tempfile,zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import studio
CODE,HOME=studio.CODE,studio.LOCAL
RUNTIME=HOME/'runtime'
DEPS=studio.read(CODE/'dependencies.json')
CURL=Path(os.environ['SystemRoot'])/'System32/curl.exe'
WSL=Path(os.environ['SystemRoot'])/'System32/wsl.exe'

def fetch(name):
    meta=DEPS[name]
    cache=HOME/'downloads'
    cache.mkdir(parents=True,exist_ok=True)
    dest=cache/(meta['sha']+'.zip')
    if dest.is_file() and studio.sha(dest)==meta['sha']:return dest
    print('首次准备：',name,'，下载后校验 SHA-256',flush=True)
    total=meta['size']
    curl=[str(CURL),'-q','--proto','=https','--proto-redir','=https','-fsSL','--retry','2','--connect-timeout','25']
    with tempfile.TemporaryDirectory(dir=cache) as d:
        tmp=Path(d)/'package.zip'
        def part(i):
            end=min(total,i+1048576)-1
            target=Path(d)/str(i)
            sp.run([*curl,'--max-time','180','-r',f'{i}-{end}','-o',target,meta['url']],check=True)
            if target.stat().st_size!=end-i+1:raise OSError('server does not support byte ranges')
            return target
        try:
            first=part(0)
            with ThreadPoolExecutor(max_workers=6) as pool,tmp.open('wb') as f:
                f.write(first.read_bytes())
                for p in pool.map(part,range(1048576,total,1048576)):f.write(p.read_bytes())
        except (OSError,sp.CalledProcessError):
            sp.run([*curl,'--max-time','3200','-o',tmp,meta['url']],check=True)
        if studio.sha(tmp)!=meta['sha']:raise ValueError('下载校验失败：'+name)
        tmp.replace(dest)
    return dest

def unpack(name):
    dest=RUNTIME/(name+'-'+DEPS[name]['sha'][:12])
    if not dest.is_dir():
        archive=fetch(name)
        with tempfile.TemporaryDirectory(dir=RUNTIME) as d:
            stage=Path(d)/'package'
            with zipfile.ZipFile(archive) as z:z.extractall(stage)
            try:stage.rename(dest)
            except FileExistsError:
                if not dest.is_dir():raise
    return dest

def media():
    folder=unpack('ffmpeg-binaries')/'ffmpeg/binaries/bin'
    os.environ['PATH']=str(folder)+os.pathsep+os.environ['PATH']
    for cmd in ['ffmpeg','ffprobe']:
        exe=folder/(cmd+'.exe')
        if not exe.exists():raise FileNotFoundError(exe)
    return folder

def vision():
    for name in ('numpy','opencv-python-headless'):sys.path.insert(0,str(unpack(name)))
    import cv2,numpy
    return cv2.__version__,numpy.__version__

def distro():
    if not WSL.is_file():raise RuntimeError('未安装 WSL，请查看 references/setup.md')
    chosen=os.environ.get('DY_WSL_DISTRO') or studio.prefs.get('distro')
    if chosen:return chosen
    result=sp.run([WSL,'--list','--quiet'],capture_output=True)
    raw=result.stdout
    choices=[s.strip() for s in raw.decode('utf-16le' if b'\0' in raw else 'utf8',errors='replace').strip('\ufeff').splitlines() if s.strip() and not s.strip().lower().startswith('docker-desktop')]
    if result.returncode or not choices:raise RuntimeError('请由用户确认安装 WSL Ubuntu，见 references/setup.md')
    if len(choices)>1:raise RuntimeError('多个发行版，请设置 DY_WSL_DISTRO：'+str(choices))
    return choices[0]

def cloud_prefix(install=False):
    name=distro()
    prefix=[str(WSL),'-d',name,'--exec']
    probe='''import os,shutil,json,platform
paths=[os.path.expanduser('~/.local/share/dy-studio/bin/colab'),os.path.expanduser('~/.local/bin/colab'),shutil.which('colab')]
print(json.dumps([next((p for p in paths if p and os.access(p,os.X_OK)),None),platform.machine(),os.getuid()]))'''
    exe,arch,uid=json.loads(sp.check_output([*prefix,'python3','-c',probe],stdin=sp.DEVNULL,timeout=90))
    if not exe and install:
        if arch!='x86_64' or uid==0:raise RuntimeError('请使用 WSL x86_64 中的普通用户')
        archive=fetch('uv')
        setup="""import zipfile,os,subprocess as sp,pathlib
root=pathlib.Path.home()/'.local/share/dy-studio'
root.mkdir(exist_ok=True,parents=True)
uv=root/'uv'
with zipfile.ZipFile('ARCHIVE') as z:
    uv.write_bytes(z.read(next(n for n in z.namelist() if n.endswith('/uv'))))
uv.chmod(0o700)
env=dict(os.environ,UV_TOOL_DIR=str(root/'tools'),UV_TOOL_BIN_DIR=str(root/'bin'),UV_PYTHON_INSTALL_DIR=str(root/'python'))
sp.run([uv,'tool','install','--no-progress','--python','3.12','google-colab-cli==0.8.1'],env=env,check=True)
""".replace('ARCHIVE',archive.name)
        sp.run([*prefix,'python3','-c',setup],check=True,cwd=archive.parent)
        return cloud_prefix()
    if not exe:raise RuntimeError('首次使用请运行 dy.cmd setup-cloud')
    return [*prefix,exe]

def main():
    action=sys.argv[1] if len(sys.argv)>1 else 'doctor'
    if action in ('setup-cloud','sessions','stop'):
        prefix=cloud_prefix(action=='setup-cloud')
        if action=='setup-cloud':
            sp.run([*prefix,'--help'],stdout=sp.DEVNULL,check=True)
            print('Colab CLI ready:',prefix[2],prefix[-1],'\n首次认证请本人在终端执行 dy.cmd sessions')
        elif action=='sessions':sp.run([*prefix,'sessions'],check=True)
        else:
            if len(sys.argv)!=3 or not re.fullmatch('dy[0-9a-f]{12}',sys.argv[2]):raise ValueError('指定本次任务号 dyXXXXXXXXXXXX')
            sp.run([*prefix,'stop','-s',sys.argv[2]],check=True)
        return
    if action=='doctor':
        print('Skill:',CODE.parent,'\nPython:',sys.version.split()[0],'\nData:',studio.ROOT,'\nRuntime:',RUNTIME)
        print('WSL launcher:',WSL.is_file(),'(不代表账号已登录)')
        for n in ('ffmpeg-binaries','numpy','opencv-python-headless'):
            print(n,'ready' if (RUNTIME/(n+'-'+DEPS[n]['sha'][:12])).is_dir() else '首次使用时准备')
        return
    if action in ('setup','selftest','import','frames','clean','render','refine','transcribe','batch-new','batch-clean','batch-render','ffmpeg','ffprobe'):
        binpath=media()
    if action in ('ffmpeg','ffprobe'):
        sys.exit(sp.call([binpath/(action+'.exe'),*sys.argv[2:]]))
    if action in ('setup','selftest','refine'):
        ver=vision()
        print('OpenCV / NumPy:',ver,flush=True)
    if action=='setup':
        for tool in ('ffmpeg','ffprobe'):
            print(sp.check_output([binpath/(tool+'.exe'),'-version']).splitlines()[0].decode())
        print('本地组件就绪，项目目录：',studio.ROOT)
        return
    if action=='selftest':
        import selftest
        return selftest.main()
    import dy
    dy.main()
