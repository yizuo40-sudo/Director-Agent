"""Host-owned append-only candidate receipts; selection never implies media approval."""
import asyncio, hashlib, json, os, re, sqlite3, subprocess
from pathlib import Path
VERSION='candidate-safety-v1'
PROGRAM_KEYS=('decode','duration','geometry','audio_track')
def digest_file(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def ledger(cap):
    path=cap.home/'director-candidates.sqlite3'
    db=sqlite3.connect(path)
    db.execute('CREATE TABLE IF NOT EXISTS entries (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
    for operation in ('UPDATE','DELETE'):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{operation.lower()} BEFORE {operation} ON entries BEGIN SELECT RAISE(ABORT,'candidate history is append-only'); END")
    return db
def append(cap,record):
    encoded=json.dumps(record,ensure_ascii=False,sort_keys=True)
    key=hashlib.sha256(encoded.encode()).hexdigest()
    with ledger(cap) as db:
        db.execute('INSERT OR IGNORE INTO entries VALUES (?,?)',(key,encoded))
    return key
def reconcile_pending_registrations(director,sid):
    """Finish any project-ledger/outbox registrations after an interrupted write."""
    from .production_sequence import pipeline_state
    current=director.capabilities.project_read(sid);state=current['state'];p=pipeline_state(state)
    for shot_id,pending in (p.get('pending_candidates') or {}).items():
        if pending.get('status')!='registration_pending':continue
        entry=pending.get('ledger_entry')
        if not isinstance(entry,dict) or entry.get('shot_id')!=shot_id or entry.get('asset_id')!=pending.get('asset_id'):
            raise ValueError('Candidate registration outbox is incomplete; preserve asset and stop')
        receipt_id=append(director.capabilities,entry)
        fresh=director.capabilities.project_read(sid)
        live=pipeline_state(fresh['state']);candidate=(live.get('pending_candidates') or {}).get(shot_id) or {}
        if candidate.get('asset_id')!=pending.get('asset_id') or candidate.get('plan_id')!=p['plan_id']:
            raise ValueError('Candidate parent changed during registration; preserve candidate and reconcile')
        registered={**candidate,'status':'awaiting_review','receipt_id':receipt_id}
        queue=dict(fresh['state'].get('candidate_review_queue') or {})
        q=queue.get(shot_id) or {}
        if q.get('review_task_id')!=pending.get('review_task_id') or q.get('parent_shot_id')!=shot_id:
            raise ValueError('Candidate review task or parent binding changed during registration')
        queue[shot_id]={**q,'status':'awaiting_review','ledger_receipt_id':receipt_id}
        director.capabilities.project_write(sid,fresh['revision'],{
            'production_pipeline':{'pending_candidates':{shot_id:registered},
                'candidate_receipts':{pending['asset_id']:registered}},
            'candidate_review_queue':{shot_id:queue[shot_id]}})
        return True
    return False
def pending_for(state,shot_id):
    from .production_sequence import pipeline_state
    p=pipeline_state(state);v=(p.get('pending_candidates') or {}).get(shot_id) or {}
    return v if v.get('status')=='awaiting_review' and v.get('plan_id')==p['plan_id'] else None
def candidate_for(state,shot_id,asset_id=None):
    from .production_sequence import pipeline_state
    p=pipeline_state(state)
    v=(p.get('candidate_receipts') or {}).get(asset_id) if asset_id else (p.get('pending_candidates') or {}).get(shot_id)
    return v if v and v.get('shot_id')==shot_id and v.get('plan_id')==p['plan_id'] and v.get('script_revision')==state.get('script_revision') else None
def review_shot(state,asset_id):
    from .production_sequence import pipeline_state
    p=pipeline_state(state)
    return next((k for k,v in p.get('takes',{}).items() if v.get('asset_id')==asset_id),None) or next((k for k in p.get('takes',{}) if candidate_for(state,k,asset_id)),None)
def stage(director,sid,current,shot_id,take,asset,result,attempt,root_id=None):
    from .production_sequence import pipeline_state
    p=pipeline_state(current['state'])
    if pending_for(current['state'],shot_id):raise ValueError('An unreviewed candidate must be reconciled before another retake')
    receipt=director.capabilities.archive_result(sid,'candidate-source-receipt',json.dumps(result,ensure_ascii=False))
    if not root_id:
        root=director.store.latest(sid)
        root_id=(root or {}).get('task_id')
    if not root_id:raise ValueError('Candidate review task has no durable parent task')
    review_task_id='candidate-review-'+hashlib.sha256(
        f'{root_id}:{p["plan_id"]}:{shot_id}:{asset["id"]}'.encode('utf8')).hexdigest()[:24]
    entry={'kind':'candidate_receipt','protocol':VERSION,'session_id':sid,'shot_id':shot_id,
        'parent_shot_id':shot_id,'parent_asset_id':take['asset_id'],'review_task_id':review_task_id,
        'asset_id':asset['id'],'plan_id':p['plan_id'],'script_revision':current['state'].get('script_revision'),
        'attempt':attempt,'previous_best_asset_id':take['asset_id'],'receipt_file':receipt['path'],'receipt_sha256':receipt['sha256']}
    key=hashlib.sha256(json.dumps(entry,ensure_ascii=False,sort_keys=True).encode('utf8')).hexdigest()
    pending={**entry,'ledger_entry':entry,'receipt_id':key,'status':'registration_pending'}
    # Budget follows completed actual retakes, even when the selected asset stays old.
    selected={**take,'attempt':attempt,'candidate_safety':VERSION}
    director.capabilities.project_write(sid,current['revision'],{'production_pipeline':{
        **p,'takes':{**p['takes'],shot_id:selected},'pending_candidates':{shot_id:pending},
        'candidate_receipts':{asset['id']:pending},'stage':'review'},'candidate_review_queue':{
            shot_id:{'status':'registration_pending','asset_id':asset['id'],'candidate_asset_id':asset['id'],
                'parent_shot_id':shot_id,'parent_asset_id':take['asset_id'],'plan_id':p['plan_id'],
                'script_revision':current['state'].get('script_revision'),'review_task_id':review_task_id,
                'owner':'system','waiting_for':'candidate_media_review','missing_what':'review evidence for generated candidate'}},
        'stage':'review'})
    # The project ledger now durably binds candidate, parent shot, and review task
    # in one transaction. The append-only audit ledger is an outbox and can be
    # replayed safely if its separate SQLite write fails.
    if not reconcile_pending_registrations(director,sid):
        raise RuntimeError('Candidate registration did not reach review queue')
    return (pipeline_state(director.capabilities.project_read(sid)['state'])
            .get('pending_candidates',{}).get(shot_id))
def probe_file(asset_id,shot,*,asset_dir=None):
    from .motion_window import DEFAULT_ASSET_DIR
    from .postprocess import DEFAULT_FFMPEG
    unknown={k:'unknown' for k in PROGRAM_KEYS}
    proof={'method':'cpu_full_decode_and_stream_metadata','checks':unknown,'asset_id':asset_id,'overall_media_approval':False}
    try:
        if not re.fullmatch(r'[a-f0-9]{8,32}',asset_id):raise ValueError('Asset ID is not in the actual file library format')
        root=Path(asset_dir or os.getenv('DIRECTOR_V2_ASSET_DIR') or DEFAULT_ASSET_DIR).resolve()
        meta=root/(asset_id+'.json');data=json.loads(meta.read_text(encoding='utf8'))
        source=(root/str(data.get('file',''))).resolve()
        if data.get('id')!=asset_id or data.get('kind')!='video' or data.get('role')=='trash' or root not in source.parents or not source.is_file():raise ValueError('Unavailable actual video asset')
        sha=digest_file(source);meta_sha=digest_file(meta)
        r=subprocess.run([str(os.getenv('DIRECTOR_V2_FFMPEG') or DEFAULT_FFMPEG),'-nostdin','-v','info','-xerror','-i',str(source),'-map','0:v:0','-map','0:a:0','-progress','pipe:1','-f','null','-'],capture_output=True,text=True,encoding='utf8',errors='replace',timeout=180,creationflags=0x08000000 if os.name=='nt' else 0)
        geometry=re.search(r'Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b',r.stderr)
        duration=re.search(r'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)',r.stderr)
        seconds=sum(float(x)*m for x,m in zip(duration.groups(),(3600,60,1))) if duration else None
        checks={'decode':'pass' if r.returncode==0 and 'progress=end' in r.stdout else 'fail',
            'audio_track':'pass' if re.search(r'Stream #[^\n]*Audio:',r.stderr) else 'fail',
            'geometry':'pass' if geometry and all(int(x)>0 for x in geometry.groups()) else 'unknown',
            'duration':'pass' if seconds is not None and seconds+.01>=float(shot['edit_duration_s']) else ('fail' if seconds is not None else 'unknown')}
        if digest_file(source)!=sha or digest_file(meta)!=meta_sha:raise ValueError('Asset changed during CPU probe')
        proof.update(source_path=str(source),source_sha256=sha,metadata_path=str(meta),metadata_sha256=meta_sha,
            duration_seconds=seconds,resolution=list(map(int,geometry.groups())) if geometry else None,
            checks=checks,decode_exit=r.returncode,decoder_sha256=digest_file(os.getenv('DIRECTOR_V2_FFMPEG') or DEFAULT_FFMPEG))
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:proof['error']=str(exc)
    return proof
def valid_review(state,shot_id,review,asset):
    from copy import deepcopy
    from .production_sequence import pipeline_state,review_matches
    s=deepcopy(state);p=pipeline_state(s);s['production_pipeline']={**p,'takes':{**p['takes'],shot_id:{**p['takes'][shot_id],'asset_id':asset}}}
    if not review_matches(s,shot_id,review):return False
    try:
        record=json.loads(Path(review['evidence_file']).read_text(encoding='utf8'))
        return record.get('asset_id')==asset and record.get('checks')==review.get('checks')
    except (OSError,ValueError):return False
def compare(old_review,new_review,old_program,new_program):
    # Program evidence is mandatory for admission, not a model-provided "pass".
    if any(new_program.get(k)!='pass' for k in PROGRAM_KEYS):return False,'new_program_failure_or_unknown'
    if any(old_program.get(k)=='unknown' or k not in old_program for k in PROGRAM_KEYS):return False,'old_program_evidence_missing'
    old=old_review.get('checks') or {};new=new_review.get('checks') or {};keys=set(old)|set(new)
    if old_review.get('passed') and not new_review.get('passed'):return False,'overall_approval_regression'
    if any(old.get(k)=='pass' and new.get(k)!='pass' for k in keys):return False,'known_check_regression'
    if any(old_program.get(k)=='fail' for k in PROGRAM_KEYS):return True,'program_failure_repaired'
    if sum(new.get(k)=='pass' for k in keys)>sum(old.get(k)=='pass' for k in keys):return True,'more_verified_checks_without_regression'
    return False,'tie_or_worse_keep_old'
async def promote(director,root_id,shot_id,new_review):
    from .production_sequence import pipeline_state,evidence_digest
    from .workflow_evidence import reconcile_deferred_review
    root=director.store.get(root_id);sid=root['session_id'];cap=director.capabilities
    current=cap.project_read(sid);state=current['state'];p=pipeline_state(state)
    pending=candidate_for(state,shot_id,new_review.get('asset_id'));old=p['takes'][shot_id];old_review=root['result'].get('shot_reviews',{}).get(shot_id) or {}
    if not pending or new_review.get('asset_id')!=pending['asset_id'] or not valid_review(state,shot_id,new_review,pending['asset_id']):raise ValueError('Candidate review is stale, changed or unbound')
    shot=next(s for s in state['shots'] if s['shot_id']==shot_id)
    old_probe,new_probe=await asyncio.gather(asyncio.to_thread(probe_file,old['asset_id'],shot),asyncio.to_thread(probe_file,pending['asset_id'],shot))
    if not valid_review(state,shot_id,old_review,old['asset_id']):approved,reason=False,'old_review_evidence_missing'
    else:approved,reason=compare(old_review,new_review,old_probe['checks'],new_probe['checks'])
    evidence={'kind':'candidate_pair_comparison','protocol':VERSION,'session_id':sid,'shot_id':shot_id,'plan_id':p['plan_id'],
        'script_revision':state.get('script_revision'),'old_asset_id':old['asset_id'],'new_asset_id':pending['asset_id'],
        'old_review':old_review,'new_review':new_review,'old_program':old_probe,'new_program':new_probe,'promoted':approved,'reason':reason,
        'scope':'Best candidate pointer only; unknown holds and overall approval are independent'}
    comparison=cap.archive_result(sid,'candidate-pair-comparison',json.dumps(evidence,ensure_ascii=False))
    append(cap,evidence)
    fresh=cap.project_read(sid)
    live_review=director.store.get(root_id)['result'].get('shot_reviews',{}).get(shot_id) or {}
    if live_review!=old_review:raise ValueError('Selected review changed during comparison; preserve evidence and reconcile before selection')
    if fresh['revision']!=current['revision']:raise ValueError('Concurrent project change; preserve comparison, reconcile pending candidate without overwriting selection')
    chosen=pending['asset_id'] if approved else old['asset_id']
    selected={**old,'asset_id':chosen,'selection_evidence_file':comparison['path'],'selection_evidence_sha256':comparison['sha256']}
    if approved:selected['previous_assets']=[*old.get('previous_assets',[]),old['asset_id']]
    done={**pending,'status':'compared','promoted':approved,'comparison_file':comparison['path'],'comparison_sha256':comparison['sha256']}
    patch={'production_pipeline':{**p,'takes':{shot_id:selected}}}
    if (p.get('pending_candidates',{}).get(shot_id) or {}).get('asset_id')==pending['asset_id']:
        patch['production_pipeline']['pending_candidates']={shot_id:done}
    if int(old.get('attempt',0))>=3 and not (new_review if approved else old_review).get('passed'):
        patch['candidate_review_queue']={shot_id:{'status':'needs_human_review','asset_id':chosen,'plan_id':p['plan_id'],
            'script_revision':state.get('script_revision'),'comparison_file':comparison['path'],'generation_attempts':int(old['attempt'])}}
    if reason in {'new_program_failure_or_unknown','old_program_evidence_missing','old_review_evidence_missing'} or (not approved and any(v=='unknown' for v in new_review.get('checks',{}).values())):
        patch.setdefault('candidate_review_queue',{}).setdefault(shot_id,{'status':'needs_evidence','asset_id':chosen,'plan_id':p['plan_id'],'script_revision':state.get('script_revision'),'comparison_file':comparison['path'],'reason':reason})
    cap.project_write(sid,current['revision'],patch)
    if approved:
        director.update(root_id,shot_reviews={**root['result'].get('shot_reviews',{}),shot_id:new_review})
        reconcile_deferred_review(director,sid,shot_id,new_review)
    return {**comparison,'promoted':approved,'selected_asset_id':chosen,'reason':reason}
def final_export_error(state,result,filename):
    from .production_sequence import pipeline_state,review_approved,evidence_digest
    from .workflow_evidence import full_review_approved
    if not isinstance(state.get('script'),dict) or not state['script'].get('text'):return None
    if str(filename or '').startswith('review_draft_'):return 'Review drafts cannot be registered as final delivery'
    p=pipeline_state(state);reviews=result.get('shot_reviews') or {}
    if any(v.get('status') in {'awaiting_review','needs_protocol_repair'} and v.get('plan_id')==p['plan_id'] for v in (p.get('pending_candidates') or {}).values()):return 'Unreviewed candidate remains; final export is blocked'
    if not all(review_approved(state,s['shot_id'],reviews.get(s['shot_id'])) for s in state.get('shots',[])):return 'Selected takes contain unresolved evidence; final export is blocked'
    for v in (state.get('candidate_review_queue') or {}).values():
        if v.get('status')=='needs_human_review' and v.get('plan_id')==p['plan_id']:
            if not any(v.get('asset_id')==reviews.get(s['shot_id'],{}).get('asset_id') and review_approved(state,s['shot_id'],reviews.get(s['shot_id'])) for s in state.get('shots',[])):return 'Exhausted candidate requires real review; final export is blocked'
    path=result.get('picture_lock_evidence_file')
    if not path or evidence_digest(path)!=result.get('picture_lock_evidence_sha256'):return 'Final rendered filename needs actual full-media review evidence'
    try:record=json.loads(Path(path).read_text(encoding='utf8'))
    except (OSError,ValueError):return 'Final review evidence is unavailable'
    if result.get('picture_lock_plan_id')!=p['plan_id'] or record.get('filename')!=filename or record.get('script_revision')!=state.get('script_revision') or not full_review_approved(record) or any(v not in {'pass','not_applicable'} for v in record.get('checks',{}).values()) or record.get('checks',{}).get('subtitles')!='pass':return 'Final file/version/picture/sound/subtitle review is not complete'
    return None

def validate_selection_patch(old_state,new_state,archive_root=None):
    from .production_sequence import pipeline_state,evidence_digest
    old=pipeline_state(old_state);new=pipeline_state(new_state)
    if old['plan_id']!=new['plan_id']:return
    for key,take in old.get('takes',{}).items():
        if not take.get('asset_id'):continue
        selected=new.get('takes',{}).get(key) or {}
        if int(selected.get('attempt',0))<int(take.get('attempt',0)):raise ValueError('Completed retake budget cannot be reset while preserving the same plan')
        if selected.get('asset_id')==take.get('asset_id'):continue
        path=selected.get('selection_evidence_file')
        if not path or evidence_digest(path)!=selected.get('selection_evidence_sha256'):raise ValueError('Best candidate may change only through evidence-bound promote()')
        if archive_root is not None and Path(archive_root).resolve() not in Path(path).resolve().parents:raise ValueError('Candidate selection proof is outside the current project archive')
        record=json.loads(Path(path).read_text(encoding='utf8'))
        if record.get('protocol')!=VERSION or record.get('promoted') is not True or record.get('old_asset_id')!=take['asset_id'] or record.get('new_asset_id')!=selected.get('asset_id') or record.get('shot_id')!=key or record.get('plan_id')!=old['plan_id'] or record.get('script_revision')!=old_state.get('script_revision'):raise ValueError('Candidate promotion proof does not match old/new selection')
        for probe in [record.get('old_program') or {},record.get('new_program') or {}]:
            if digest_file(probe.get('source_path'))!=probe.get('source_sha256') or digest_file(probe.get('metadata_path'))!=probe.get('metadata_sha256'):raise ValueError('Candidate source changed after comparison')
        ok,_=compare(record['old_review'],record['new_review'],record['old_program']['checks'],record['new_program']['checks'])
        if not ok:raise ValueError('Candidate does not strictly improve the verified comparison')

def list_entries(cap,sid,limit=20):
    if type(limit)is not int or not 1<=limit<=40:raise ValueError('Use a bounded candidate history limit')
    with ledger(cap) as db:
        rows=db.execute("SELECT id,payload FROM entries WHERE json_extract(payload,'$.session_id')=? ORDER BY rowid DESC LIMIT ?",(sid,limit)).fetchall()
    result=[]
    for key,raw in rows:
        record=json.loads(raw)
        if record.get('session_id')!=sid:continue
        result.append({'id':key,'kind':record.get('kind'),'shot_id':record.get('shot_id'),
            'asset_id':record.get('asset_id') or record.get('new_asset_id'),'old_asset_id':record.get('old_asset_id'),
            'attempt':record.get('attempt'),'promoted':record.get('promoted'),'reason':record.get('reason'),
            'scope':'Candidate history, never media approval'})
        if len(result)==limit:break
    return {'entries':result,'protocol':VERSION}
def read_entry(cap,sid,ident):
    with ledger(cap) as db:row=db.execute('SELECT payload FROM entries WHERE id=?',(ident,)).fetchone()
    record=json.loads(row[0]) if row else None
    if not record or record.get('session_id')!=sid:raise ValueError('Candidate evidence is not in the current session')
    return record
