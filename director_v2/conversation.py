"""Source-backed conversational decisions, separate from production jobs."""
from __future__ import annotations
import json
import re
import time
import hashlib
from jsonschema import validate
from .routing import classify_director

SCHEMA = {"type":"object","required":["intent","execute","goal_kind","summary","reply","updates"],
 "properties":{
  "intent":{"enum":["discuss","revise","start","resume","pause","status","clarify"]},
  "execute":{"type":"boolean"},"goal_kind":{"enum":["project","image","video"]},
  "target_task_id":{"type":["string","null"]},
  "summary":{"type":"string"},"reply":{"type":"string"},
  "updates":{"type":"array","maxItems":20,"items":{"type":"object",
   "required":["key","value","status","quote"],"properties":{
    "key":{"type":"string","minLength":1,"maxLength":100},"value":{"type":"string","maxLength":2000},
    "status":{"enum":["confirmed","tentative","withdrawn"]},"quote":{"type":"string","minLength":1},
    "adopted_quote":{"type":"string"}}}}}}

PROMPT = """你是导演的对话理解与项目记忆层。本次只理解新消息，不执行制作，不声称已经拍摄。
结合当前已确认设定、最近对话和任务状态判断用户本次是在讨论、提出假设、正式修改、要求开拍、续做、暂停、问进度或必须澄清。
完整授权不等于每条聊天都是开拍。讨论“如果/要不要/你觉得/能不能这样”默认是探讨；“能帮我制作第一集吗”可表达真实请求，要看语境，不按问号或关键词机械分类。引用剧本中的“开始/停”不是用户操作命令。
“开始制作第一集/就按刚才确定的拍/开拍吧”结合前文继承故事、人物、素材和最新已确认改动；不能重建故事。“先别拍，改为六岁”是暂停并修改。“以后/等我说开始再拍”不是当前开拍。
返回严格JSON：intent(discuss/revise/start/resume/pause/status/clarify), execute(本条是否要求现在执行制作), goal_kind(project/image/video), summary(本条要求与范围), reply(直接面向用户的讨论答复或修改确认，不谎称执行), updates(设定变化数组)。
updates每项：key(稳定的具体字段，如角色.女儿.年龄，沿用已存在键), value(新值), status(confirmed/tentative/withdrawn), quote(支持这项变化的本条用户逐字引文)。没有变更用[]。探索方案保存tentative，不覆盖confirmed；正式纠正同一个key覆盖旧值，保留来源。撤回明确用withdrawn。
用户明确采纳你上条建议时，可带adopted_quote引用最近assistant逐字内容；quote仍必须引用本条用户的采纳原话。没有明确采纳不能把你的建议写成用户决定。不要因缺少可从历史找到的资料而要求用户重贴。
execute只能在start/resume或用户明确要求立即应用于制作的revise时为true。暂停/问进度/单纯讨论/只改剧本不能触发或恢复媒体制作。已有任务继续执行期间普通提问不等于取消；明确暂停才停止下一步提交。
target_task_id填应当续做的当前事实中的真实task_id；独立新任务填null。不要把另做一张图或另一集错误续接到旧整集任务。
goal_kind：完整第一集、整集或全片制作必须是project；只有独立单个视频素材才是video；图片素材才是image。丰富两集剧本同时拍第一集，属于project，不能用单视频生成完成来关闭整集。
"""

