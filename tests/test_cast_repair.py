import asyncio
import json
from pathlib import Path
import pytest
from director_v2.cast_request import requested_cast, role_record, extract_cast, collective_cast_request
from director_v2.service import DirectorService
from director_v2.task_store import TaskStore
from director_v2.workbench import ToolSpec

HISTORY = [{'role': 'assistant', 'content': '\n'.join(
    f'### {i}. {name}\n角色：{brief}' for i, (name, brief) in enumerate([
        ('Example Character', '女主，25岁，黑发白衬衣'), ('Example Partner', '男主，黑色西装'),
        ('Example Witness', '女同事，长卷发'), ('主管', '中年男性，短发灰西装')], 1))}]

class Kernel:
    def __init__(self, store):
        self.store = store
        self.calls = 0
    def plan(self, sid, msg, tool, tid, count):
        self.calls += 1
        people = [r for r in self.store.cast_contract(tid) if not r.get('existing_asset')]
        prompts = [f"Studio reference photograph of ONLY {r['alias']}, one person, consistent appearance." for r in people]
        args = {'prompts': prompts} if tool.name == 'generate_image_batch' else {'prompt': prompts[0]}
        return {**args, 'reference_asset_ids': ['wrong-previous-actor'], 'resolution': '1080p'}

class Workbench:
    def __init__(self):
        self.calls = []
        self.outcomes = {}
        self.known = {}
    async def tools(self):
        common = {'reference_asset_ids': {'type': 'array', 'items': {'type': 'string'}}, 'resolution': {'type': 'string'}}
        return {name: ToolSpec(name, name, schema) for name, schema in {
          'generate_image_batch': {'type': 'object', 'properties': {**common, 'prompts': {'type': 'array', 'items': {'type': 'string'}}}, 'required': ['prompts']},
          'generate_character_sheet': {'type': 'object', 'properties': {**common, 'prompt': {'type': 'string'}}, 'required': ['prompt']},
          'get_job': {'type': 'object', 'properties': {'prompt_id': {'type': 'string'}}},
          'list_assets': {}, 'promote_asset': {}}.items()}
    async def call(self, name, args):
        self.calls.append((name,args))
        if name.startswith('generate_'):
            prompts = args.get('prompts') or [args['prompt']]
            for i in range(len(prompts)):
                asset={'id': f'image-{i}', 'name':'中文名称', 'role':'candidate', 'kind':'image'}
                self.known[asset['id']]=asset
                self.outcomes[f'job-{i}']={'prompt_id':f'job-{i}','status':'done','assets':[asset]}
            if name=='generate_character_sheet':return self.outcomes['job-0']
            return {'status':'queued','queued':[{'index':i+1,'prompt_id':f'job-{i}'} for i in range(len(prompts))]}
        if name=='get_job':return self.outcomes[args['prompt_id']]
        if name=='list_assets':return {'assets':[self.known[args['query']]] if args['query'] in self.known else []}
        if name=='promote_asset':
            self.known[args['id']].update(role='approved',name=args['name'])
            return {'ok':True}
        raise AssertionError(name)

def setup(tmp_path):
    store=TaskStore(tmp_path/'tasks.db');store.save_history('s',HISTORY)
    wb=Workbench();kernel=Kernel(store)
    return store,kernel,wb,DirectorService(store,kernel,wb)

@pytest.mark.parametrize('message',[
    '挺好的，生成所有角色卡九宫图',
    '继续生成其余所有角色的九宫格角色卡，每人一张，不要拼图，不要把多个角色拼在同一张图里',
    '删除前面角色卡重新生成，每位角色单独一张九宫格，不要单图',
])
def test_chinese_cast_and_negated_collage(message):
    assert len(requested_cast(message,HISTORY))==4
    assert collective_cast_request(message)

def test_group_photo_stays_group_photo():
    assert requested_cast('把四个角色拍成同框合照',HISTORY)==[]

def test_english_heading_compatibility():
    h=[{'role':'assistant','content':'### 1. 林晚（Lin Wan）\n白衬衣\n### 2. 陈屿（Chen Yu）\n灰西装'}]
    assert [r['alias'] for r in requested_cast('生成所有角色，不要拼图',h)]==['Lin Wan','Chen Yu']

