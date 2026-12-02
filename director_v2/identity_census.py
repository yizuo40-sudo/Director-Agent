"""Visible-person census: uncertainty cannot certify absence of cast clones."""
from copy import deepcopy
VERSION='visible-person-census-v1'

def enforce(result,times,references,minimum_counts=None):
    out=deepcopy(result);checks=out.setdefault('checks',{});rows=out.get('observations') or [];gaps=[];duplicates=[]
    for at in times:
        row=next((r for r in rows if isinstance(r,dict) and isinstance(r.get('at_seconds'),(int,float)) and abs(r['at_seconds']-at)<.05),None)
        people=row.get('people') if row else None;count=row.get('visible_people') if row else None
        if not isinstance(people,list) or not isinstance(count,int) or isinstance(count,bool) or count<0 or count!=len(people):
            gaps.append({'at_seconds':at,'reason':'Missing/inconsistent census of all visible people, not just moving foreground lead.'});continue
        lower=next((b['minimum'] for b in minimum_counts or [] if isinstance(b,dict) and isinstance(b.get('at_seconds'),(int,float)) and abs(b['at_seconds']-at)<.05 and isinstance(b.get('minimum'),int)),0)
        if count<lower:gaps.append({'at_seconds':at,'reason':'Census omits people already directly observed in the bound supplemental frame.','observed_minimum':lower,'reported':count})
        named={}
        for person in people:
            if not isinstance(person,dict) or not isinstance(person.get('region'),str) or not person['region'].strip():
                gaps.append({'at_seconds':at,'reason':'Person has no grounded spatial region.'});continue
            relation=person.get('relation');ref=person.get('reference_id');visible=person.get('face_visible') is True
            if relation=='matches' and ref in references and visible:
                named.setdefault(ref,[]).append(person['region'])
            elif relation=='distinct' and visible:continue
            else:gaps.append({'at_seconds':at,'region':person['region'],'reason':'Face identity relative to supplied references is unresolved; same clothes alone are not a clone.'})
        duplicates.extend({'at_seconds':at,'reference_id':ref,'regions':regions} for ref,regions in named.items() if len(regions)>1)
    if duplicates:
        checks['identity']='fail';checks['picture']='fail'
        out.setdefault('findings',[]).append({'requirement':'No duplicated named character among all visible people','priority':'hard','status':'fail','times':sorted(set(d['at_seconds'] for d in duplicates)),'observed':duplicates,'expected':'One instance of each named character; screenplay-authorized distinct colleagues remain allowed','confidence':'high'})
    elif gaps and checks.get('identity')=='pass':checks['identity']='unknown'
    out['identity_census']={'protocol':VERSION,'status':'duplicates_observed' if duplicates else 'needs_evidence' if gaps else 'complete','gaps':gaps,'duplicates':duplicates,'limitations':'Sampled visual census only, not continuous action or full-film approval. Distinct authorized extras are allowed.'}
    return out

def recheck_required(state,shot_id,review):
    request=(state.get('identity_review_requests') or {}).get(shot_id) or {}
    from .production_sequence import pipeline_state,evidence_digest
    pipe=pipeline_state(state);take=pipe.get('takes',{}).get(shot_id) or {}
    if request.get('status')!='needs_census' or not take.get('asset_id') or any(request.get(k)!=v for k,v in {'asset_id':take['asset_id'],'plan_id':pipe['plan_id'],'script_revision':state.get('script_revision')}.items()):return False
    from .scene_reference import reference_for,evidence
    ref=reference_for(state,shot_id)
    if not ref or request.get('scene_reference_sha256')!=ref['evidence_sha256']:return False
    # Invalid/lost request evidence cannot be silently treated as cleared.
    sha,proof=evidence(request.get('evidence_file'))
    if not sha or sha!=request.get('evidence_sha256') or proof.get('asset_id')!=take['asset_id']:return True
    sha,reviewed=evidence((review or {}).get('evidence_file'))
    return not (sha and sha==(review or {}).get('evidence_sha256') and reviewed.get('asset_id')==take['asset_id'] and reviewed.get('identity_census',{}).get('protocol')==VERSION)