class ConversationMemory:
    def __init__(self, reliability):
        self.reliability=reliability
        self.capabilities=reliability.capabilities
        with reliability.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS conversation_decisions(id INTEGER PRIMARY KEY,session_id TEXT,created REAL,source TEXT,decision TEXT)")

    def state(self,sid):
        confirmed={};tentative={};last=None
        with self.reliability.db() as db:
            rows=db.execute("SELECT id,source,decision FROM conversation_decisions WHERE session_id=? ORDER BY id",(sid,)).fetchall()
        for ident,source,raw in rows:
            decision=json.loads(raw);last={"id":ident,"intent":decision['intent'],"summary":decision['summary']}
            for update in decision['updates']:
                key=update['key'];entry={**update,'decision_id':ident,'source':source}
                if update['status']=='confirmed':confirmed[key]=entry;tentative.pop(key,None)
                elif update['status']=='withdrawn':confirmed.pop(key,None);tentative.pop(key,None)
                else:tentative[key]=entry
        return {'confirmed':confirmed,'tentative':tentative,'last_request':last}

    def context(self,sid,limit=4500):
        state=self.state(sid)
        if not state['last_request']:return ''
        reference=self.capabilities.archive_result(sid,'conversation-memory',json.dumps(state,ensure_ascii=False))
        view={k:{key:{'value':v['value'],'decision_id':v['decision_id']} for key,v in list(state[k].items())[-30:]} for k in ('confirmed','tentative')}
        text=json.dumps(view,ensure_ascii=False)
        if len(text)>limit:
            view={k:{key:{'value':v['value'][:100],'decision_id':v['decision_id']} for key,v in list(state[k].items())[-15:]} for k in ('confirmed','tentative')}
        while len(json.dumps(view,ensure_ascii=False))>limit and any(view.values()):
            bucket='tentative' if view['tentative'] else 'confirmed'
            view[bucket].pop(next(iter(view[bucket])))
        return '\n用户决策记忆（confirmed为已确认、tentative仅讨论；最新确认覆盖旧剧本同字段，制作前同步当前项目版本）：'+json.dumps({'decisions':view,'latest':state['last_request'],'full_memory':reference},ensure_ascii=False)

    def accept(self,sid,message,history,answer):
        content=str(answer.get('content') or '').strip()
        match=re.search(r'\{[\s\S]*\}',content)
        decision=json.loads(match.group() if match else content)
        validate(decision,SCHEMA)
        if decision['execute'] and classify_director(message,has_story=True).kind=='project':
            decision['goal_kind']='project'  # Conservative delivery scope, not permission to start.
        if decision['execute'] and decision['intent'] not in {'start','resume','revise'}:
            raise ValueError('Non-production intent cannot authorize execution')
        assistant=[str(m.get('content') or '') for m in history[-12:] if m.get('role')=='assistant' and not m.get('tool_calls')]
        for update in decision['updates']:
            if update['quote'] not in message:
                raise ValueError('Memory change lacks an exact current-user source')
            adopted=update.get('adopted_quote')
            if adopted and not any(adopted in text for text in assistant):
                raise ValueError('Adopted proposal is absent from the actual conversation')
        prior=self.state(sid)['confirmed']
        changed=any((u['status']=='confirmed' and prior.get(u['key'],{}).get('value')!=u['value'])
                    or (u['status']=='withdrawn' and u['key'] in prior) for u in decision['updates'])
        source=self.capabilities.archive_result(sid,'user-request',json.dumps({'message':message},ensure_ascii=False))
        with self.reliability.db() as db:
            cursor=db.execute('INSERT INTO conversation_decisions(session_id,created,source,decision) VALUES(?,?,?,?)',(sid,time.time(),source['path'],json.dumps(decision,ensure_ascii=False)))
            decision['decision_id']=cursor.lastrowid
        if changed:
            for attempt in range(3):
                current=self.capabilities.project_read(sid)
                try:
                    self.capabilities.project_write(sid,current['revision'],{
                        'change_sequence':f"conversation-{decision['decision_id']}",
                        'latest_user_change':{'decision_id':decision['decision_id'],'summary':decision['summary'],'source':source}})
                    break
                except ValueError:
                    if attempt==2:raise
        # Preserve explicit user corrections as traceable case facts. Generalized
        # lessons remain pending until separately verified; this never changes rules.
        correction=re.search(r'不对|错了|不是.{0,30}(?:应该|而是)|应该改成|改成|别再|不要再|前面.{0,20}(?:不对|错|穿帮)',message)
        if correction:
            try:
                from .source_memory import SourceMemory
                project=self.capabilities.project_read(sid)
                previous=next((str(m.get('content') or '').strip() for m in reversed(history)
                               if m.get('role')=='assistant' and not m.get('tool_calls') and str(m.get('content') or '').strip()),'unknown')
                tags=[]
                for tag,needles in {'桌高穿帮':('桌高','桌子高度','脖子高度'),'构图漂移':('构图','机位'),'用户纠正':('不对','错了','应该','改成','别再','不要再')}.items():
                    if any(term in message for term in needles):tags.append(tag)
                ident='user-correction-'+hashlib.sha256((sid+'\n'+message).encode('utf8')).hexdigest()[:24]
                version_binding={'source_sha':'unknown','shot_id':str(project['state'].get('current_shot_id') or 'unknown'),
                    'script_version':str(project['state'].get('script_version') or project['state'].get('script_revision') or 'unknown'),
                    'board_version':str(project['state'].get('board_version') or 'unknown'),
                    'predicate_id':'unknown','tool_version':'unknown'}
                SourceMemory(self.capabilities.home).insert_case({'id':ident,'idempotency_key':ident,
                    'project_tag':str(project['state'].get('episode') or project['state'].get('title') or 'unknown'),
                    'scene_tag':str(project['state'].get('scene_id') or 'unknown'),
                    'issue_tags':','.join(tags or ['用户纠正']),'problem':previous,
                    'solution':message,'reason':'unknown','result':'用户纠正已记录；实际效果待验证',
                    'source':f"session:{sid};decision:{decision.get('decision_id','unknown')};exact_user_quote:{message}",
                    'evidence_version':json.dumps({'binding':version_binding,'project_revision':project['revision']},ensure_ascii=False,sort_keys=True),
                    'status':'verified'})
            except Exception as exc:
                try:self.reliability.audit(sid,{'case_memory_write':'unknown','reason':f'{type(exc).__name__}: {exc}'})
                except Exception:pass
        return decision