def test_four_jobs_mapping_chinese_names_and_no_foreign_refs(tmp_path):
    store,k,wb,s=setup(tmp_path)
    first=asyncio.run(s.handle('s','生成所有角色九宫格，每人一张','four'))
    assert first.task['phase']=='submitted'
    assert len(first.task['job_ids'])==4
    call=next(c for c in wb.calls if c[0]=='generate_image_batch')
    assert call[1]['reference_asset_ids']==[]
    assert all('Panel 9, BOTTOM RIGHT' in p for p in call[1]['prompts'])
    done=asyncio.run(s.resume(first.task['task_id']))
    assert done.task['phase']=='complete'
    mapping=done.task['result']['cast_mapping']
    assert [r['name'] for r in mapping]==['Example Character','Example Partner','Example Witness','主管']
    assert len({r['asset_id'] for r in mapping})==4
    assert all(a['name'].endswith(a['character_name']) for a in done.task['result']['assets'])
    assert '角色 Example Character → 素材 image-0' in done.text
    # A repeated task/resume does not submit four more images or change names.
    asyncio.run(s.resume(first.task['task_id']))
    assert len([c for c in wb.calls if c[0].startswith('generate_')])==1

def test_partial_failure_keeps_mapping_and_resume_only_missing(tmp_path):
    store,k,wb,s=setup(tmp_path)
    first=asyncio.run(s.handle('s','生成所有角色九宫格','partial'))
    wb.outcomes['job-3']={'status':'failed','assets':[]}
    failed=asyncio.run(s.resume(first.task['task_id']))
    assert failed.task['phase']=='failed'
    assert len(failed.task['result']['cast_mapping'])==3
    # Avoid test fake's image-0 reuse when the real service generates a new asset.
    wb.known={**wb.known}
    for e in failed.task['result']['cast_mapping']:
        asset=wb.known.pop(e['asset_id']);new='old-'+e['asset_id'];asset['id']=new
        wb.known[new]=asset;e['asset_id']=new
    store.transition(first.task['task_id'],'failed','failed',result=failed.task['result'])
    next_task=asyncio.run(s.handle('s','继续生成其余所有角色九宫格，跳过已完成的角色','missing'))
    assert next_task.task['phase']=='complete'
    assert next_task.task['tool_name']=='generate_character_sheet'
    assert len(next_task.task['result']['cast_mapping'])==4

def test_duplicate_output_ids_cannot_complete_cast(tmp_path):
    store,k,wb,s=setup(tmp_path)
    first=asyncio.run(s.handle('s','生成所有角色九宫格','duplicates'))
    wb.outcomes['job-3']['assets']=wb.outcomes['job-0']['assets']
    done=asyncio.run(s.resume(first.task['task_id']))
    assert done.task['phase']=='failed'
    assert '角色覆盖不完整' in done.task['error']

def test_model_cannot_collapse_cast_into_one_prompt(tmp_path):
    store,k,wb,s=setup(tmp_path)
    k.plan=lambda *args:{'prompts':['one collage of everyone']}
    reply=asyncio.run(s.handle('s','生成所有角色九宫格','collapse'))
    assert reply.task['phase']=='failed'
    assert not any(c[0].startswith('generate_') for c in wb.calls)

def test_explicit_multi_actor_reference_not_broadcast(tmp_path):
    store,k,wb,s=setup(tmp_path)
    task=s.admit_media('s','生成所有角色九宫格',source_asset_ids=['one-person'])
    reply=asyncio.run(s.execute_task(task['task_id']))
    assert reply.task['phase']=='failed'
    assert not any(c[0].startswith('generate_') for c in wb.calls)

def test_source_evidence_rejects_invented_cast():
    class Extractor:
        def complete(self,*args,**kwargs):return json.dumps({'characters':[{'name':'不存在','brief':'人物','source_quote':'虚构'}]},ensure_ascii=False)
    with pytest.raises(ValueError,match='原文证据'):
        extract_cast(Extractor(),'s','生成所有角色',HISTORY,'t')

def test_complete_prose_cast_without_english_aliases(tmp_path):
    store,k,wb,s=setup(tmp_path)
    source='Example Character穿白衬衣。Example Partner穿黑西装。Example Witness戴眼镜。主管穿灰西装。'
    store.save_history('s',[{'role':'assistant','content':source}])
    k.complete=lambda *a,**kw:json.dumps({'characters':[
        {'name':name,'brief':part,'source_quote':part} for name,part in zip(
            ['Example Character','Example Partner','Example Witness','主管'],source.rstrip('。').split('。'))]},ensure_ascii=False)
    first=asyncio.run(s.handle('s','挺好的，生成所有角色卡九宫图','prose'))
    assert first.task['phase']=='submitted'
    assert len(first.task['job_ids'])==4

