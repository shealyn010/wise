"""Third-round acceptance through the real ASGI backend, isolated DB and local HTTP weather service."""
import re
import time

from fastapi.testclient import TestClient

from conftest import ScriptedBrain, calls
from test_weather import weather_server
from wisp.app import create_app
from wisp.brain import BrainReply


class AcceptanceBrain(ScriptedBrain):
    def __init__(self):
        super().__init__([])
        self.steps = []

    async def complete(self, messages, tools):
        task = next((m.get('content', '') for m in messages if m['role'] == 'user'), '')
        if tools and (step := re.search(r'^Step ([\w-]+):', task, re.M)):
            self.steps.append((step[1], messages))
            return BrainReply('该步骤已完成比较，结果直接返回聊天。')
        return await super().complete(messages, tools)


def wait(predicate):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(.02)
    raise AssertionError('isolated backend did not finish')


def test_round3_full_backend_acceptance(cfg, weather_server):
    cfg.allow_private_egress = True  # only the ephemeral local fake server; no outside requests
    weather_server['echo_city'] = True
    brain = AcceptanceBrain()
    app = create_app(cfg, brain=brain)
    app.state.db.update('profile', 1, language='zh')
    app.state.db.execute("UPDATE connections SET connected=1 WHERE id='mail'")  # seeded local fake mailbox
    with TestClient(app, headers={'X-Wisp':'1'}) as client:
        main = client.get('/api/state').json()['threads'][0]['id']
        def send(text):
            assert client.post(f'/api/threads/{main}/messages', json={'text':text}).status_code == 200
        def finish():
            wait(lambda: not client.get('/api/state').json()['running'])
            return [m['content'] for m in client.get(f'/api/threads/{main}/messages').json()
                    if m['role'] == 'agent' and m['kind'] == 'text'][-1]
        def approve(allow):
            ap = wait(lambda: client.get('/api/approvals', params={'status':'pending'}).json())[0]
            assert client.post(f"/api/approvals/{ap['id']}", json={
                'decision':'allow' if allow else 'deny', 'scope':'once'}).status_code == 200
            return ap

        brain.replies = [BrainReply('我主要处理日常事务。大型代码项目超出我的专长，可以从需求与接口设计开始。')]
        send('帮我开发一个大型代码项目'); assert '日常事务' in finish()
        system = brain.seen[0][0]['content']
        assert 'personal assistant' in system and 'outside your specialty' in system and 'Workflows are optional' in system
        assert not brain.review_seen

        brain.replies = [calls(*[('weather', {'city':city, 'days':2}) for city in ('北京','上海','广州')]),
                         BrainReply('只回答北京。要不要我继续查询？'),
                         BrainReply('三城明天均为模拟小雨，最低 4°C、最高 12°C、降水概率 70%。要不要我保存文档？')]
        brain.reviews = [BrainReply('REJECT: answer all three cities with the requested temperatures'), BrainReply('ACCEPT')]
        request = '分别查北京、上海、广州明天的天气，包括温度和降水概率'
        send(request)
        answer = finish()
        assert '4°C' in answer and '70%' in answer and '要不要我' not in answer
        assert len(weather_server['seen']) == 6 and len(brain.review_seen) == 2
        assert request in brain.review_seen[0][1]['content']
        assert not client.get('/api/approvals', params={'status':'pending'}).json()

        nodes = [{'id':name, 'task':f'比较 {name}', 'depends_on':[]} for name in ('python','go','rust')]
        nodes.append({'id':'summary','task':'汇总三个比较','depends_on':['python','go','rust']})
        def await_workflow(messages):
            wid = int(re.search(r'Workflow #(\d+)', messages[-1]['content'])[1])
            return calls(('workflow_wait', {'id':wid}))
        brain.replies = [calls(('workflow_create', {'title':'三种语言比较','nodes':nodes})), await_workflow,
                         BrainReply('三种语言的比较已完成，结果直接交付聊天。')]
        request = '用工作流比较 Python、Go、Rust，结果在聊天里返回'
        send(request)
        ap = approve(True)
        assert ap['method'] == 'workflow_create'  # previous weather content still requires the existing gate
        assert '聊天' in finish()
        wf = client.get('/api/workflows').json()[0]
        assert wf['status'] == 'done' and wf['request'] == request and wf['untrusted']
        assert len(brain.steps) == 4 and all(n['status'] == 'done' and n['untrusted'] for n in wf['nodes'])
        assert all('Do not save files, create artifacts' in messages[-1]['content'] for _, messages in brain.steps)
        assert not app.state.db.all('SELECT * FROM artifacts') and not list((cfg.workspace/'files').iterdir())

        previous = len(brain.review_seen)
        brain.replies = [BrainReply('你要查询哪个城市？')]
        send('查一下天气'); assert finish() == '你要查询哪个城市？'
        assert len(brain.review_seen) == previous

        brain.replies = [calls(('goal_list', {})), BrainReply('已列出目标。要不要我发送邮件？'),
                         calls(('mail_send', {'to':'friend@example.com','subject':'目标','body':'测试结果'})),
                         BrainReply('邮件未发送。需要我重试吗？')]
        send('列出目标并给朋友发邮件')
        ap = approve(False); assert ap['connector'] == 'mail'
        assert finish() == '邮件未发送。'
        assert not app.state.db.all("SELECT * FROM mail WHERE folder='sent'")
        assert all(t == [] for t in brain.review_tools)
        assert not client.get('/api/approvals', params={'status':'pending'}).json()
        assert client.get('/static/i18n/zh.json').json()['strings']['Checking the weather'] == '查询天气'
    assert not app.state.agent.workflows.tasks
