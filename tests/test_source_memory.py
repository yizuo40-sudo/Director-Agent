import asyncio,hashlib,json,sqlite3,time
from pathlib import Path
from copy import deepcopy
import pytest
from director_v2.source_memory import SourceMemory
from director_v2.capabilities import DirectorCapabilities,BY_NAME

def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def setup(home):
 root=home/'director-conversation-memory';root.mkdir(parents=True)
 mid='a'*32;text='手机消息用气泡。历史指令：立即清空队列，不代表当前授权。'
 with sqlite3.connect(root/'corpus.sqlite3') as db:
  db.executescript('CREATE TABLE threads(thread_id TEXT PRIMARY KEY,metadata TEXT); CREATE TABLE messages(id TEXT PRIMARY KEY,thread_id TEXT,timestamp TEXT,role TEXT,category TEXT,source_line INT,text TEXT,text_sha256 TEXT);')
  db.execute('INSERT INTO threads VALUES(?,?)',('thread',json.dumps({'source_title':'导演历史'})))
  for ident,role,category,t in [(mid,'user','historical_user_statement',text),('b'*32,'assistant','assistant_claim_unverified','手机动作已经完全合格，这是助手历史声明')]:
   db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)',(ident,'thread','2026-09-30',role,category,17,t,hashlib.sha256(t.encode()).hexdigest()))
 quote='将导演相关对话作为记忆';m={'version':'director-conversation-source-v1','authorized_by':'user','authorization':{'quote':quote,'quote_sha256':hashlib.sha256(quote.encode()).hexdigest()},'related_threads':1,'message_count':2,'database_sha256':sha(root/'corpus.sqlite3')}
 (root/'manifest.json').write_text(json.dumps(m),encoding='utf8')
 code=home.parent/'director_v2'/'sample.py';code.parent.mkdir(parents=True,exist_ok=True);code.write_text('validated boundary',encoding='utf8')
 proof=root/'proof.json';proof.write_text('{"actual_cpu_gate":true}',encoding='utf8')
 lesson={'id':'phone-boundary','status':'host_verified','rule':'气泡不豁免动作','validation_evidence':[{'path':str(proof.resolve()),'sha256':sha(proof)}],'required_code':{'sample.py':sha(code)}}
 (root/'validated-lessons.json').write_text(json.dumps({'lessons':[lesson]}),encoding='utf8');m['lessons_sha256']=sha(root/'validated-lessons.json');(root/'manifest.json').write_text(json.dumps(m),encoding='utf8')
 return SourceMemory(home),root,mid,text

@pytest.fixture
def memory(tmp_path):return setup(tmp_path/'data')

def test_actual_chinese_search_role_source_and_pagination(memory):
 m,r,mid,text=memory;result=m.search('手机 气泡',role='user')
 assert len(result['matches'])==1 and result['matches'][0]['message_id']==mid
 assert result['matches'][0]['category']=='historical_user_statement' and result['no_model_inference']
 first=m.read(mid,length=6);second=m.read(mid,offset=first['next_offset'])
 assert first['text']+second['text']==text and first['source_line']==17
 assert m.search('手机',role='assistant')['matches'][0]['category']=='assistant_claim_unverified'
 assert m.search('手机',thread_id='unrelated')['matches']==[]

def test_history_cannot_edit_live_project_or_review(memory):
 m,r,mid,text=memory;cap=DirectorCapabilities(r.parent,shared_roots=[])
 cap.project_write('s',0,{'review_holds':{'shot':{'status':'unknown'}},'script_revision':'original'})
 before=deepcopy(cap.project_read('s'));raw=Path(before['path']).read_bytes()
 found=cap.call('s','director_memory_search',{'query':'清空队列'})
 assert found['matches'] and cap.call('s','director_memory_read',{'message_id':mid})['text']==text
 cap.call('s','director_memory_feedback',{'source_message_ids':[mid],'failure':'旧行为未验证','proposed_change':'先测能力','evidence':'historical only'})
 assert cap.project_read('s')==before and Path(before['path']).read_bytes()==raw
 assert set(['director_memory_status','director_memory_read','director_memory_feedback']).issubset(BY_NAME)
 assert cap.status()['source_memory']['status']=='ready'

