import html
import os
import re
import threading
import urllib.request
import urllib.error
import urllib.parse
import json
from pathlib import Path

ROLES = json.loads(Path(__file__).with_name('roles.json').read_text(encoding='utf-8-sig'))


def mock_reply(request):
    if request['channel'] == 'office':
        return {'text': request['example']}
    role = ROLES[request['role']]
    text = request['text'].strip()
    draft = None
    if request['allowDraft'] and role.get('draft') and not text.endswith(('?', '？')):
        kind = 3 if role['draft'] == 'prototype' else 2 if '用例' in text else 1 if any(
            word in text for word in ('规则', '默认', '必须')) else 0
        draft = {'k': kind, 'body': text}
    return {'text': role['reply'] + (' 已记入待确认草稿。' if draft else ' 讨论已记录。'), 'draft': draft}


def reply(request):
    if (not isinstance(request, dict) or request.get('channel') not in ('ledger', 'office')
            or not isinstance(request.get('text'), str) or not request['text'].strip()):
        raise ValueError
    provider = get_provider()
    if isinstance(provider, MockProvider):
        return mock_reply(request)
    role = request.get('role')
    result = provider.generate(role, 'reply', request)
    if not request.get('allowDraft') or not ROLES.get(role,{}).get('draft'):
        result.pop('draft', None)
    return dict(result,real=True)


CONFIG = Path(__file__).parent / 'data/ai_config.json'
DEFAULT = dict(provider='mock', base_url='', api_key='', model='', temperature=0.3, timeout=45)
LOCK = threading.RLock()


def _config(patch=None, env=True):
    with LOCK:
        c = DEFAULT.copy()
        if CONFIG.exists():
            c.update(json.loads(CONFIG.read_text('utf-8-sig')))
        for k, v in (patch or {}).items():
            if k in DEFAULT and not (k == 'api_key' and v in ('', '********')):
                c[k] = v
        for k in ('provider', 'base_url', 'model', 'api_key'):
            if env:
                c[k] = os.getenv('COWORKER_AI_' + k.upper(), c[k])
            if not isinstance(c[k], str):
                raise ValueError('配置格式错误')
        if not c['api_key'].isascii() or any(ord(x)<32 or ord(x)==127 for x in c['api_key']):
            raise ValueError('密钥包含无效字符')
        if c['provider'] not in ('mock', 'openai_compatible'):
            raise ValueError('未知模型服务')
        if not (0 <= c['temperature'] <= 2 and 0 < c['timeout'] <= 300):
            raise ValueError('温度需在 0–2，超时需在 0–300 秒内')
        return c


def get_config(masked=True):
    c = _config()
    if masked and c['api_key']:
        c['api_key'] = '********'
    return c


def save_config(patch):
    with LOCK:
        c = _config(patch, False)
        CONFIG.parent.mkdir(exist_ok=True, parents=True)
        tmp = CONFIG.with_suffix('.tmp')
        tmp.write_text(json.dumps(c, ensure_ascii=False, indent=2), 'utf8')
        tmp.replace(CONFIG)
        return get_config()


SCHEMAS = {
    'reply': {'text': '回答'},
    'intake': {'intake': '目标与来源'},
    'knowledge_lookup': {'knowledge': '历史依据'},
    'analyze': {'analysis': '范围分析', 'conflicts': ['冲突描述'], 'split': False,
                'options': ['解决方案'], 'items': [dict(code='唯一编号', title='标题', scope='范围',
                                                     dep_codes=[], needs_prototype=True)]},
    'design': {'prd': '需求文档', 'rules': '规则'},
    'prototype': {'prototype': '离线 HTML，内嵌脚本'},
    'qa_cases': {'test_cases': '步骤及预期'},
    'cross_review': {'passed': False, 'issues': ['问题与差异'], 'return_to_roles': ['产品设计师', '原型设计师']},
    'delivery_pack': {'delivery_pack': '交付草案'},
    'change_impact': {'affected_codes': ['受影响编号'], 'impact': '影响说明'}
}


