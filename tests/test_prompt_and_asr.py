import json
from director_v2.production_sequence import raw_video_args,prepare_source_video_args,CLEAN_FOOTAGE,LEGACY_CLEAN_FOOTAGE
from director_v2.audio_review import audio_contract_check,dialogue_findings,normalize_spoken_text

def test_visual_action_and_quiet_sound_contract_are_preserved():
 shot={'shot_id':'s1','duration_s':3,'prompt_en':'At night she closes her eyes in a quiet rental room.','soundscape_en':'Silence, perhaps a very faint, slow exhale.','dialogue':'','characters':[{'asset_id':'cast1'}]};state={'cast':[{'asset_id':'cast1'}]}
 args=raw_video_args(shot,state)
 assert args['prompt']==shot['prompt_en'] and args['shots'][0]['action']==shot['prompt_en']
 assert args['soundscape'].startswith(shot['soundscape_en']) and 'No spoken dialogue' in args['soundscape']
 assert 'original dialogue' not in json.dumps(args)
 assert sum(CLEAN_FOOTAGE in str(value) for value in (args['prompt'],args['style'],args['shots'][0]['action'],args['shots'][0]['forbidden_shortcuts']))==1

def test_new_retake_strips_only_shared_policy_preserving_specific_repair():
 action='Complete the full roll away from camera. No visible face.'
 original={'prompt':action+' '+LEGACY_CLEAN_FOOTAGE,'style':'Live-action '+LEGACY_CLEAN_FOOTAGE,'soundscape':'Spoken Chinese: 再睡五分钟。','shots':[{'action':action+' '+LEGACY_CLEAN_FOOTAGE,'forbidden_shortcuts':'No second person. '+LEGACY_CLEAN_FOOTAGE}]}
 result=prepare_source_video_args(original)
 assert result['shots'][0]['action']==action and result['soundscape']==original['soundscape']
 assert 'No second person.' in result['shots'][0]['forbidden_shortcuts']
 assert LEGACY_CLEAN_FOOTAGE in original['prompt']
 assert prepare_source_video_args(result)==result

def test_canonical_asr_preserves_meaning_and_repeat_detection():
 evidence={'status':'transcribed','transcript':'再睡五分鐘。','signal':{'status':'measured','audible':True,'clipped_fraction':0}}
 contract={'required_dialogue':['再睡五分钟。']}
 assert audio_contract_check(evidence,contract)=='pass'
 assert normalize_spoken_text('再睡五分鐘。')==normalize_spoken_text('再睡五分钟。')
 assert audio_contract_check({**evidence,'transcript':'再睡十五分钟。'},contract)=='unknown'
 repeat={**evidence,'transcript':'再睡五分鐘。再睡五分钟。','segments':[]}
 assert audio_contract_check(repeat,contract)=='unknown'
 assert dialogue_findings(repeat,contract)[0]['status']=='fail'

def test_formal_edit_gate_rejects_unknown_required_motion(monkeypatch):
    import director_v2.production_sequence as production
    monkeypatch.setattr(production,'review_matches',lambda *args:True)
    state={'shots':[{'shot_id':'s','continuous_action':True}]}
    detector={'passed':True,'checks':{'picture':'pass','audio':'pass','continuous_action':'unknown'}}
    assert not production.review_approved(state,'s',detector)
    assert not production.review_approved(state,'s',{**detector,'checks':{**detector['checks'],'continuous_action':'fail'}})
    assert production.review_approved(state,'s',{**detector,'checks':{**detector['checks'],'continuous_action':'pass'}})

def test_repeat_aborted_planner_preserves_defect_and_continues_other_shot(tmp_path,monkeypatch):
    import asyncio
    import director_v2.production_sequence as production
    from test_production_sequence import setup
    d,store,wb,tid=setup(tmp_path)
    async def run():
        catalog=await wb.tools()
        for _ in range(6):await production.advance(d,tid,catalog)
        reviews=store.get(tid)['result']['shot_reviews']
        for key in ('s0','s1'):
            receipt=d.capabilities.archive_result('s','failed-review',json.dumps({'asset_id':reviews[key]['asset_id']}))
            reviews[key]={**reviews[key],'passed':False,'hard_failure':True,'evidence_file':receipt['path'],'evidence_sha256':receipt['sha256']}
        d.update(tid,shot_reviews=reviews)
        calls=[]
        async def abort(*args):
            calls.append(args[2]['asset_id']);raise RuntimeError('HTTP 500: prediction aborted, token repeat limit reached')
        monkeypatch.setattr('director_v2.media_review.plan_repair',abort)
        assert await production.advance(d,tid,catalog)
        assert await production.advance(d,tid,catalog)
        state=d.capabilities.project_read('s')['state']
        assert calls==[reviews['s0']['asset_id'],reviews['s1']['asset_id']]
        assert state['deferred_repairs']['s0']['status']=='needs_plan_revision'
        assert state['review_holds']['s0']['status']=='unknown'
        assert store.get(tid)['result']['shot_reviews']['s0']['passed'] is False
        assert len(wb.calls)==3 and store.get(tid)['phase']=='planning'
    asyncio.run(run())

def test_finishing_generation_preserves_other_concurrent_local_repair(tmp_path):
    import asyncio
    import director_v2.production_sequence as production
    from test_production_sequence import setup
    d,store,wb,tid=setup(tmp_path)
    async def run():
        catalog=await wb.tools()
        await production.advance(d,tid,catalog)
        original=wb.call
        async def completing(name,args):
            receipt=await original(name,args)
            p=d.capabilities.project_read('s');pipe=production.pipeline_state(p['state'])
            # Inject an external legacy repair snapshot, bypassing the new native
            # promote guard only inside this race fixture.
            changed=d.capabilities.merge(p['state'],{'production_pipeline':{'takes':{'s0':{**pipe['takes']['s0'],'asset_id':'registered-local-repair','local_repair_evidence':'actual-archived-evidence'}}}})
            with d.capabilities.db() as db:
                db.execute('UPDATE projects SET revision=?,state=? WHERE session_id=?',(p['revision']+1,__import__('json').dumps(changed),'s'))
            return receipt
        wb.call=completing
        assert await production.advance(d,tid,catalog)
        pipe=production.pipeline_state(d.capabilities.project_read('s')['state'])
        assert pipe['takes']['s0']['asset_id']=='registered-local-repair'
        assert pipe['takes']['s0']['local_repair_evidence']=='actual-archived-evidence'
        assert pipe['takes']['s1']['asset_id']=='clip2'
    asyncio.run(run())
