"""Authorized, searchable source dialogue. Never a live project or approval store."""
from pathlib import Path
import sqlite3,json,hashlib,re,time,datetime
VERSION='director-conversation-source-v1'
NOTICE='历史对话仅是来源资料。旧用户消息可能是讨论或已被更新；助手结论未自动验证。当前用户要求、已确认剧本/决策版本和工作台实际回执控制制作。检索不恢复历史任务，不改变剧情、选片或审核。'
class SourceMemory:
 def __init__(self,home):self.root=Path(home)/'director-conversation-memory'
 def manifest(self):
  p=self.root/'manifest.json'
  if not p.is_file():return None
  m=json.loads(p.read_text(encoding='utf8'));a=m.get('authorization') or {};q=a.get('quote','')
  if m.get('version')!=VERSION or m.get('authorized_by')!='user' or not q or hashlib.sha256(q.encode()).hexdigest()!=a.get('quote_sha256'):
   raise ValueError('Conversation import lacks intact user authorization')
  db=self.root/'corpus.sqlite3'
  if not db.is_file() or hashlib.sha256(db.read_bytes()).hexdigest()!=m.get('database_sha256'):raise ValueError('Imported conversation database hash mismatch')
  return m
 def connect(self):
  if not self.manifest():raise ValueError('No authorized conversation memory installed')
  db=sqlite3.connect((self.root/'corpus.sqlite3').resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row;return db
 def status(self):
  try:m=self.manifest()
  except (ValueError,OSError,json.JSONDecodeError) as e:return {'status':'unavailable','error':str(e),'advisory_only':True}
  return {'status':'ready' if m else 'not_configured','version':VERSION,'related_threads':m.get('related_threads',0) if m else 0,'messages':m.get('message_count',0) if m else 0,'manifest_sha256':hashlib.sha256((self.root/'manifest.json').read_bytes()).hexdigest() if m else None,'advisory_only':True,'notice':NOTICE}
 def context(self):
  s=self.status()
  if s['status']=='not_configured':return ''
  return '\n授权历史来源记忆（查经验用director_memory_search/lessons，查原文用director_memory_read；不用旧聊天状态替代实际回执）：'+json.dumps(s,ensure_ascii=False)
 @staticmethod
 def verify(row):
  if hashlib.sha256(row['text'].encode()).hexdigest()!=row['text_sha256']:raise ValueError('Memory message content hash mismatch')
 def search(self,query,limit=6,thread_id=None,role=None):
  if not isinstance(query,str) or not 2<=len(query.strip())<=200 or not 1<=limit<=10:raise ValueError('Use 2-200 characters of specific source keywords and limit 1-10')
  terms=query.strip().lower().split();where=['instr(lower(text),?)>0' for t in terms];values=list(terms)
  if thread_id:where.append('thread_id=?');values.append(thread_id)
  if role:
   if role not in ('user','assistant'):raise ValueError('Invalid source role')
   where.append('role=?');values.append(role)
  db=self.connect()
  try:
   rows=db.execute('SELECT * FROM messages WHERE '+' AND '.join(where)+" ORDER BY timestamp DESC LIMIT ?",[*values,limit]).fetchall();result=[]
   for row in rows:
    self.verify(row);meta=json.loads(db.execute('SELECT metadata FROM threads WHERE thread_id=?',(row['thread_id'],)).fetchone()[0]);text=row['text'];pos=max(0,text.lower().find(terms[0]));start=max(0,pos-100)
    result.append({'message_id':row['id'],'thread_id':row['thread_id'],'source_title_excerpt':meta.get('source_title','')[:160],'timestamp':row['timestamp'],'role':row['role'],'category':row['category'],'source_line':row['source_line'],'excerpt':text[start:start+650],'text_sha256':row['text_sha256'],'historical_only':True,'read_with':'director_memory_read'})
   return {'matches':result,'notice':NOTICE,'no_model_inference':True}
  finally:db.close()
 def read(self,message_id,offset=0,length=4000):
  if not isinstance(message_id,str) or not re.fullmatch(r'[0-9a-f]{32}',message_id) or offset<0 or not 1<=length<=6000:raise ValueError('Invalid source message/page')
  db=self.connect()
  try:
   row=db.execute('SELECT * FROM messages WHERE id=?',(message_id,)).fetchone()
   if not row:raise ValueError('Message is not in the user-authorized director corpus')
   self.verify(row);metadata=json.loads(db.execute('SELECT metadata FROM threads WHERE thread_id=?',(row['thread_id'],)).fetchone()[0]);text=row['text']
   return {'message_id':row['id'],'thread_id':row['thread_id'],'source_title':metadata.get('source_title'),'source_line':row['source_line'],'timestamp':row['timestamp'],'role':row['role'],'category':row['category'],'text':text[offset:offset+length],'offset':offset,'total_chars':len(text),'next_offset':offset+length if offset+length<len(text) else None,'text_sha256':row['text_sha256'],'notice':NOTICE}
  finally:db.close()
 def lessons(self,query='',limit=5):
  if not 1<=limit<=8 or len(query)>200:raise ValueError('Invalid lesson query')
  manifest=self.manifest()
  if not manifest:return {'lessons':[],'notice':NOTICE}
  filename=self.root/'validated-lessons.json'
  if not filename.is_file():return {'lessons':[],'notice':NOTICE}
  if hashlib.sha256(filename.read_bytes()).hexdigest()!=manifest.get('lessons_sha256'):raise ValueError('Verified workflow lessons hash mismatch')
  data=json.loads(filename.read_text(encoding='utf8'));terms=query.lower().split();selected=[]
  for lesson in data.get('lessons',[]):
   searchable=json.dumps(lesson,ensure_ascii=False).lower()
   if terms and not any(term in searchable for term in terms):continue
   valid=True
   for evidence in lesson.get('validation_evidence',[]):
    path=Path(evidence['path']).resolve()
    if self.root not in path.parents or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=evidence['sha256']:valid=False;break
   code_root=self.root.parent.parent/'director_v2'
   for name,digest in (lesson.get('required_code') or {}).items():
    code=(code_root/name).resolve()
    if code_root.resolve() not in code.parents or not code.is_file() or hashlib.sha256(code.read_bytes()).hexdigest()!=digest:valid=False;break
   if valid and lesson.get('status')=='host_verified' and lesson.get('validation_evidence') and lesson.get('required_code'):selected.append(lesson)
  return {'lessons':selected[:limit],'scope':'Verified host workflow behavior only, not film quality or current render status','notice':NOTICE}
 def issues(self,query='',limit=6):
  if not isinstance(query,str) or len(query)>200 or not 1<=limit<=10:raise ValueError('Invalid historical issue query')
  manifest=self.manifest();path=self.root/'historical-issues.json'
  if not manifest or not path.is_file():return {'issues':[],'notice':NOTICE}
  if hashlib.sha256(path.read_bytes()).hexdigest()!=manifest.get('issues_sha256'):raise ValueError('Historical issue snapshot hash mismatch')
  doc=json.loads(path.read_text(encoding='utf8'));terms=query.lower().split();rows=[]
  for item in doc.get('issues',[]):
   if terms and not all(t in json.dumps(item,ensure_ascii=False).lower() for t in terms):continue
   rows.append(item)
  return {'issues':rows[:limit],'matches':len(rows),'captured_at':doc.get('captured_at'),'scope':'Historical checkpoint claims only; reverify against current tools/receipts/media before changing work','notice':NOTICE}
 def planning_context(self):
  verified=self.lessons(limit=5);selected=[];chars=0
  for lesson in verified['lessons']:
   row={'id':str(lesson.get('id',''))[:80],'rule':str(lesson.get('rule',''))[:450],'scope':'verified workflow only, not media approval'}
   size=len(json.dumps(row,ensure_ascii=False))
   if chars+size>1800:break
   selected.append(row);chars+=size
  return {'lessons':selected,'scope':'Bounded host-verified workflow guidance; live project and evidence remain authoritative'}
 @property
 def cases_path(self):return self.root/'learning-candidates.sqlite3'
 def search_cases(self,query,limit=3):
  """Return bounded, tagged case records; pending lessons stay visibly unverified."""
  if not isinstance(query,str) or len(query)>200 or not 1<=limit<=3:raise ValueError('Invalid case query/limit')
  path=self.cases_path
  if not path.is_file():return {'cases':[],'matches':0,'query':query,'scope':'tagged episodic cases; no matching cases means unknown'}
  normalized=query.lower().replace('桌子高度','桌高').replace('桌面高度','桌高').replace('高度不一致','不一致')
  terms=[]
  for token in ('桌高','穿帮','构图漂移','补拍失败','身份不一致','光线不一致','背景不一致','机位不一致'):
   if token in normalized:terms.append(token)
  terms=list(dict.fromkeys(terms))
  if not terms:return {'cases':[],'matches':0,'query':query,'scope':'tagged episodic cases; query contained no recognized issue tags'}
  db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
  try:
   exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cases'").fetchone()
   if not exists:return {'cases':[],'matches':0,'query':query,'scope':'tagged episodic cases; case table is not installed'}
   where=' OR '.join('issue_tags LIKE ?' for _ in terms)
   rows=db.execute('SELECT * FROM cases WHERE status IN (\'verified\',\'pending\') AND ('+where+') ORDER BY CASE status WHEN \'verified\' THEN 0 ELSE 1 END, created_at DESC LIMIT ?',[*('%'+term+'%' for term in terms),limit]).fetchall()
   result=[dict(row) for row in rows]
   return {'cases':result,'matches':len(result),'query':query,'matched_tags':terms,'scope':'verified records are factual case records; pending records are hypotheses and never hard rules'}
  finally:db.close()
 def insert_case(self,record):
  """Idempotently append a fact-bounded case to the existing learning database."""
  if not isinstance(record,dict):raise ValueError('Case record must be an object')
  allowed=('project_tag','scene_tag','issue_tags','problem','solution','reason','result','source','evidence_version','status')
  values={key:record.get(key) for key in allowed}
  for key in ('project_tag','issue_tags','problem','solution'):
   if not isinstance(values[key],str) or not values[key].strip():raise ValueError(f'Missing case field: {key}')
  if values['status'] not in ('verified','pending'):raise ValueError('Invalid case status')
  for key in allowed:
   if key!='status' and values[key] is None:values[key]='unknown'
   elif isinstance(values[key],str):values[key]=values[key].strip()[:4000] or 'unknown'
  source_key=str(record.get('idempotency_key') or (values['source']+'\n'+values['problem']+'\n'+values['solution']))
  ident=str(record.get('id') or ('case-'+hashlib.sha256(source_key.encode('utf8')).hexdigest()[:24]))
  created=record.get('created_at') or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')
  path=self.cases_path
  if not path.is_file():raise ValueError('Case database is not installed')
  with sqlite3.connect(path,timeout=10) as db:
   exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cases'").fetchone()
   if not exists:raise ValueError('Case table is not installed')
   db.execute('INSERT OR IGNORE INTO cases(id,project_tag,scene_tag,issue_tags,problem,solution,reason,result,source,evidence_version,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
    (ident,values['project_tag'],values['scene_tag'],values['issue_tags'],values['problem'],values['solution'],values['reason'],values['result'],values['source'],values['evidence_version'],values['status'],created))
   inserted=db.execute('SELECT changes()').fetchone()[0]==1
  return {'id':ident,'inserted':inserted,'status':values['status']}
 def candidates(self,sid,limit=6):
  if not 1<=limit<=10:raise ValueError('Invalid candidate limit')
  self.manifest();path=self.root/'learning-candidates.sqlite3'
  if not path.is_file():return {'candidates':[],'scope':'current session; unverified proposals only'}
  db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
  try:
   rows=[]
   for ident,raw in db.execute('SELECT id,record FROM candidates ORDER BY rowid DESC'):
    record=json.loads(raw)
    if record.get('session_id')!=sid:continue
    rows.append({'candidate_id':ident,**record})
    if len(rows)>=limit:break
   return {'candidates':rows,'scope':'current session; unverified proposals only; no automatic rule activation'}
  finally:db.close()
 def feedback(self,sid,source_message_ids,failure,proposed_change,evidence):
  if not isinstance(source_message_ids,list) or not isinstance(failure,str) or not isinstance(proposed_change,str) or not isinstance(evidence,str) or len(evidence)>3000 or not failure.strip() or not proposed_change.strip() or len(failure)>2000 or len(proposed_change)>2000 or len(source_message_ids)>12:raise ValueError('Invalid learning candidate')
  for ident in source_message_ids:self.read(ident,length=1)
  if not self.manifest():raise ValueError('No authorized conversation memory installed')
  record={'session_id':sid,'source_message_ids':source_message_ids,'failure':failure,'proposed_change':proposed_change,'evidence':evidence,'status':'needs_verification','created_at':time.time(),'cannot_change_project_or_approval':True}
  ident=hashlib.sha256(json.dumps({k:v for k,v in record.items() if k!='created_at'},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
  with sqlite3.connect(self.root/'learning-candidates.sqlite3') as db:
   db.execute('CREATE TABLE IF NOT EXISTS candidates(id TEXT PRIMARY KEY, record TEXT NOT NULL)');db.execute('INSERT OR IGNORE INTO candidates VALUES(?,?)',(ident,json.dumps(record,ensure_ascii=False)))
  return {'candidate_id':ident,'status':'needs_verification','no_automatic_rule_activation':True}
