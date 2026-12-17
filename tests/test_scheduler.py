import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

import ai
import server
from scheduler import Scheduler


def pending(r,kind):
    return next((d for d in r['decisions'] if d['kind']==kind and d['status']=='pending'),None)


class LocalCase(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'test.db'
        for guard in (patch.object(ai,'CONFIG',self.path.with_suffix('.json')),patch.dict(os.environ)):
            guard.start()
            self.addCleanup(guard.stop)
        for key in list(os.environ):
            if key.startswith('COWORKER_AI_'):
                del os.environ[key]

    def serve(self,handler):
        http=ThreadingHTTPServer(('127.0.0.1',0),handler)
        http.address='127.0.0.1:'+str(http.server_port)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever,daemon=True).start()
        return http


class Workflows(LocalCase):
    def setUp(self):
        super().setUp()
        self.s=Scheduler(self.path)
        self.addCleanup(lambda:self.s.stop())

    def begin(self,template='demo_small',**kwargs):
        self.rid=self.s.create_run(template=template,**kwargs)
        self.s.start()

    def wait(self,test):
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            r=self.s.get_run(self.rid)
            if test(r):
                return r
            time.sleep(.025)
        self.fail((r['status'],r['phase'],[(t['action'],t['status'],t['error']) for t in r['tasks']]))

    def status(self,status):
        return self.wait(lambda r:r['status']==status)

    def decide(self,kind,**data):
        r=self.wait(lambda r:pending(r,kind))
        self.s.resolve_decision(self.rid,pending(r,kind)['id'],data)

    def confirm(self):
        r=self.wait(lambda r:pending(r,'artifact_confirm'))
        self.decide('artifact_confirm',confirm=list(pending(r,'artifact_confirm')['payload']['versions']))

    def launch(self,code):
        self.s.record_evidence(self.rid,code,'门店','版本生效','凭证 #123')

    def test_small(self):
        self.begin()
        r=self.status('waiting_decision')
        self.assertEqual([d['kind'] for d in r['decisions']],['artifact_confirm'])
        self.assertEqual(r['auto_reworks'],1)
        self.assertEqual([t['round'] for t in r['tasks'] if t['action']=='cross_review'],[1,2])
        with self.assertRaises(ValueError):
            self.launch('INV-04')
        self.confirm()
        r=self.status('waiting_external')
        self.assertEqual((r['live_count'],r['human_decisions']),(0,1))
        pack=r['artifacts'][-1]
        self.assertEqual((pack['kind'],pack['state']),('delivery_pack','draft'))
        self.assertTrue(pack['input_refs']['versions'])
        with self.assertRaises(ValueError):
            self.s.record_evidence(self.rid,'INV-04','渠道','时间','')
        self.launch('INV-04')
        self.assertEqual(self.status('completed')['live_count'],1)

    def tea(self):
        self.begin('demo_tea',max_calls=80)
        r=self.status('waiting_decision')
        self.assertEqual(len(pending(r,'scope_and_conflict')['payload']['items']),4)
        self.decide('scope_and_conflict',choice='¥18')
        r=self.status('waiting_decision')
        self.assertEqual(r['auto_reworks'],1)
        self.assertEqual(sum(e['event_type']=='skip_prototype' for e in r['events']),3)
        proto=[a for a in r['artifacts'] if a['kind']=='prototype']
        self.assertEqual({a['item_id'] for a in proto},{r['items'][2]['id']})
        self.assertIn('disabled',proto[-1]['content'])
        self.assertIn('¥18',proto[-1]['content'])
        return [i['code'] for i in r['items']]

    def test_tea_partial_dependency_and_change(self):
        codes=self.tea()
        with self.assertRaises(ValueError):
            self.decide('artifact_confirm',confirm=codes[1:3])
        self.decide('artifact_confirm',confirm=codes[:1])
        self.decide('artifact_confirm',confirm=codes[1:])
        base=self.status('waiting_external')
        frozen={a['id'] for a in base['artifacts'] if a['state']=='confirmed'}
        for choice in ('next_version','defer','adjust_current'):
            self.s.submit_change(self.rid,'增加零糖','试饮会')
            self.decide('change_request',choice=choice,reason='下月再评估')
            if choice!='adjust_current':
                self.assertEqual(self.status('waiting_external')['items'],base['items'])
        r=self.status('waiting_decision')
        self.assertEqual([i['current_version'] for i in r['items']],[2,1,2,1])
        self.assertEqual({a['id'] for a in r['artifacts'] if a['state']=='confirmed'},frozen)
        self.assertEqual(set(pending(r,'artifact_confirm')['payload']['versions']),set(codes[::2]))
        self.assertTrue(any('零糖' in a['content'] for a in r['artifacts'] if a['kind']=='prototype'))
        self.assertTrue({'defer','backlog'} <= {e['event_type'] for e in r['events']})
        self.confirm()
        final=self.status('waiting_external')
        revised={i['id'] for i in final['items'] if i['current_version']==2}
        for a in final['artifacts']:
            if a['kind']=='delivery_pack' and a['item_id'] in revised and a['state']=='draft':
                self.assertFalse(frozen.intersection(a['input_refs']['versions']))
                self.assertEqual(a['input_refs']['version'],2)

    def test_partial_evidence(self):
        codes=self.tea()
        self.confirm()
        self.status('waiting_external')
        for idx in (0,1,3):
            self.launch(codes[idx])
        r=self.status('waiting_external')
        self.assertEqual((r['live_count'],r['total_count']),(3,4))
        self.launch(codes[2])
        self.assertEqual(self.status('completed')['live_count'],4)

    def test_targeted_rejection(self):
        codes=self.tea()
        self.decide('artifact_confirm',confirm=codes[:3],reject={codes[3]:'补充签收步骤'})
        r=self.status('waiting_decision')
        self.assertEqual([i['current_version'] for i in r['items']],[1,1,1,2])
        self.assertTrue(any('补充签收步骤' in a['content'] for a in r['artifacts']))
        self.confirm()
        self.status('waiting_external')

    def test_rework_limit(self):
        class FailReview(ai.MockProvider):
            def generate(self,role,action,c):
                if action=='cross_review':
                    return dict(passed=False,issues=['遗漏空态'],return_to_roles=['产品设计师'])
                return super().generate(role,action,c)
        self.s.provider=FailReview()
        self.begin()
        r=self.status('waiting_decision')
        self.assertIsNotNone(pending(r,'rework_escalation'))
        self.assertEqual(max(t['round'] for t in r['tasks']),2)
        self.assertIsNone(pending(r,'artifact_confirm'))

    def test_stale_input(self):
        self.rid=self.s.create_run(title='核对库存')
        for _ in range(2):
            t,c=self.s.claim()
            self.s.finish(t,ai.execute_role_task(t['role'],t['action'],c))
        t,c=self.s.claim()
        with self.s.tx() as db:
            db.execute("UPDATE workflow_artifacts SET state='superseded' WHERE kind='intake'")
        self.s.finish(t,ai.execute_role_task(t['role'],t['action'],c))
        r=self.s.get_run(self.rid)
        self.assertEqual(r['tasks'][-1]['status'],'stale')
        self.assertTrue(r['tasks'][-1]['output'])
        self.assertFalse(r['items'] or r['decisions'])

    def test_recovery(self):
        self.rid=self.s.create_run(title='自定义需求',goal='查询发票')
        t,_=self.s.claim()
        self.s.stop()
        self.s=Scheduler(self.path)
        self.s.start()
        r=self.status('waiting_decision')
        self.assertEqual(r['tasks'][0]['id'],t['id'])
        self.assertEqual(len({t['dedupe_key'] for t in r['tasks']}),len(r['tasks']))
        self.assertEqual(sum(t['action']=='intake' for t in r['tasks']),1)
        self.assertEqual(len(r['decisions']),1)

    def test_budget(self):
        self.begin(max_calls=1)
        self.assertEqual(self.status('paused')['call_count'],1)
        with self.assertRaises(ValueError):
            self.s.control(self.rid,'resume')
        self.decide('budget_pause',add_calls=20)
        self.assertIsNotNone(pending(self.status('waiting_decision'),'artifact_confirm'))

    def test_pause_resume_cancel(self):
        self.rid=self.s.create_run(title='门店对账')
        t,c=self.s.claim()
        self.s.control(self.rid,'pause')
        self.s.finish(t,ai.execute_role_task(t['role'],t['action'],c))
        self.assertFalse(self.status('paused')['artifacts'])
        self.assertIsNone(self.s.claim())
        self.s.control(self.rid,'resume')
        t,c=self.s.claim()
        self.assertTrue(t['output'])
        self.s.control(self.rid,'cancel')
        self.s.finish(t,t['output'])
        self.assertEqual(self.status('cancelled')['tasks'][0]['status'],'stale')

    def test_http_and_snapshots(self):
        class Quiet(server.Handler):
            def log_message(self,*args):
                pass
        server.initialize(self.path)
        http=self.serve(Quiet)
        http.db=self.path
        http.scheduler=self.s
        self.s.start()
        origin='http://'+http.address

        urlopen=build_opener(ProxyHandler({})).open
        def request(path,data=None,source=origin,host=http.address):
            headers={'Content-Type':'application/json','Origin':source,'Host':host}
            with urlopen(Request(origin+path,None if data is None else json.dumps(data).encode(),headers)) as res:
                return json.load(res) if path.startswith('/api/') else res.read().decode()

        for path in ('/','/static/command-center.js','/static/command-center.css'):
            self.assertTrue(request(path))
        for path in ('/static/%2e%2e/server.py','/static/..%5Cai.py'):
            with self.assertRaises(HTTPError) as err:
                request(path)
            err.exception.close()
        for kwargs in (dict(source='https://other.test'),dict(host='other.test')):
            with self.assertRaises(HTTPError) as err:
                request('/api/runs',dict(title='禁止'),**kwargs)
            err.exception.close()
            self.assertEqual(err.exception.code,403)
        self.assertEqual(request('/api/ai/config')['provider'],'mock')
        self.assertTrue(request('/api/ai/test',{})['ok'])
        self.assertEqual(request('/api/ai',dict(channel='office',example='答',text='问'))['text'],'答')
        self.rid=request('/api/runs',dict(template='demo_small'))['id']
        for n in range(6):
            result=request('/api/save',dict(key=server.LEDGER,rev=n,items=[dict(id='new',title='需求'+str(n),messages=[])]))
            self.assertEqual(result['rev'],n+1)
        self.assertIn('需求5',request('/'))
        d=self.status('waiting_decision')['decisions'][0]
        self.assertEqual(request('/api/overview')['pending_count'],1)
        path='/api/runs/'+self.rid
        request(path+'/decisions/'+d['id'],dict(confirm=['INV-04']))
        self.status('waiting_external')
        request(path+'/evidence',dict(item_code='INV-04',channel='生产',summary='生效',proof='123'))
        self.assertEqual(request(path)['status'],'completed')