def validate_output(action, data):
    def check(obj, schema):
        if type(obj) != type(schema):
            raise ValueError('模型字段类型错误')
        if isinstance(schema, dict):
            for key, value in schema.items():
                check(obj.get(key), value)
        elif isinstance(schema, list):
            for entry in obj:
                check(entry, schema[0] if schema else '')
        elif isinstance(schema, str) and not obj.strip():
            raise ValueError('模型返回空字段')
    check(data, SCHEMAS[action])
    if action == 'analyze':
        items = data['items']
        deps = {i['code']: set(i['dep_codes']) for i in items}
        if not items or len(items) != len(deps) or (data['conflicts'] and not data['options']):
            raise ValueError('缺少有效分工或冲突选项')
        ready = set()
        while deps:
            batch = {k for k,v in deps.items() if v <= ready}
            if not batch:
                raise ValueError('依赖不存在或循环')
            ready.update(batch)
            for k in batch:
                del deps[k]
    if action == 'change_impact' and not data['affected_codes']:
        raise ValueError('缺少受影响项')
    if action == 'cross_review' and not data['passed'] and (
            not data['issues'] or not set(data['return_to_roles']) & {'产品设计师', '原型设计师'}):
        raise ValueError('需指出问题与返工角色')
    result = {k: data[k] for k in SCHEMAS[action]}
    if action=='reply' and data.get('draft'):
        draft = data['draft']
        check(draft, {'k': 0, 'body':'正文'})
        if draft['k'] not in range(4):
            raise ValueError('无效草稿类型')
        result['draft'] = draft
    return result


class OpenAICompatibleProvider:
    def __init__(self, config):
        self.config = DEFAULT | config

    def generate(self, role, action, context):
        c = self.config
        url = c['base_url'].rstrip('/') + '/chat/completions'
        if urllib.parse.urlsplit(url).scheme not in ('http', 'https') or not c['model']:
            raise ValueError('请填写 HTTP(S) 地址与模型名')
        prompt = ROLES.get(role, {}).get('system_prompt', '你是产品协作助手。')
        prompt += '执行 ' + action + '，只返回 JSON，结构示例 ' + json.dumps(SCHEMAS[action], ensure_ascii=False)
        if action=='reply' and context.get('allowDraft') and ROLES.get(role,{}).get('draft'):
            prompt += '仅在明确提出修改时可追加 draft 对象，包含 k（0 需求，1 规则，2 用例，3 原型）和 body 正文。'
        if action=='analyze':
            prompt += '仅有阻塞或需拆分时提出决策。无冲突时 conflicts 和 options 为空数组。'
        if action=='cross_review':
            prompt += '通过时 issues 与 return_to_roles 均为空数组，否则填写需修订的角色。'
        messages = [dict(role='system', content=prompt),
                    dict(role='user', content=json.dumps(context, ensure_ascii=False))]
        for attempt in range(2):
            body = json.dumps(dict(model=c['model'], temperature=c['temperature'], messages=messages)).encode()
            req = urllib.request.Request(url, body, {'Content-Type': 'application/json'})
            if c['api_key']:
                req.add_unredirected_header('Authorization', 'Bearer ' + c['api_key'])
            try:
                with urllib.request.urlopen(req, timeout=c['timeout']) as res:
                    raw = res.read()
                answer = json.loads(raw)['choices'][0]['message']['content'].strip()
                fence = re.search(r'```(?:json)?\s*(.*?)```', answer, re.S | re.I)
                return validate_output(action, json.loads(fence[1] if fence else answer))
            except urllib.error.HTTPError as e:
                e.close()
                raise ValueError(f'AI HTTP {e.code}，请检查服务地址、模型及密钥') from None
            except OSError:
                raise ValueError('AI 网络连接失败或超时') from None
            except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                if attempt:
                    raise ValueError('AI 连续两次返回无效 JSON 或缺少必填字段') from None
                messages.append(dict(role='user', content='请严格按示例字段和类型返回完整 JSON。'))


TEA = ['配方与甜度', '杯型与定价', '小程序上架', '店员操作卡']
PROOFS = ['门店配方生效记录', '收银价生效记录', '首笔匹配版本的支付成功订单', '门店启用签收']