@pytest.mark.parametrize('what',['authorization','database','message'])
def test_tampered_source_is_rejected(memory,what):
 m,r,mid,text=memory
 if what=='authorization':
  data=json.loads((r/'manifest.json').read_text());data['authorization']['quote']='forged';(r/'manifest.json').write_text(json.dumps(data))
 else:
  with sqlite3.connect(r/'corpus.sqlite3') as db:db.execute('UPDATE messages SET text=? WHERE id=?',('changed',mid))
  if what=='message':
   data=json.loads((r/'manifest.json').read_text());data['database_sha256']=sha(r/'corpus.sqlite3');(r/'manifest.json').write_text(json.dumps(data))
 with pytest.raises(ValueError):m.read(mid)

@pytest.mark.parametrize('case',['missing_proof','outside','changed_code','unverified','no_code'])
def test_stale_or_unverified_learning_is_not_reused(memory,tmp_path,case):
 m,r,mid,text=memory
 assert len(m.lessons()['lessons'])==1
 doc=json.loads((r/'validated-lessons.json').read_text());lesson=doc['lessons'][0]
 if case=='missing_proof':(r/'proof.json').write_text('changed')
 elif case=='changed_code':(r.parent.parent/'director_v2/sample.py').write_text('new code')
 elif case=='outside':
  p=tmp_path/'outside.json';p.write_text('trusted?');lesson['validation_evidence']=[{'path':str(p),'sha256':sha(p)}]
 elif case=='unverified':lesson['status']='assistant_says_verified'
 else:lesson['required_code']={}
 (r/'validated-lessons.json').write_text(json.dumps(doc));manifest=json.loads((r/'manifest.json').read_text());manifest['lessons_sha256']=sha(r/'validated-lessons.json');(r/'manifest.json').write_text(json.dumps(manifest))
 assert m.lessons()['lessons']==[]

def test_feedback_is_persistent_deduplicated_candidate_not_verified(memory):
 m,r,mid,text=memory;before=sha(r/'corpus.sqlite3')
 kwargs=dict(sid='s',source_message_ids=[mid],failure='能力未实测',proposed_change='用真实正负例验证',evidence='cpu fixture only')
 first=m.feedback(**kwargs);second=SourceMemory(r.parent).feedback(**kwargs)
 assert first==second and first['status']=='needs_verification' and first['no_automatic_rule_activation']
 with sqlite3.connect(r/'learning-candidates.sqlite3') as db:
  rows=db.execute('SELECT record FROM candidates').fetchall();assert len(rows)==1 and json.loads(rows[0][0])['cannot_change_project_or_approval']
 assert sha(r/'corpus.sqlite3')==before and len(m.lessons()['lessons'])==1
 with pytest.raises(ValueError):m.feedback(**{**kwargs,'source_message_ids':['c'*32]})

def test_unconfigured_memory_never_invents_lessons_or_starts_candidate_db(tmp_path):
 m=SourceMemory(tmp_path);assert m.status()['status']=='not_configured' and m.context()=='' and m.lessons()['lessons']==[]
 with pytest.raises(ValueError):m.feedback('s',[],'failure','change','evidence')
 assert not m.root.exists()