class Providers(LocalCase):
    def test_config_and_mock(self):
        self.assertIsInstance(ai.get_provider(),ai.MockProvider)
        self.assertEqual(ai.save_config({'api_key':'test-token'})['api_key'],'********')
        ai.save_config({'api_key':''})
        self.assertEqual(ai.get_config(False)['api_key'],'test-token')
        with patch.dict(os.environ,COWORKER_AI_API_KEY='from-env'):
            self.assertEqual(ai.get_config(False)['api_key'],'from-env')
            self.assertNotIn('from-env',str(ai.get_config()))
        result=ai.execute_role_task('信息采集助手','intake',dict(title='发票',goal='审核',sources=['财务']))
        self.assertIn('财务',result['intake'])

    def test_openai_retry_and_validation(self):
        calls=[]
        class Stub(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append((self.path,self.headers['Authorization'],body['model']))
                content='```json\n{"intake":"ok"}\n```' if len(calls)==2 else '{}'
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(dict(choices=[dict(message=dict(content=content))])).encode())
        http=self.serve(Stub)
        config=dict(provider='openai_compatible',base_url='http://'+http.address+'/v1',model='stub',api_key='test')
        self.assertTrue(ai.test_connection(config)['ok'])
        self.assertEqual(calls,[('/v1/chat/completions','Bearer test','stub')]*2)
        with self.assertRaisesRegex(ValueError,'JSON'):
            ai.test_connection(config)
        self.assertEqual(len(calls),4)
