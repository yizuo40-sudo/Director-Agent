"""Reuse only exact receipt-bound QA copies; preserve files and unknown operations."""
import hashlib,json
from pathlib import Path
VERSION='audio-inspection-reuse-v2'

def digest(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def legacy_evidence(cap,sid,args,target,sha):
    prefix=hashlib.sha256(b'audio-evidence').hexdigest()[:8]
    for p in cap.record_root(sid).glob(prefix+'-*.json'):
        try:
            raw=p.read_bytes();actual=hashlib.sha256(raw).hexdigest()
            if p.stem!=prefix+'-'+actual[:32]:continue
            r=json.loads(raw)
            if r.get('source_asset_id')==args['asset_id'] and r.get('inspection_file')==target.name and r.get('source_sha256')==sha and r.get('source_offset_seconds',0)==args.get('start_seconds',0):return {'file':str(p),'sha256':actual}
        except (OSError,ValueError):continue
    return None

async def ensure(director,sid,args,params,target,*,root_override=None):
    root=root_override or 'audio-inspection:'+args['asset_id'];canonical=json.dumps(params,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    with director.reliability.db() as db:
        rows=db.execute('SELECT intent,state,result FROM operations WHERE session_id=? AND root_id=? AND name=? AND args=? ORDER BY created',(sid,root,'create_edit_timeline',canonical)).fetchall()
    known=[(intent,json.loads(raw)) for intent,state,raw in rows if state=='acknowledged' and raw]
    if known:
        old_intent,receipt=known[0]
        if not target.is_file():
            if root_override:return {'status':'unknown','reason':'Bounded replacement QA copy is missing; no repeated reconstruction.'}
            if Path(receipt.get('output_file','')).resolve()!=target.resolve():return {'status':'unknown','reason':'Missing QA receipt output path mismatch; no recovery.'}
            key=hashlib.sha256(canonical.encode()).hexdigest()[:12]
            replacement=target.with_name(target.stem+'_recovery_'+key+'.mp4')
            replacement_params={**params,'output_filename':replacement.name}
            recovered=await ensure(director,sid,args,replacement_params,replacement,root_override='audio-inspection-recovery:'+args['asset_id']+':'+key)
            if recovered['status']=='ready':return {**recovered,'inspection_file':replacement.name,'missing_prior_copy':str(target),'prior_receipt_intent':old_intent,'recovery_scope':'One protected CPU QA reconstruction from original asset; old receipts and original video retained.'}
            return recovered
        actual=digest(target)
        if Path(receipt.get('output_file','')).resolve()!=target.resolve():return {'status':'unknown','reason':'QA receipt output path mismatch.'}
        binding=receipt.get('audio_inspection_binding') or {}
        legacy=None
        if binding:
            if binding.get('file_sha256')!=actual or binding.get('asset_id')!=args['asset_id'] or binding.get('parameters')!=params:return {'status':'unknown','reason':'QA copy changed or source/interval binding differs; no overwrite or audio conclusion.'}
        else:
            legacy=legacy_evidence(director.capabilities,sid,args,target,actual)
            if not legacy:return {'status':'unknown','reason':'Legacy QA copy lacks matching actual audio evidence SHA; reconcile without overwriting.'}
        verified={**receipt,'audio_inspection_binding':{'protocol':VERSION,'asset_id':args['asset_id'],'parameters':params,'file_sha256':actual},'reused_receipt_intent':old_intent,'reconciliation_evidence':legacy}
        director.reliability.acknowledge(old_intent,verified)
        for intent,state,raw in rows:
            if state=='unknown':director.reliability.acknowledge(intent,{**verified,'reconciled_exact_prior_output':True})
        return {'status':'ready','file_sha256':actual,'reused':True,'receipt_intent':old_intent}
    if target.exists():return {'status':'unknown','reason':'Existing QA output has no exact acknowledged source/interval receipt; preserve it, no overwrite.'}
    if any(state=='unknown' for _,state,_ in rows):return {'status':'unknown','reason':'Prior QA receipt remains unknown; no repeat submission.'}
    intent,status,saved=director.reliability.reserve(sid,root,'create_edit_timeline',params,'audio-probe')
    if status!='new':return {'status':'unknown','reason':'Inspection receipt unknown or output missing; reconcile without repeating edit.','intent_id':intent}
    receipt=await director.workbench.call('create_edit_timeline',params)
    if not target.is_file() or Path(receipt.get('output_file','')).resolve()!=target.resolve():return {'status':'unknown','reason':'QA edit result/output mismatch; original intent stays unknown.','intent_id':intent}
    actual=digest(target);verified={**receipt,'audio_inspection_binding':{'protocol':VERSION,'asset_id':args['asset_id'],'parameters':params,'file_sha256':actual}}
    director.reliability.acknowledge(intent,verified)
    return {'status':'ready','file_sha256':actual,'reused':False,'receipt_intent':intent}
