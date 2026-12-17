"""Persistent local workflow. Only role execution runs outside write transactions."""
import hashlib
import json
import sqlite3
import threading
import time
import traceback
import uuid
from pathlib import Path
from contextlib import contextmanager
import ai

SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs(
 id TEXT PRIMARY KEY, req_id TEXT, title TEXT, goal TEXT, template TEXT, status TEXT, phase TEXT,
 max_calls INTEGER, call_count INTEGER, context_json TEXT, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS workflow_items(
 id TEXT PRIMARY KEY, run_id TEXT REFERENCES workflow_runs, code TEXT, title TEXT, scope TEXT,
 dep_codes_json TEXT, needs_prototype INTEGER, status TEXT, current_version INTEGER,
 created_at REAL, updated_at REAL, UNIQUE(run_id,code));
CREATE TABLE IF NOT EXISTS workflow_tasks(
 id TEXT PRIMARY KEY, run_id TEXT REFERENCES workflow_runs, item_id TEXT REFERENCES workflow_items,
 role TEXT, action TEXT, dedupe_key TEXT UNIQUE, input_refs_json TEXT, status TEXT, round INTEGER,
 output_json TEXT, error TEXT, created_at REAL, started_at REAL, finished_at REAL);
CREATE TABLE IF NOT EXISTS workflow_decisions(
 id TEXT PRIMARY KEY, run_id TEXT REFERENCES workflow_runs, kind TEXT, title TEXT, summary TEXT,
 payload_json TEXT, status TEXT, resolution_json TEXT, created_at REAL, resolved_at REAL);
CREATE TABLE IF NOT EXISTS workflow_artifacts(
 id TEXT PRIMARY KEY, run_id TEXT REFERENCES workflow_runs, item_id TEXT REFERENCES workflow_items,
 kind TEXT, version INTEGER, state TEXT, input_refs_json TEXT, title TEXT, content TEXT, meta_json TEXT,
 created_by TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS workflow_events(
 id TEXT PRIMARY KEY, run_id TEXT REFERENCES workflow_runs, item_id TEXT REFERENCES workflow_items,
 actor TEXT, event_type TEXT, summary TEXT, detail_json TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS task_queue ON workflow_tasks(status,created_at);
CREATE INDEX IF NOT EXISTS run_artifacts ON workflow_artifacts(run_id,item_id);
CREATE INDEX IF NOT EXISTS run_decisions ON workflow_decisions(run_id,status);
CREATE INDEX IF NOT EXISTS run_events ON workflow_events(run_id);
"""
ROLES = dict(intake='信息采集助手', knowledge_lookup='产品知识助手', analyze='需求分析师',
             design='产品设计师', prototype='原型设计师', qa_cases='产品验收助手',
             cross_review='产品验收助手', delivery_pack='研发协作助手', change_impact='需求分析师')
TEMPLATES = {
    'demo_small': ('INV-04','库存明细导出范围','按船号筛选，明确跨页导出条数',['仓库人员访谈']),
    'demo_tea': ('TEA-01','夏季新品「杨枝甘露」上市','月底上架芒果新品',
                 ['店长例会：月底上市','店员群聊：大杯 ¥18','区域经理：统一 ¥16'])
}
FROZEN = {'confirmed','delivering','waiting_evidence','live'}
now = time.time


def uid():
    return uuid.uuid4().hex


def dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, allow_nan=False)


def connect(path):
    db = sqlite3.connect(path)
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA foreign_keys=ON')
    return db


def rows(db, sql, *args):
    return [{(k[:-5] if k.endswith('_json') else k):
             (json.loads(v) if v and k.endswith('_json') else v) for k,v in dict(row).items()}
            for row in db.execute(sql, args)]


def one(db, sql, *args):
    result = rows(db, sql, *args)
    if not result:
        raise ValueError('记录不存在')
    return result[0]


def require(ok, message='操作与当前状态不符'):
    if not ok:
        raise ValueError(message)


def event(db, rid, kind, summary, detail=None, item=None, actor='需求管理员'):
    db.execute('INSERT INTO workflow_events VALUES(?,?,?,?,?,?,?,?)',
               (uid(),rid,item,actor,kind,summary,dump(detail or {}),now()))


def decision(db, rid, kind, title, summary, **payload):
    payload.setdefault('recommendation', summary)
    payload.setdefault('sources', run(db,rid)['context']['sources'])
    payload.setdefault('impact', '当前需求')
    payload.setdefault('consequence', '相关步骤暂停，等待决定')
    db.execute("INSERT INTO workflow_decisions VALUES(?,?,?,?,?,?,'pending',NULL,?,NULL)",
               (uid(),rid,kind,title,summary,dump(payload),now()))
    event(db,rid,kind,title)


def run(db, rid):
    return one(db,'SELECT * FROM workflow_runs WHERE id=?',rid)


def items(db, rid):
    return rows(db,"SELECT * FROM workflow_items WHERE run_id=? AND status!='deferred' ORDER BY rowid",rid)


def artifacts(db, rid, iid):
    return rows(db,"""SELECT * FROM workflow_artifacts WHERE run_id=? AND item_id IS ?
                       AND state IN ('draft','confirmed') ORDER BY rowid""",rid,iid)


def latest(records):
    # Historical confirmations remain immutable but never enter a new version's manifest.
    return list({a['kind']:a for a in records if a['kind'] not in ('delivery_pack','evidence')}.values())


def dispatch(db, rid, action, item=None, round_no=1, **extra):
    iid = item and item['id']
    refs = artifacts(db,rid,iid)
    if action == 'change_impact':
        refs = [a for i in items(db,rid)
                for a in latest(x for x in artifacts(db,rid,i['id']) if x['state']=='confirmed')]
    elif item:
        refs = latest(refs)
        if action!='delivery_pack':
            refs += artifacts(db,rid,None)
    inputs = dict(versions={a['id']:a['version'] for a in refs},
                  version=item and item['current_version'], **extra)
    key = f'{rid}:{iid}:{action}:{round_no}:' + hashlib.sha256(dump(inputs).encode()).hexdigest()
    db.execute("""INSERT INTO workflow_tasks VALUES(?,?,?,?,?,?,?,'queued',?,NULL,NULL,?,NULL,NULL)
                ON CONFLICT(dedupe_key) DO NOTHING""",
               (uid(),rid,iid,ROLES[action],action,key,dump(inputs),round_no,now()))


def valid(db,t):
    refs = t['input_refs']
    if t['item_id'] and not db.execute('SELECT 1 FROM workflow_items WHERE id=? AND current_version=?',
                                      (t['item_id'],refs['version'])).fetchone():
        return False
    return all(db.execute("""SELECT 1 FROM workflow_artifacts WHERE id=? AND version=?
                             AND state IN ('confirmed','draft')""",(k,v)).fetchone()
               for k,v in refs['versions'].items())


def state(db, rid):
    r = run(db,rid)
    if r['status'] in ('cancelled','paused'):
        return
    pending = rows(db,"SELECT title FROM workflow_decisions WHERE run_id=? AND status='pending'",rid)
    batch = items(db,rid)
    active = rows(db,"SELECT role FROM workflow_tasks WHERE run_id=? AND status IN ('running','queued')",rid)
    if pending:
        status, phase = 'waiting_decision', pending[0]['title']
    elif active:
        status, phase = 'running', '、'.join(dict.fromkeys(t['role'] for t in active))
    elif batch and all(i['status']=='live' for i in batch):
        status, phase = 'completed','全部上线'
    elif batch and all(i['status'] in ('live','waiting_evidence') for i in batch):
        status, phase = 'waiting_external','等待上线凭证'
    else:
        status, phase = 'paused','输入已失效，请核对'
    db.execute('UPDATE workflow_runs SET status=?,phase=?,updated_at=? WHERE id=?',(status,phase,now(),rid))


def update_item(db, item, status):
    item['status'] = status
    db.execute('UPDATE workflow_items SET status=?,updated_at=?,current_version=? WHERE id=?',
               (status,now(),item['current_version'],item['id']))


def create_items(db,rid,specs):
    for s in specs:
        db.execute("INSERT INTO workflow_items VALUES(?,?,?,?,?,?,?,'designing',1,?,?)",
                   (uid(),rid,s['code'],s['title'],s['scope'],dump(s['dep_codes']),s['needs_prototype'],now(),now()))
    for i in items(db,rid):
        dispatch(db,rid,'design',i)


def confirm_card(db,rid):
    batch = items(db,rid)
    ready = {i['code']:i['current_version'] for i in batch if i['status']=='awaiting_confirm'}
    old = rows(db,"SELECT * FROM workflow_decisions WHERE run_id=? AND kind='artifact_confirm' AND status='pending'",rid)
    if old and old[0]['payload']['versions']==ready:
        return
    if old:
        db.execute("UPDATE workflow_decisions SET status='superseded',resolved_at=? WHERE id=?",(now(),old[0]['id']))
    if ready and (old or not any(i['status'] in ('designing','reviewing') for i in batch)):
        decision(db,rid,'artifact_confirm','确认成果','交叉评审通过，请核对当前版本和依赖',
                 versions=ready,options=['批量确认','单项退回'],impact=list(ready))


def revise(db,i,feedback):
    db.execute("UPDATE workflow_artifacts SET state='rejected' WHERE item_id=? AND state='draft' AND kind!='delivery_pack'",(i['id'],))
    i['current_version'] += 1
    update_item(db,i,'designing')
    dispatch(db,i['run_id'],'design',i,feedback=feedback)


def artifact(db,t,kind,content,meta=None):
    iid = t['item_id']
    version = db.execute('SELECT COALESCE(MAX(version),0)+1 FROM workflow_artifacts WHERE run_id=? AND item_id IS ? AND kind=?',
                         (t['run_id'],iid,kind)).fetchone()[0]
    db.execute("UPDATE workflow_artifacts SET state='superseded' WHERE item_id=? AND kind=? AND state='draft'",(iid,kind))
    db.execute('INSERT INTO workflow_artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
               (uid(),t['run_id'],iid,kind,version,'confirmed' if kind=='evidence' else 'draft',
                dump(t['input_refs']),kind+' v'+str(version),content,dump(meta or {}),t['role'],now()))


def advance(db,t,out):
    rid,action,n = t['run_id'],t['action'],t['round']
    i = one(db,'SELECT * FROM workflow_items WHERE id=?',t['item_id']) if t['item_id'] else None
    feedback = t['input_refs'].get('feedback','')
    for kind in ('intake','knowledge','prd','rules','prototype','test_cases','delivery_pack'):
        if kind in out:
            artifact(db,t,kind,out[kind])
    if action in ('intake','knowledge_lookup'):
        if len(artifacts(db,rid,None))==2:
            dispatch(db,rid,'analyze')
    elif action=='analyze':
        artifact(db,t,'analysis',out['analysis'],out)
        if out['conflicts'] or out['split'] or len(out['items'])>1:
            decision(db,rid,'scope_and_conflict','核定范围与冲突',out['analysis'],**out,
                     impact=[s['title'] for s in out['items']],consequence='未确定分工前无法进入设计')
        else:
            event(db,rid,'scope','无阻塞，自动进入单项设计')
            create_items(db,rid,out['items'])
    elif action=='design':
        update_item(db,i,'reviewing')
        if i['needs_prototype']:
            dispatch(db,rid,'prototype',i,n,feedback=feedback)
        else:
            event(db,rid,'skip_prototype',i['code']+' 按范围跳过原型',item=i['id'])
        dispatch(db,rid,'qa_cases',i,n,feedback=feedback)
    elif action in ('prototype','qa_cases'):
        kinds = {a['kind'] for a in artifacts(db,rid,i['id']) if a['state']=='draft'}
        if 'test_cases' in kinds and ('prototype' in kinds or not i['needs_prototype']):
            dispatch(db,rid,'cross_review',i,n,feedback=feedback)
    elif action=='cross_review':
        artifact(db,t,'review','通过' if out['passed'] else '\n'.join(out['issues']),out)
        if out['passed']:
            update_item(db,i,'awaiting_confirm')
        elif n<2:
            event(db,rid,'rework',i['code']+' 自动返工',out,i['id'])
            target = 'design' if '产品设计师' in out['return_to_roles'] or not i['needs_prototype'] else 'prototype'
            if target=='design':
                db.execute("""UPDATE workflow_artifacts SET state='superseded' WHERE item_id=?
                              AND kind IN ('prototype','test_cases') AND state='draft'""",(i['id'],))
            dispatch(db,rid,target,i,n+1,feedback=feedback+' '+'；'.join(out['issues']))
        else:
            update_item(db,i,'proposed')
            decision(db,rid,'rework_escalation',i['code']+' 两轮未通过','请补充修改要求',
                     code=i['code'],impact=i['title'],issues=out['issues'],diff=feedback,options=['重新设计'])
        confirm_card(db,rid)
    elif action=='delivery_pack':
        event(db,rid,'delivery_draft',i['code']+' 交付草稿已生成，未外发',item=i['id'])
        update_item(db,i,'waiting_evidence')
    elif action=='change_impact':
        require(set(out['affected_codes']) <= {x['code'] for x in items(db,rid)},'变更编号无效')
        decision(db,rid,'change_request','中途变更',t['input_refs']['change'],**out,
                 recommendation=out['impact'],sources=[t['input_refs']['source']],
                 options=['adjust_current','next_version','defer'],versions=t['input_refs']['versions'])


class Scheduler:
    def __init__(self,path,max_workers=2,provider=None):
        self.path = Path(path)
        self.path.parent.mkdir(exist_ok=True,parents=True)
        self.max_workers = max_workers
        self.provider = provider
        self.wake = threading.Event()
        self.shutdown = threading.Event()
        self.threads = []
        with self.tx() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def tx(self,write=True):
        db = connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
        finally:
            db.close()

    def start(self):
        if self.threads:
            return
        self.shutdown.clear()
        with self.tx() as db:
            db.execute("UPDATE workflow_tasks SET status='queued',started_at=NULL WHERE status='running'")
        for _ in range(self.max_workers):
            thread = threading.Thread(target=self.worker,daemon=True)
            thread.start()
            self.threads.append(thread)
        self.wake.set()

    def stop(self):
        self.shutdown.set()
        self.wake.set()
        for thread in self.threads:
            thread.join()
        self.threads.clear()

    def create_run(self,title='',goal='',req_id='',template='custom',sources=None,max_calls=24,needs_prototype=True):
        if template in TEMPLATES:
            req_id,title,goal,sources = TEMPLATES[template]
        require(isinstance(title,str) and title.strip() and isinstance(goal,str),'请输入需求标题')
        require(type(max_calls)==int and 0<max_calls<=100000 and isinstance(req_id,str)
                and template in (*TEMPLATES,'custom') and type(needs_prototype)==bool,'参数无效')
        rid = uid()
        context = dict(sources=sources or [goal or title],needs_prototype=needs_prototype)
        with self.tx() as db:
            db.execute("INSERT INTO workflow_runs VALUES(?,?,?,?,?,'running','采集与查档',?,0,?,?,?)",
                       (rid,req_id or rid[:8],title,goal,template,max_calls,dump(context),now(),now()))
            event(db,rid,'start','启动自动推进')
            dispatch(db,rid,'intake')
            dispatch(db,rid,'knowledge_lookup')
        self.wake.set()
        return rid

    def overview(self):
        with self.tx(False) as db:
            runs = rows(db,"""SELECT id,title,status,phase,updated_at,
               (SELECT count(*) FROM workflow_decisions WHERE run_id=r.id AND status='pending') pending_count,
               (SELECT count(*) FROM workflow_items WHERE run_id=r.id AND status='live') live_count,
               (SELECT count(*) FROM workflow_items WHERE run_id=r.id AND status!='deferred') total_count
               FROM workflow_runs r ORDER BY updated_at DESC""")
            return dict(runs=runs,pending_count=sum(r['pending_count'] for r in runs))

    def get_run(self,rid):
        with self.tx(False) as db:
            r = run(db,rid)
            for name in ('items','artifacts','events','decisions','tasks'):
                r[name] = rows(db,f'SELECT * FROM workflow_{name} WHERE run_id=? ORDER BY rowid',rid)
            r['live_count'] = sum(i['status']=='live' for i in r['items'])
            r['total_count'] = sum(i['status']!='deferred' for i in r['items'])
            r['human_decisions'] = sum(d['status']=='resolved' for d in r['decisions'])
            r['auto_reworks'] = sum(e['event_type']=='rework' for e in r['events'])
            return r

    def claim(self):
        with self.tx() as db:
            tasks = rows(db,"""SELECT t.* FROM workflow_tasks t JOIN workflow_runs r ON r.id=t.run_id
                        WHERE t.status='queued' AND r.status IN ('running','waiting_decision')
                        ORDER BY t.created_at,t.rowid LIMIT 1""")
            if not tasks:
                return
            t = tasks[0]
            rid = t['run_id']
            r = run(db,rid)
            if not valid(db,t):
                self.stale(db,t,None)
                state(db,rid)
                return
            if not t['output'] and r['call_count']>=r['max_calls']:
                db.execute("UPDATE workflow_runs SET status='paused',phase='预算用完',updated_at=? WHERE id=?",(now(),rid))
                decision(db,rid,'budget_pause','追加调用预算','预算已用完，追加后继续',options=['追加调用'])
                return
            db.execute("UPDATE workflow_tasks SET status='running',started_at=? WHERE id=?",(now(),t['id']))
            db.execute('UPDATE workflow_runs SET call_count=call_count+?,updated_at=? WHERE id=?',
                       (int(not t['output']),now(),rid))
            batch = items(db,rid)
            context = {k:r[k] for k in ('template','title','goal','req_id')}
            context.update(r['context'],**t['input_refs'])
            context.update(round=t['round'],items=batch,
                           item=next((i for i in batch if i['id']==t['item_id']),None),
                           artifacts=rows(db,"""SELECT id,kind,version,content,item_id,state FROM workflow_artifacts
                               WHERE run_id=? AND state IN ('draft','confirmed') ORDER BY rowid""",rid))
            context['artifacts'] = [a for a in context['artifacts'] if a['id'] in context['versions']]
            return t,context

    @staticmethod
    def stale(db,t,out):
        db.execute("UPDATE workflow_tasks SET status='stale',output_json=?,finished_at=? WHERE id=?",
                   (dump(out),now(),t['id']))
        event(db,t['run_id'],'stale','已隔离过期结果 '+t['action'],item=t['item_id'])

    def finish(self,t,out,error=None):
        rid = t['run_id']
        with self.tx() as db:
            r = run(db,rid)
            if r['status']=='cancelled' or not valid(db,t):
                self.stale(db,t,out)
            elif error:
                db.execute("UPDATE workflow_tasks SET status='failed',error=?,finished_at=? WHERE id=?",
                           (error,now(),t['id']))
                db.execute("UPDATE workflow_runs SET status='paused',phase='任务失败，恢复可重试',updated_at=? WHERE id=?",(now(),rid))
                event(db,rid,'failed',error,item=t['item_id'])
            elif r['status']=='paused':
                db.execute("UPDATE workflow_tasks SET status='queued',output_json=? WHERE id=?",(dump(out),t['id']))
            else:
                db.execute("UPDATE workflow_tasks SET status='done',output_json=?,finished_at=? WHERE id=?",
                           (dump(out),now(),t['id']))
                event(db,rid,'done',t['action']+' · 第 '+str(t['round'])+' 轮',item=t['item_id'],actor=t['role'])
                advance(db,t,out)
            state(db,rid)
        self.wake.set()

    def worker(self):
        while not self.shutdown.is_set():
            try:
                job = self.claim()
                if job:
                    t,c = job
                    try:
                        result = t['output'] or ai.execute_role_task(t['role'],t['action'],c,self.provider)
                        self.finish(t,result)
                    except Exception as e:
                        self.finish(t,None,str(e) if isinstance(e,ValueError) else '任务异常 '+type(e).__name__)
                    continue
            except Exception:
                traceback.print_exc()
            self.wake.wait(.5)
            self.wake.clear()

    def control(self,rid,action):
        with self.tx() as db:
            r = run(db,rid)
            require(r['status'] not in ('completed','cancelled'))
            if action=='cancel':
                db.execute("UPDATE workflow_tasks SET status='cancelled',finished_at=? WHERE run_id=? AND status='queued'",(now(),rid))
                db.execute("UPDATE workflow_decisions SET status='superseded',resolved_at=? WHERE run_id=? AND status='pending'",(now(),rid))
                status,phase = 'cancelled','已取消'
            elif action=='pause':
                require(r['status']!='paused')
                status,phase = 'paused','手动暂停'
            else:
                require(action=='resume' and r['status']=='paused')
                require(not db.execute("SELECT 1 FROM workflow_decisions WHERE run_id=? AND kind='budget_pause' AND status='pending'",(rid,)).fetchone(),'请先追加预算')
                db.execute("UPDATE workflow_tasks SET status='queued',error=NULL,finished_at=NULL WHERE run_id=? AND status='failed'",(rid,))
                status,phase = 'running','恢复'
            db.execute("UPDATE workflow_runs SET status=?,phase=?,updated_at=? WHERE id=?",(status,phase,now(),rid))
            event(db,rid,action,phase,actor='PM')
            state(db,rid)
        self.wake.set()

    def submit_change(self,rid,text,source='PM'):
        with self.tx() as db:
            require(run(db,rid)['status'] in ('running','waiting_external','waiting_decision') and text.strip())
            require(any(i['status'] in FROZEN for i in items(db,rid)),'请先确认成果')
            require(not db.execute("""SELECT 1 FROM workflow_tasks WHERE run_id=? AND action='change_impact'
                       AND status IN ('queued','running') UNION ALL SELECT 1 FROM workflow_decisions
                       WHERE run_id=? AND kind='change_request' AND status='pending'""",(rid,rid)).fetchone(),'请先处理已有变更')
            dispatch(db,rid,'change_impact',change=text,source=source,request_id=uid())
            event(db,rid,'change',text,source,actor='PM')
            state(db,rid)
        self.wake.set()

    def record_evidence(self,rid,item_code,channel,summary,proof):
        with self.tx() as db:
            require(run(db,rid)['status'] in ('running','waiting_external','waiting_decision'))
            i = one(db,'SELECT * FROM workflow_items WHERE run_id=? AND code=?',rid,item_code)
            require(i['status']=='waiting_evidence' and all(isinstance(x,str) and x.strip() for x in (channel,summary,proof)),
                    '请提供上线渠道、摘要和凭证')
            refs = {a['id']:a['version'] for a in artifacts(db,rid,i['id']) if a['kind']=='delivery_pack'}
            artifact(db,dict(run_id=rid,item_id=i['id'],role='PM',input_refs=dict(versions=refs)),
                     'evidence',summary+' · '+proof,dict(channel=channel,proof=proof))
            update_item(db,i,'live')
            event(db,rid,'live',item_code+' · '+channel+' · '+summary,item=i['id'],actor='PM')
            state(db,rid)

    def resolve_decision(self,rid,did,resolution):
        with self.tx() as db:
            d = one(db,"SELECT * FROM workflow_decisions WHERE id=? AND run_id=? AND status='pending'",did,rid)
            kind,p = d['kind'],d['payload']
            choice = resolution.get('choice')
            r = run(db,rid)
            require(r['status']=='waiting_decision' or (kind=='budget_pause' and r['status']=='paused'))
            db.execute("UPDATE workflow_decisions SET status='resolved',resolution_json=?,resolved_at=? WHERE id=?",
                       (dump(resolution),now(),did))
            batch = {i['code']:i for i in items(db,rid)}
            if kind=='budget_pause':
                add = resolution['add_calls']
                require(type(add)==int and 0<add<=100000)
                db.execute("UPDATE workflow_runs SET status='running',max_calls=max_calls+? WHERE id=?",(add,rid))
            elif kind=='scope_and_conflict':
                require(not p['options'] or choice in p['options'],'请选择冲突处理方案')
                db.execute('UPDATE workflow_runs SET context_json=? WHERE id=?',(dump(dict(r['context'],choice=choice)),rid))
                create_items(db,rid,p['items'])
            elif kind=='artifact_confirm':
                yes = set(resolution.get('confirm',[]))
                no = resolution.get('reject',{})
                require(isinstance(no,dict) and (yes or no) and not yes.intersection(no),'请选择确认项或填写退回意见')
                for code in yes.union(no):
                    i = batch[code]
                    require(i['status']=='awaiting_confirm' and i['current_version']==p['versions'][code])
                    if code in yes:
                        require(all(dep in yes or batch[dep]['status'] in FROZEN for dep in i['dep_codes']),
                                '请先确认上游依赖或将其一起勾选')
                    else:
                        require(isinstance(no[code],str) and no[code].strip(),'请填写退回意见')
                for code in yes:
                    i = batch[code]
                    db.execute("UPDATE workflow_artifacts SET state='confirmed' WHERE item_id=? AND state='draft' AND kind!='delivery_pack'",(i['id'],))
                    update_item(db,i,'delivering')
                    dispatch(db,rid,'delivery_pack',i,feedback=next(a['content'] for a in latest(artifacts(db,rid,i['id'])) if a['kind']=='rules'))
                for code,reason in no.items():
                    revise(db,batch[code],reason)
                confirm_card(db,rid)
            elif kind=='rework_escalation':
                require(resolution['feedback'].strip())
                revise(db,batch[p['code']],resolution['feedback'])
            elif kind=='change_request':
                require(choice in p['options'])
                if choice=='adjust_current':
                    for code in p['affected_codes']:
                        i = batch[code]
                        require(i['status'] in FROZEN or i['status']=='awaiting_confirm','请等受影响项完成评审')
                        revise(db,i,d['summary'])
                    confirm_card(db,rid)
                else:
                    if choice=='defer':
                        require(resolution.get('reason','').strip(),'请填写暂缓原因或条件')
                    event(db,rid,'backlog' if choice=='next_version' else 'defer',d['summary'],dict(p,**resolution),actor='PM')
            event(db,rid,'decision',d['title'],resolution,actor='PM')
            state(db,rid)
        self.wake.set()