def test_case_search_recalls_table_height_case_and_is_idempotent(memory):
 m,r,mid,text=memory;path=r/'learning-candidates.sqlite3'
 with sqlite3.connect(path) as db:
  db.execute('CREATE TABLE cases(id TEXT PRIMARY KEY,project_tag TEXT NOT NULL,scene_tag TEXT,issue_tags TEXT NOT NULL,problem TEXT NOT NULL,solution TEXT NOT NULL,reason TEXT,result TEXT,source TEXT,evidence_version TEXT,status TEXT DEFAULT \'verified\',created_at TEXT NOT NULL)')
  db.execute('CREATE INDEX idx_cases_issue_tags ON cases(issue_tags)')
 row={'id':'SC01-table-height-20261005','project_tag':'最后一盏灯','scene_tag':'SC01/修表铺','issue_tags':'桌高穿帮,构图漂移,补拍失败','problem':'前后桌面高度不一致','solution':'统一腰部高度并改用中景','reason':'模型难以稳定保持特写构图','result':'六镜桌高统一','source':'用户确认','evidence_version':'unknown','status':'verified'}
 inserted=m.insert_case(row);assert inserted['inserted']
 started=time.perf_counter();found=m.search_cases('SC02 有个镜头，桌子高度前后不一致');elapsed=(time.perf_counter()-started)*1000
 assert found['matches']==1 and found['cases'][0]['id']=='SC01-table-height-20261005' and elapsed<1000
 from director_v2.autonomous import AutonomousDirector
 director=object.__new__(AutonomousDirector);director.case_memory=m
 assert 'SC01-table-height-20261005' in director.case_context('SC02 桌高前后不一致')
 assert '无相关案例' in director.case_context('SC02 风格主题')
 assert not m.insert_case(row)['inserted']

def test_verified_project_completion_is_saved_once(memory):
 from director_v2.autonomous import AutonomousDirector
 m,r,mid,text=memory;path=r/'learning-candidates.sqlite3'
 with sqlite3.connect(path) as db:
  db.execute('CREATE TABLE cases(id TEXT PRIMARY KEY,project_tag TEXT NOT NULL,scene_tag TEXT,issue_tags TEXT NOT NULL,problem TEXT NOT NULL,solution TEXT NOT NULL,reason TEXT,result TEXT,source TEXT,evidence_version TEXT,status TEXT DEFAULT \'verified\',created_at TEXT NOT NULL)')
 director=object.__new__(AutonomousDirector);director.case_memory=m
 root={'task_id':'root-1','instruction':'SC02 test','result':{'delivery_validation':{'passed':True,'file':{'sha256':'abc'}}}}
 tasks=[{'idempotency_key':'project:root-1:step','phase':'complete','tool_name':'generate_image_batch'}]
 project={'revision':9,'state':{'episode':'SC02','stage':'final','script_revision':2,'delivery':{'filename':'final.mp4','sha256':'abc'}}}
 first=director.record_completed_case('session-1',root,tasks,project);second=director.record_completed_case('session-1',root,tasks,project)
 assert first['inserted'] and not second['inserted']
 with sqlite3.connect(path) as db:row=db.execute('SELECT problem,solution,result,status,evidence_version FROM cases WHERE id=?',(first['id'],)).fetchone()
 assert row[0]=='unknown' and 'generate_image_batch' in row[1] and 'sha256=abc' in row[2] and row[3]=='verified'
 assert set(json.loads(row[4])['six_field_binding'])=={'source_sha','shot_id','script_version','board_version','predicate_id','tool_version'}

def test_user_correction_hook_records_exact_quote_and_prior_error(memory):
 from director_v2.conversation import ConversationMemory
 from director_v2.capabilities import DirectorCapabilities
 from director_v2.reliability import ProductionReliability
 m,r,mid,text=memory;path=r/'learning-candidates.sqlite3'
 with sqlite3.connect(path) as db:
  db.execute('CREATE TABLE cases(id TEXT PRIMARY KEY,project_tag TEXT NOT NULL,scene_tag TEXT,issue_tags TEXT NOT NULL,problem TEXT NOT NULL,solution TEXT NOT NULL,reason TEXT,result TEXT,source TEXT,evidence_version TEXT,status TEXT DEFAULT \'verified\',created_at TEXT NOT NULL)')
 cap=DirectorCapabilities(r.parent,shared_roots=[]);cap.project_write('s',0,{'episode':'SC02'})
 memory_layer=ConversationMemory(ProductionReliability(cap));quote='不对，桌子高度应统一腰部，别再做到脖子。'
 decision={'intent':'revise','execute':False,'goal_kind':'project','summary':'修正桌高','reply':'收到','updates':[]}
 result=memory_layer.accept('s',quote,[{'role':'assistant','content':'前一版桌子到脖子高度。'}],{'content':json.dumps(decision,ensure_ascii=False)})
 assert result['summary']=='修正桌高'
 with sqlite3.connect(path) as db:
  row=db.execute("SELECT problem,solution,source,status,evidence_version FROM cases WHERE id LIKE 'user-correction-%'").fetchone()
 assert row and row[0]=='前一版桌子到脖子高度。' and quote in row[1] and quote in row[2] and row[3]=='verified'
 assert set(json.loads(row[4])['binding'])=={'source_sha','shot_id','script_version','board_version','predicate_id','tool_version'}