def test_old_contract_gets_stable_ids_and_empty_contract_can_be_repaired(tmp_path):
    store=TaskStore(tmp_path/'tasks.db')
    task=store.create('s','image','角色')
    assert store.bind_cast_contract(task['task_id'],[])==[]
    contract=store.bind_cast_contract(task['task_id'],[{'name':'Example Character','alias':'Su Tang','brief':'白衬衣'}])
    assert contract[0]['character_id']==role_record('Example Character','')['character_id']
    assert store.bind_cast_contract(task['task_id'],[role_record('其他人','')])[0]['name']=='Example Character'

def test_character_layout_drops_conflicting_model_panel_script():
    from director_v2.image_standard import apply_standard
    value=apply_standard('generate_image_batch',{'prompts':['Only Alice in a white blouse. Grid cells: hand closeup; a second person.']},characters=True)
    assert 'hand closeup' not in value['prompts'][0]
    assert 'white blouse' in value['prompts'][0]

@pytest.mark.parametrize('mode',['auto','chat','image'])
def test_full_authorization_keeps_cast_host_validation(tmp_path,mode):
    from fastapi.testclient import TestClient
    from director_v2.api import create_app
    from director_v2.config import Settings
    store,k,wb,s=setup(tmp_path)
    store.create('s','image','seed')
    store.set_authorization_mode('s','full_authorized')
    def forbidden(*a,**kw):raise AssertionError('Native tool loop bypassed cast accounting')
    k.director_turn=forbidden
    k.close=lambda:None
    settings=Settings(tmp_path,'http://127.0.0.1:1/v1','fake','local','http://127.0.0.1:2/mcp',None)
    app=create_app(settings,store,k,wb,gpu_busy_probe=lambda:False)
    # No lifespan means unrelated pending seed tasks are not resumed.
    client=TestClient(app)
    response=client.post('/api/chat',json={'session_id':'s','message':'继续生成其余所有角色九宫格，每人一张','mode':mode})
    assert response.status_code==200,response.text
    assert response.json()['route']=='image'
    assert response.json()['task']['kind']=='image'

def test_actual_incident_requests_are_collective():
    path=Path(__file__).resolve().parents[2]/'affected-tasks.json'
    if not path.exists():pytest.skip('private incident fixture not shipped')
    tasks=json.loads(path.read_text(encoding='utf8'))
    assert all(collective_cast_request(t['instruction']) for t in tasks if t['kind']=='image')

def test_real_blank_grid_is_rejected_and_only_that_role_is_requeued(tmp_path):
    from director_v2.sheet_quality import inspect_sheet
    output=Path(__file__).resolve().parents[4]/'outputs'/'导演角色修复验收'
    bad=output/'Example Character_e6c271be3630.png';good=output/'主管_3577f9a01a32.png'
    if not bad.exists():pytest.skip('private render evidence not shipped')
    assert inspect_sheet(bad.read_bytes())['empty_cells']==[9]
    assert inspect_sheet(good.read_bytes())['ok']
    assert not inspect_sheet((output/'Example Witness_1ddf6e09cad3.png').read_bytes())['grid_ok']
    assert not inspect_sheet((output/'Example Character_23ef132ebdc1.png').read_bytes())['grid_ok']
    store,k,wb,s=setup(tmp_path)
    async def image(asset_id):return (bad if asset_id=='image-0' else good).read_bytes(),'image/png'
    wb.image=image
    task=asyncio.run(s.handle('s','生成所有角色九宫格','blank-grid'))
    result=asyncio.run(s.resume(task.task['task_id']))
    assert result.task['phase']=='failed'
    child=store.get(result.task['result']['repair_task_id'])
    assert child['phase']=='ready'
    assert len(child['tool_args']['prompts'])==1
    assert len([r for r in store.cast_contract(child['task_id']) if r.get('existing_asset')])==3
    # Persistent quality failures cannot generate forever.
    for attempt in (1,2):
        asyncio.run(s.execute_task(child['task_id']))
        failed=asyncio.run(s.resume(child['task_id']))
        assert failed.task['phase']=='failed'
        if attempt==1:
            child=store.get(failed.task['result']['repair_task_id'])
        else:
            assert not failed.task['result'].get('repair_task_id')
            assert '两次补拍上限' in failed.task['error']
