from pathlib import Path
import hashlib,json,sqlite3,subprocess,shutil,uuid,os,re,datetime,tempfile,ast
CODE=Path(__file__).resolve().parent
LOCAL=Path(os.environ.get('DY_STUDIO_HOME') or Path(os.environ['LOCALAPPDATA'])/'DyStudio')
config=LOCAL/'settings.json'
prefs=json.loads(config.read_text('utf-8-sig')) if config.is_file() else {}
ROOT=Path(os.environ.get('DY_STUDIO_DATA') or prefs.get('data') or LOCAL/'data').resolve()
if ROOT.is_relative_to(CODE.parent):raise ValueError('工程目录须在技能外')
W=ROOT/'workspace'
def init():
    for d in ['workspace','database','exports','voices']:
        (ROOT/d).mkdir(parents=True,exist_ok=True)
    with db() as c:
        c.execute('create table if not exists projects(id text primary key,name text,updated text)')
    for f in W.glob('*/project.json'):
        if not f.parent.name.startswith('.'): index(read(f))
from contextlib import contextmanager,closing
@contextmanager
def db():
    with closing(sqlite3.connect(ROOT/'database/studio.db')) as conn, conn:
        yield conn
def read(p): return json.loads(p.read_text('utf-8-sig'))
def write(p,data):
    t=p.with_name('.'+uuid.uuid4().hex)
    t.write_text(json.dumps(data,ensure_ascii=False,indent=2),'utf8')
    t.replace(p)
def index(p):
    with db() as c: c.execute('insert or replace into projects values(?,?,?)',(p['id'],p['name'],p['updated']))
def listing():
    with db() as c: return [i for i, in c.execute('select id from projects order by updated desc') if (W/i/'project.json').exists()]
def sha(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def probe(p):
    data=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(p)],stderr=subprocess.PIPE,timeout=60))
    v=next(s for s in data['streams'] if s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic'))
    return dict(width=v['width'],height=v['height'],fps=v['avg_frame_rate'],codec=v['codec_name'],duration=round(float(data['format']['duration']),3),audio=any(s['codec_type']=='audio' for s in data['streams']))
def create(name,source):
    i=datetime.date.today().strftime('%Y%m%d_')+uuid.uuid4().hex[:10]
    dest=W/i
    if dest.exists():raise FileExistsError(i)
    d=Path(tempfile.mkdtemp(dir=W,prefix='.import-'))
    try:
        for sub in 'source analysis script cleaned audio/segments subtitles output reports voices/raw voices/audition voices/reference archive'.split():
            (d/sub).mkdir(parents=True,exist_ok=True)
        assets=[]
        def add(f,path):
            t=d/path
            if t.exists():raise FileExistsError(path)
            shutil.copyfile(f,t)
            h=sha(t)
            if h!=sha(f):raise IOError(path)
            assets.append(dict(path=path,original=f.name,sha256=h,size=t.stat().st_size))
        segments=[]
        add(source,'source/'+source.name)
        src=next((d/'source').iterdir())
        write(d/'script/segments.json',segments)
        write(d/'manifest.json',assets)
        p=dict(schema_version=1,id=i,name=name,updated=datetime.datetime.now().isoformat(),revision=1,source=src.relative_to(d).as_posix(),video=probe(src),script='script/segments.json',asset_count=len(assets),settings=read(CODE/'defaults.json'))
        write(d/'project.json',p)
        d.rename(dest)
        index(p)
        return p
    except Exception:
        if d.exists():shutil.rmtree(d)
        raise