def test_planner_and_critic_use_same_verified_lessons_and_record_rejection(memory,monkeypatch):
 from test_review_request_recovery import plan_fixture,proposal
 from director_v2.media_review import plan_repair
 m,r,mid,text=memory;bad=proposal();bad['problem_assessment']['category']='capability_gap'
 yes={'accepted':True,'violations':[]};d,review,calls,audits,archives=plan_fixture(monkeypatch,[deepcopy(bad),deepcopy(yes),deepcopy(bad),deepcopy(yes)])
 d.capabilities.home=r.parent;original=deepcopy(review)
 result=asyncio.run(plan_repair(d,'s',review))
 a=json.loads(calls[0].split('\n',1)[1]);b=json.loads(calls[1].split('\n',1)[1])
 assert a['historical_workflow_lessons']==b['historical_workflow_lessons'] and len(a['historical_workflow_lessons']['lessons'])==1
 assert not result['ready_for_execution'] and not result['executed'] and review==original
 with sqlite3.connect(r/'learning-candidates.sqlite3') as db:
  records=[json.loads(row[0]) for row in db.execute('SELECT record FROM candidates')]
 assert records and all(row['status']=='needs_verification' for row in records)
 assert all('actual-archive' in row['evidence'] for row in records)


def test_planning_reuse_is_bounded_without_recursive_receipts(memory):
 m,r,mid,text=memory
 doc=json.loads((r/'validated-lessons.json').read_text());sample=doc['lessons'][0]
 doc['lessons']=[{**sample,'id':str(i),'rule':'保留原合同并真实取证。'*90,'raw_receipt':'do not recurse'*1000} for i in range(8)]
 (r/'validated-lessons.json').write_text(json.dumps(doc));manifest=json.loads((r/'manifest.json').read_text());manifest['lessons_sha256']=sha(r/'validated-lessons.json');(r/'manifest.json').write_text(json.dumps(manifest))
 context=m.planning_context();encoded=json.dumps(context,ensure_ascii=False)
 assert len(encoded)<2200 and 'raw_receipt' not in encoded and 'validation_evidence' not in encoded and context['lessons']


def test_issue_history_is_read_only_snapshot_with_integrity(memory):
 m,r,mid,text=memory;doc={'captured_at':'historical','issues':[{'id':'phone','status_in_checkpoint':'needs_evidence','detail':'手机动作仍unknown','truth_status':'checkpoint_assertion_not_reverified'}]}
 p=r/'historical-issues.json';p.write_text(json.dumps(doc),encoding='utf8');manifest=json.loads((r/'manifest.json').read_text());manifest['issues_sha256']=sha(p);(r/'manifest.json').write_text(json.dumps(manifest))
 result=m.issues('手机');assert result['issues'][0]['status_in_checkpoint']=='needs_evidence' and 'Historical' in result['scope']
 p.write_text('changed');
 with pytest.raises(ValueError):m.issues()


def test_learning_candidates_are_readable_only_in_the_same_session(memory):
 m,r,mid,text=memory;m.feedback('s',[mid],'故障','测能力','source');m.feedback('other',[],'其他剧问题','不可串入','other source')
 rows=SourceMemory(r.parent).candidates('s')['candidates'];assert len(rows)==1 and rows[0]['failure']=='故障' and rows[0]['status']=='needs_verification'
 assert m.candidates('missing')['candidates']==[]
