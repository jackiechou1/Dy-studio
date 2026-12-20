"""Offline integration test. No network, transfers, state changes, or user-file deletions."""
import tempfile,sys,shutil,os,json,subprocess as sp
from pathlib import Path
from unittest.mock import patch
import dy,studio

from engines import dyclean as dc, delivery
import numpy as np
import cv2 as cv
def cmd(*args):
    with patch.object(sys,'argv',['dy.py',*args]):dy.main()
def blocked(contains,*args):
    try:cmd(*args)
    except ValueError as e:
        assert contains in str(e),e
    else:raise AssertionError('should be blocked')
def main():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        with patch.object(Path,'home',return_value=root),patch.object(studio,'ROOT',root),patch.object(studio,'W',root/'workspace'):
            studio.init()
            def clip(path,sub):
                with dc.pipe(['-f','rawvideo','-pix_fmt','bgr24','-s','480x854','-r','25','-i','-','-f','lavfi','-i','sine=frequency=200:duration=2','-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac',path],True) as f:
                    for i in range(50):
                        a=np.full((854,480,3),(45,130,80),np.uint8)
                        if sub:cv.circle(a,(65,592),29,(220,220,220),-1)
                        if sub or i==20:
                            text=['Hello','again','world','with','care'][i//10]
                            pos=((480-cv.getTextSize(text,0,.95,3)[0][0])//2,610)
                            m=np.zeros(a.shape[:2],np.uint8)
                            cv.putText(m,text,pos,0,.95,255,3,cv.LINE_AA)
                            a[cv.dilate(m,np.ones((7,7),np.uint8))>80]=0
                            a[m>100]=255
                        f.write(a.tobytes())
            clip(root/'orig.mp4',True);clip(root/'base.mp4',False)
            pr=studio.create('自测',root/'orig.mp4');pid=pr['id'];d=studio.W/pid
            for mode in ('fast','smart','quality','legacy'):
                cells,uploads,files=dy.cleanup(d,root,mode=mode)
                dy.prepare(root,cells,files)
                book=studio.read(root/'job.ipynb')
                for cell in book['cells']:compile(''.join(cell['source']),'job','exec')
                assert len(uploads)==1 and ('quality.json' in files)==(mode!='legacy')
                assert book['nbformat_minor']==5
                assert len(set(c['id'] for c in book['cells']))==len(book['cells'])
                if mode!='legacy':
                    flat=''.join(''.join(c['source']) for c in cells)
                    assert 'TorchLama' in flat and 'paddlepaddle' not in flat
                    assert files==['quality.json','dyresult.mp4']
                    assert 'files.upload(' not in flat and 'files.download(' not in flat
            fallback,_,_=dy.cleanup(d,root,pipeline='vsr')
            assert any('_dcprof=' in ''.join(c['source']) for c in fallback)
            from engines import direct
            from cloud import fast_build
            cells,_,files=fast_build.build(d,dy.cell,'smart','small.en',True,'gdrive:ColabCache')
            assert files==['quality.json','transcript.json','asr_error.txt','dyresult.mp4']
            # Evaluate the embedded modules without invoking any remote function.
            ns={}
            exec(''.join(cells[0]['source']).split('\ntry:\n    _dyjob.execute')[0],ns)
            assert ns['_dc'].VERSION==dc.VERSION and ns['_direct'].dc is ns['_dc']
            def fill(images,masks):
                assert images.shape[1]%8==images.shape[2]%8==0
                return np.full_like(images,[80,130,45])
            results=direct.process(root/'orig.mp4',root/'silent.mp4',root/'metrics.json',dc.profile(root/'orig.mp4'),'smart',fill)
            metrics=results['metrics']
            assert results['frames']==50 and 0<metrics['model_pixels']<metrics['full_pixels']
            assert 0<metrics['batches']<metrics['inferred'] and not results['residual_after']
            f=cv.VideoCapture(str(root/'silent.mp4'));ok,img=f.read();f.release()
            assert ok and img[592,65].mean()>200
            raw=d/'cleaned/base.mp4';shutil.copy2(root/'base.mp4',raw)
            assert not dc.profile(raw)['supported']
            cmd('refine',pid,'--file','cleaned/base.mp4')
            assert not studio.read(d/'skill-state.json').get('visual')
            # Unactivated refine must not overwrite or create Desktop delivery output.
            assert not (root/'Desktop'/'tests').exists() or not list((root/'Desktop'/'tests').glob('DyStudio_*/01_*.mp4'))
            cmd('activate',pid)
            assert list((root/'Desktop'/'tests').glob('DyStudio_*/01_*.mp4'))
            state=studio.read(d/'skill-state.json');qd=d/state['visual']['path'];q=studio.read(qd/'quality.json')
            print('smoke',q['subtitle_profile'],q['residual_before'],q['residual_after'],q['flag_counts'])
            assert q['frames']==50 and q['subtitle_profile']['supported']
            assert 20 in q['residual_before'] and 20 not in q['residual_after']
            f=cv.VideoCapture(str(qd/'dyresult.mp4'));ok,img=f.read();f.release()
            assert ok and img[592,65].mean()>200
            sg=[dict(start=0,end=1.9,text='短片测试')];studio.write(d/pr['script'],sg)
            for preview in (True, False):
                cells,uploads,files=dy.tts(pr,sg,root/'voice.wav',preview)
                dy.prepare(root,cells,files)
                assert len(uploads)==1 and '短片测试' in str(cells)
                assert 'files.upload(' not in str(cells)
            for fail in (True,False):
                tmp=root/('dy00000000000'+str(int(fail)));tmp.mkdir()
                calls=[]
                def simulate(prefix,op,*args,**kw):
                    calls.append(op)
                    if op=='exec' and fail:raise RuntimeError('simulation')
                    if op=='download' and args[-1]=='checks.json':
                        studio.write(tmp/'checks.json',{'out.wav':studio.sha(raw)})
                    elif op=='download':shutil.copyfile(raw,tmp/'out.wav')
                with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',simulate):
                    try:dy.cloud(tmp,[(raw,'/content/in.wav')],['out.wav'],1)
                    except RuntimeError as e:assert fail and str(e)=='simulation'
                assert calls==['new','upload','exec']+([] if fail else ['download','download'])+['stop']
                assert studio.read(tmp/'release.json')['released'] and not (tmp/'in.wav').exists()
            dub=d/'reports/dub';dub.mkdir()
            sp.run(['ffmpeg','-v','error','-i',str(raw),'-vn',str(dub/'dub_cn_full.wav')],check=True)
            (dub/'dub_cn_subtitles.srt').write_text('1\n00:00:00,000 --> 00:00:01,900\n短片测试\n',encoding='utf8')
            state['dub']=dict(path='reports/dub',script_hash=studio.sha(d/pr['script']))
            q['status']='NEEDS_REVIEW';q['review_frames']=[20];q['repair_log'][20]['flags']=['static_jump']
            studio.write(qd/'quality.json',q)
            state['visual']['quality_sha256']=studio.sha(qd/'quality.json')
            studio.write(d/'skill-state.json',state)
            blocked('待复核','render',pid)
            qa=root/'qa';qa.mkdir();studio.write(qa/'quality.json',q)
            delivery.report(qa,d/pr['source'],qd/'dyresult.mp4')
            assert (qa/'异常片段对比.mp4').stat().st_size>1000
            cmd('render',pid,'--accept-review')
            rr=studio.read(d/'skill-state.json')['render'];dest=Path(rr['delivery'])
            assert (dest/'03_最终成片.mp4').samefile(d/rr['path']/'final.mp4')
            assert len(list(dest.glob('*.mp4')))==2 and not (d/rr['path']/'dubbed.mp4').exists()
            assert (dest/'质检报告/report.html').exists()
            tmp=root/'dy123456789012';tmp.mkdir()
            seen=[]
            def flaky(prefix,op,*args,**kw):
                if op!='download':return
                n=args[-1];seen.append(n)
                if n=='checks.json':studio.write(tmp/n,{k:studio.sha(raw) for k in ['dyresult.mp4','english.wav']})
                elif n=='english.wav' or seen.count(n)==1:raise sp.TimeoutExpired(n,1)
                else:shutil.copyfile(raw,tmp/n)
            with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',flaky),patch.object(dy.time,'sleep'):
                assert dy.cloud(tmp,[],['dyresult.mp4','english.wav'],1)==['english.wav']
            assert seen.count('dyresult.mp4')==2 and seen.count('english.wav')==3
            assert studio.read(tmp/'release.json')['released']
            # Delivery cache must not trigger a second allocation for unchanged media.
            def simulated_clean(job,uploads,outputs,minutes):
                assert outputs==['quality.json','dyresult.mp4']
                shutil.copyfile(raw,job/'dyresult.mp4')
                clean=dict(results,status='AUTO_CHECKED',review_frames=[])
                studio.write(job/'quality.json',clean)
                studio.write(job/'checks.json',{n:studio.sha(job/n) for n in outputs})
                return []
            with patch.object(dy,'cloud',side_effect=simulated_clean) as fake:
                cmd('clean',pid,'--approve-upload-t4')
                cmd('clean',pid,'--reuse','--approve-upload-t4')
                assert fake.call_count==1
            studio.write(root/'colab-auto.json',{'enabled':True})
            def bad_upload(job,*args):
                studio.write(job/'release.json',dict(released=True))
                studio.write(job/'transfer.json',dict(times=dict(allocated=True)))
                raise sp.TimeoutExpired('upload',1)
            with patch.object(dy,'cloud',side_effect=bad_upload) as mock,patch.object(dy.time,'sleep'):
                cmd('clean',pid,'--plan-only')
                assert mock.call_count==0
                try:cmd('clean',pid)
                except sp.TimeoutExpired:pass
                assert mock.call_count==2
            (root/'colab-auto.json').unlink()
            restore=studio.read(d/'skill-state.json')
            restore['visual']=state['visual']
            studio.write(d/'skill-state.json',restore)
            (qd/'quality.json').write_text('{}')
            blocked('质检文件','render',pid,'--accept-review')
            # Fix 1: non-.mp4 video must use chunked adaptive upload and remote reassembly.
            assert dy.is_chunked_video('/content/dyinput.mp4') and dy.is_chunked_video('/content/dyinput.mov')
            assert dy.is_chunked_video('/content/dyinput.mkv') and not dy.is_chunked_video('/content/reference.wav')
            mov_src=root/'sample.mov';shutil.copyfile(root/'orig.mp4',mov_src)
            mov_pr=studio.create('mov测试',mov_src);mov_pid=mov_pr['id'];mov_d=studio.W/mov_pid
            mov_job=root/'dy00000000mov1';mov_job.mkdir()
            mov_calls=[]
            def mov_sim(prefix,op,*args,**kw):
                mov_calls.append((op,args))
                if op=='download' and args[-1]=='checks.json':
                    studio.write(mov_job/'checks.json',{'dyresult.mp4':studio.sha(raw),'quality.json':studio.sha(raw)})
                elif op=='download':shutil.copyfile(raw,mov_job/args[-1])
            with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',mov_sim):
                dy.cloud(mov_job,[(mov_src,'/content/dyinput.mov')],['quality.json','dyresult.mp4'],1)
            assert any(op=='upload' and 'in0000.bin' in a for op,a in mov_calls), mov_calls
            assert any(op=='upload' and 'pieces.json' in a for op,a in mov_calls), mov_calls
            with patch.object(dy,'cloud',side_effect=lambda job,ups,outs,m: (_ for _ in ()).throw(RuntimeError('stop-plan'))):
                try:cmd('clean',mov_pid,'--approve-upload-t4')
                except RuntimeError as e:assert str(e)=='stop-plan'
            mov_plan_book=studio.read(sorted((mov_d/'reports').glob('dy*/job.ipynb'))[-1])
            assert "'dyinput.mov'" in ''.join(mov_plan_book['cells'][0]['source'])
            # Fix 2: stop retries transiently and falls back to read-only sessions verification.
            t_retry=root/'dy0000000000aa';t_retry.mkdir();stop_seq=[]
            def retry_sim(prefix,op,*args,**kw):
                if op=='stop':
                    stop_seq.append(1)
                    if len(stop_seq)==1:raise sp.CalledProcessError(1,'stop')
                elif op=='download' and args[-1]=='checks.json':studio.write(t_retry/'checks.json',{'out.wav':studio.sha(raw)})
                elif op=='download':shutil.copyfile(raw,t_retry/'out.wav')
            with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',retry_sim),patch.object(dy.time,'sleep'):
                dy.cloud(t_retry,[],['out.wav'],1)
            rel=studio.read(t_retry/'release.json')
            assert rel['released'] is True and rel['stop_attempts']==2
            for label,stdout_txt,expect in [
                ('gone','[colab] No active sessions found on server.',True),
                ('other','dy999999999999 running',True),
                ('alive','dy0000000000bb running',False),
            ]:
                tj=root/('dy0000000000bb' if label=='alive' else ('dy0000000000bc' if label=='gone' else 'dy0000000000bd'))
                tj.mkdir()
                def always_fail_stop(prefix,op,*args,**kw):
                    if op=='stop':raise sp.CalledProcessError(1,'stop')
                    if op=='download' and args[-1]=='checks.json':studio.write(tj/'checks.json',{'out.wav':studio.sha(raw)})
                    elif op=='download':shutil.copyfile(raw,tj/'out.wav')
                fake_proc=sp.CompletedProcess(['mock','sessions'],0,stdout=stdout_txt,stderr='')
                with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',always_fail_stop),patch.object(dy.sp,'run',return_value=fake_proc),patch.object(dy.time,'sleep'):
                    dy.cloud(tj,[],['out.wav'],1)
                rj=studio.read(tj/'release.json')
                assert rj['released'] is expect and rj['stop_attempts']==3, (label,rj)
                if expect:assert rj.get('verified_via')=='sessions'
            # Fix 4: subtitle.font, size, and highlight options flow cleanly into ASS generation.
            from engines import dy_ass
            tsrt=root/'t.srt';tass_on=root/'on.ass';tass_off=root/'off.ass'
            tsrt.write_text('1\n00:00:00,000 --> 00:00:02,000\n注意关键细节\n',encoding='utf8')
            dy_ass.build_ass(str(tsrt),str(tass_on),1080,1920,0.7,font_name='SimHei',font_size=54,highlight=True)
            dy_ass.build_ass(str(tsrt),str(tass_off),1080,1920,0.7,font_name='SimHei',font_size=54,highlight=False)
            assert 'Style: Douyin,SimHei,54,' in tass_on.read_text('utf-8-sig')
            assert r'{\c&H0000D7FF&}' in tass_on.read_text('utf-8-sig')
            assert r'{\c&H0000D7FF&}' not in tass_off.read_text('utf-8-sig')
            # Batch pipeline tests: duration slicing, notebook compilation, single-session clean/dub/render & resume.
            import batch, zipfile
            c_short=batch.plan_clean_sessions([{'id':f's{i}','duration':60} for i in range(5)],budget_min=60)
            assert len(c_short)==1 and len(c_short[0]['items'])==5, c_short
            c_mid=batch.plan_clean_sessions([{'id':f'm{i}','duration':120} for i in range(5)],budget_min=60)
            assert len(c_mid)==2 and [len(c['items']) for c in c_mid]==[3,2], c_mid
            c_long=batch.plan_clean_sessions([{'id':f'l{i}','duration':190} for i in range(4)],budget_min=120)
            assert len(c_long)==2 and all(len(c['items'])==2 and c['has_long'] for c in c_long), c_long
            c_huge=batch.plan_clean_sessions([{'id':'h0','duration':400},{'id':'n1','duration':60},{'id':'n2','duration':60}],budget_min=120)
            assert [len(c['items']) for c in c_huge]==[1,2], c_huge
            # Verify generated batch notebooks compile cleanly (including IndexTTS setup & multi-dub runner).
            boot_c=batch.build_clean_bootstrap_cell(dy,'small.en',False)
            compile(''.join(boot_c['source']),'boot','exec')
            item_cs=batch.build_clean_item_cells(dy,'dyinput.mp4',1024,'0'*64,[],'smart','small.en',['quality.json','dyresult.mp4'])
            for cc in item_cs:compile(''.join(cc['source']),'item','exec')
            compile(''.join(batch.build_clean_cleanup_cell(dy)['source']),'cleanup','exec')
            dub_setup_c=batch.build_dub_setup_cell(dy)
            assert 'USE_DRIVE_CACHE = False' in ''.join(dub_setup_c['source'])
            compile(''.join(dub_setup_c['source']),'dub_setup','exec')
            compile(''.join(batch.build_dub_exec_cell(dy)['source']),'dub_exec','exec')
            compile(batch.build_multi_dub_runner(),'multi_dub','exec')
            # End-to-end mocked batch run: 2 videos sharing 1 voice in 1 clean session + 1 dub session.
            bsrc=root/'bsrc';bsrc.mkdir()
            shutil.copyfile(root/'orig.mp4',bsrc/'v1.mp4')
            shutil.copyfile(root/'orig.mp4',bsrc/'v2.mp4')
            bvoice=root/'shared_voice.wav'
            sp.run(['ffmpeg','-v','error','-i',str(raw),'-vn',str(bvoice)],check=True)
            cmd('batch-new','--dir',str(bsrc),'--voice',str(bvoice),'--name','自测批次')
            bjson_path=next((root/'batches').glob('batch_*/batch.json'))
            bid=bjson_path.parent.name
            clean_ops=[]
            def sim_batch_clean(prefix,op,*args,**kw):
                clean_ops.append((op,list(args)))
                if op=='download':
                    loc=Path(kw['cwd'])/args[-1]
                    if args[-1]=='checks.json':
                        studio.write(loc,{'quality.json':studio.sha(root/'metrics.json'),'dyresult.mp4':studio.sha(raw)})
                    elif args[-1]=='quality.json':
                        qclean=dict(results,status='AUTO_CHECKED',review_frames=[])
                        studio.write(loc,qclean)
                        # Align checks.json hash written earlier via real file sha
                    else:
                        shutil.copyfile(raw,loc)
            # Use a tiny dedicated quality json so checks.json matches SHA-256 exactly.
            bq_file=root/'bq.json'
            studio.write(bq_file,dict(results,status='AUTO_CHECKED',review_frames=[]))
            real_dy_run=dy.run
            def sim_batch_clean2(prefix,op,*args,**kw):
                if prefix!='mock':
                    return real_dy_run(prefix,op,*args,**kw)
                clean_ops.append((op,list(args)))
                if op=='download':
                    loc=Path(kw['cwd'])/args[-1]
                    if args[-1]=='checks.json':
                        studio.write(loc,{'quality.json':studio.sha(bq_file),'dyresult.mp4':studio.sha(raw)})
                    elif args[-1]=='quality.json':
                        shutil.copyfile(bq_file,loc)
                    else:
                        shutil.copyfile(raw,loc)
            with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',sim_batch_clean2):
                cmd('batch-clean',bid,'--approve-upload-t4')
                first_bdata=studio.read(bjson_path)
                assert all(x['clean_status']=='AUTO_CHECKED' for x in first_bdata['items']), first_bdata
                # Re-running must skip both already-cleaned items and never call 'new' again.
                prev_new=sum(1 for op,_ in clean_ops if op=='new')
                assert prev_new==1, clean_ops
                cmd('batch-clean',bid,'--approve-upload-t4')
                assert sum(1 for op,_ in clean_ops if op=='new')==1
            bdata=studio.read(bjson_path)
            assert all(x['clean_status']=='AUTO_CHECKED' for x in bdata['items'])
            # Prepare valid scripts for both projects, then run single-session batch-dub.
            for x in bdata['items']:
                sp_file=root/'tmp_seg.json'
                studio.write(sp_file,[dict(start=0,end=1.8,text='批量配音测试')])
                cmd('script',x['id'],'--file',str(sp_file))
            # Build a valid mock bundle zip matching dy.unpack expectations.
            bzip=root/'mock_bundle.zip'
            with zipfile.ZipFile(bzip,'w') as zf:
                zf.write(dub/'dub_cn_full.wav',arcname='dub_cn_full.wav')
                zf.write(dub/'dub_cn_subtitles.srt',arcname='dub_cn_subtitles.srt')
                zf.write(dub/'dub_cn_full.wav',arcname='segments/seg_01.wav')
            dub_ops=[]
            def sim_batch_dub(prefix,op,*args,**kw):
                if prefix!='mock':
                    return real_dy_run(prefix,op,*args,**kw)
                dub_ops.append((op,list(args)))
                if op=='download':
                    loc=Path(kw['cwd'])/args[-1]
                    if args[-1]=='dub_batch_result.json':
                        studio.write(loc,{'load_s':10.0,'items':{x['id']:{'ok':True,'zip_name':f"dub_{x['id']}.zip",'sha256':studio.sha(bzip),'count':1,'full_dur':1.8,'elapsed_s':5.0} for x in bdata['items']}})
                    elif args[-1].endswith('.zip'):
                        shutil.copyfile(bzip,loc)
            with patch('portable.cloud_prefix',return_value=['mock']),patch.object(dy,'run',sim_batch_dub):
                cmd('batch-dub',bid,'--approve-upload-t4')
            assert sum(1 for op,_ in dub_ops if op=='new')==1
            # Shared voice file must be uploaded only once!
            voice_uploads=[a for op,a in dub_ops if op=='upload' and any('ref_' in s for s in a)]
            assert len(voice_uploads)==1, voice_uploads
            # Run local batch-render (0 GPU).
            cmd('batch-render',bid)
            bdata=studio.read(bjson_path)
            assert all(x['render_status']=='done' for x in bdata['items']), bdata
            cmd('batch-list')
            cmd('batch-status',bid)
            print('offline cloud assembly, flash repair, protection, review gate, final mux, batch pipeline and compact export OK')
if __name__=='__main__':main()