class MockProvider:
    def generate(self, role, action, c):
        tea = c.get('template') == 'demo_tea'
        small = c.get('template') == 'demo_small'
        title, goal = c['title'], c.get('goal') or c['title']
        item = c.get('item') or {}
        code = item.get('code', '')
        num = int(code[-1]) if tea and code else 0
        feedback = c.get('feedback', '')
        price = 18 if '18' in str(c.get('choice')) else 16
        sugar = '正常、半糖、少糖' + ('、零糖' if '零糖' in feedback else '')
        sources = str(c.get('sources', []))
        if action == 'intake':
            return dict(intake=f'{title} · {goal}\n来源 {sources}')
        if action == 'knowledge_lookup':
            return dict(knowledge='操作卡动态引用配方，零糖不增加成本（演示假设）' if tea else
                        '船号切换须隔离数据' if small else f'仅依据 {sources}，历史规则待核实')
        if action == 'analyze':
            items = [dict(code=c.get('req_id') or 'REQ-01', title=title, scope=goal,
                          dep_codes=[], needs_prototype=c.get('needs_prototype', True))]
            if tea:
                items = [dict(code=f'TEA-01.{i}', title=t, scope=t+' · '+PROOFS[i-1],
                              dep_codes=[f'TEA-01.{dep}'] if dep else [], needs_prototype=i == 3)
                         for i,(t,dep) in enumerate(zip(TEA,[0,1,2,1]),1)]
            return dict(analysis='按四种上线依据拆分，建议统一大杯 ¥16' if tea else f'{goal}，单项交付',
                        conflicts=['店员建议 ¥18，区域经理要求 ¥16'] if tea else [],
                        split=tea, options=['¥16', '¥18'] if tea else [], items=items)
        if action == 'change_impact':
            text = c['change']
            codes = [i['code'] for i in c['items'] if i['code'] in text or i['title'] in text]
            if tea and '零糖' in text:
                codes = ['TEA-01.1','TEA-01.3']
            return dict(affected_codes=codes or [i['code'] for i in c['items']],
                        impact=text + ('；操作卡动态引用，成本不变' if tea and '零糖' in text else '；重验相关规则'))
        edge = '售罄时禁用下单' if tea else '无记录时禁用导出' if small else '输入为空时禁用提交并提示'
        rules = (['芒果、西柚与椰奶按门店配方制作，甜度 '+sugar,
                  f'中杯 ¥{price-2}，大杯 ¥{price}，收银与菜单同价',
                  f'杯型联动大杯 ¥{price}，订单保存甜度，缺货显示售罄',
                  '开班核对配方版本，按订单甜度制作，缺货同步下架'][num-1] if tea else
                 '默认全部筛选结果，跨页保留勾选，切换船号清空选择，导出前显示条数' if small else
                 f'按「{goal}」校验输入，成功后记录结果，失败可重试')
        name = title + ' · ' + item.get('title', '')
        if action == 'design':
            return dict(prd=f'{name}\n目标 {goal}\n{rules}\n来源 {sources}\n修订 {feedback or "初稿"}',
                        rules=rules + ('\n'+feedback if feedback else ''))
        if action == 'qa_cases':
            return dict(test_cases=f'核对 {rules}\n异常验证 {edge}\n回归 {feedback or goal}')
        if action == 'prototype':
            page = '<style>body{font:16px system-ui;background:#faf6ed;padding:18px;color:#283c36}button,select{padding:9px;margin:6px;border:1px solid #bdb;border-radius:9px}button{background:#245645;color:white}button:disabled{opacity:.4}</style>'
            page += '<h3>'+html.escape(name)+'</h3>'+html.escape(feedback or goal)+'<p>'
            if tea:
                page += f'<select id="cup"><option>大杯 ¥{price}</option><option>中杯 ¥{price-2}</option></select>'
                page += '<select id="sweet">'+''.join(f'<option>{s}</option>' for s in sugar.split('、'))+'</select>'
            elif small:
                page += '<select id="cup"><option>全部筛选结果 8 条</option><option>跨页勾选 2 条</option></select>'
            else:
                page += '<input id="cup" placeholder="填写内容" oninput="go.disabled=!this.value.trim()">'
            toggle = 'go.disabled=this.checked' if c.get('round',1)>1 else ''
            page += f'<label><input type="checkbox" onchange="{toggle}">'+('售罄' if tea else '无数据')+'</label>'
            page += """<button id="go" onclick="result.textContent=cup.value + (window.sweet?sweet.value:'')">"""
            if not (tea or small) and c.get('round',1)>1:
                page = page.replace('<button id="go"', '<button disabled id="go"')
            return dict(prototype=page+('下单' if tea else '导出' if small else '提交')+'</button><output id="result"></output>')
        if action == 'cross_review':
            fail = (not tea or num == 3) and c.get('round',1)==1
            roles = ['原型设计师'] if tea else ['产品设计师']
            return dict(passed=not fail, issues=['缺少边界处理，需补齐 '+edge] if fail else [],
                        return_to_roles=roles if fail else [])
        if action == 'delivery_pack':
            return dict(delivery_pack=f'交付草案 · {name} v{item["current_version"]}\n{rules}\n{feedback}\n上线需提供 '
                        + (PROOFS[num-1] if tea else '生产环境生效记录') + '\n引用 '+str(c['versions']))


def get_provider(override=None):
    if override is not None and not isinstance(override, dict):
        return override
    c = _config(override)
    return MockProvider() if c['provider'] == 'mock' else OpenAICompatibleProvider(c)


def execute_role_task(role, action, context, provider_override=None):
    result = get_provider(provider_override).generate(role, action, context)
    return validate_output(action, result)


def test_connection(override=None):
    execute_role_task('信息采集助手', 'intake', {'title': '连接测试'}, override)
    return {'ok': True}
