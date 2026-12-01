import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply
from wisp.result_review import strip_trailing_offer
from test_workflows import make, done, nodes, StepBrain


@pytest.mark.parametrize('text,expected', [
    ('结果已核实。要不要我继续整理？', '结果已核实。'),
    ('结果已核实。\n需要我生成文档吗？', '结果已核实。'),
    ('Done. Would you like me to save it?', 'Done.'),
    ('Done. Want me to continue?', 'Done.'),
    ('你要查询哪个城市？', '你要查询哪个城市？'),
    ('示例：“要不要我继续？”', '示例：“要不要我继续？”'),
    ('```text\n要不要我继续？\n```', '```text\n要不要我继续？\n```'),
    ('要不要我继续？这里还有结果。', '要不要我继续？这里还有结果。'),
])
def test_trailing_offer_detection(text, expected):
    assert strip_trailing_offer(text) == expected


async def test_offer_forces_one_correction_even_when_reviewer_accepts(cfg):
    brain = ScriptedBrain([calls(('goal_list', {})), BrainReply('目标已列出。要不要我查看日程？'),
                           calls(('calendar_list', {})), BrainReply('已列出目标和日程。需要我保存吗？')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, '列出目标和日程'); await s.idle()
    assert s.agent_texts()[-1] == '已列出目标和日程。'
    assert len(brain.seen) == 4 and len(brain.review_seen) == 2
    assert s.db.one("SELECT count(*) n FROM activity WHERE kind='tool'")['n'] == 2
    assert not s.db.all('SELECT * FROM artifacts')


async def test_correction_keeps_sentinel_approval(cfg):
    brain = ScriptedBrain([calls(('goal_list', {})), BrainReply('目标已列出。要不要我发邮件？'),
                           calls(('mail_send', {'to':'friend@example.com','subject':'test','body':'test'})),
                           BrainReply('邮件未发送。要不要我再试？')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, '列出目标并邮件告知朋友')
    approval = await s.pending_approval()
    assert approval['connector'] == 'mail'
    s.sentinel.decide(approval['id'], False)
    await s.idle()
    assert s.agent_texts()[-1] == '邮件未发送。'
    assert not s.db.all("SELECT * FROM mail WHERE folder='sent'")


async def test_real_ambiguity_is_preserved_without_review(cfg):
    brain = ScriptedBrain([BrainReply('你要查询哪个城市？')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, '查一下明天天气'); await s.idle()
    assert s.agent_texts()[-1] == '你要查询哪个城市？' and not brain.review_seen


async def test_workflow_and_main_prompt_avoid_unsolicited_documents(make):
    brain = StepBrain(scripts={'a':[BrainReply('结果。要不要我保存文件？')]})
    s = make(brain)
    wid = s.agent.workflows.create('比较', nodes('a'))
    assert (await done(s.agent.workflows, wid))['status'] == 'done'
    assert 'Do not save files, create artifacts' in brain.seen['a'][0][-1]['content']
    assert "only when the user's task explicitly needs them" in s.agent.system_prompt()
    assert '要不要我' not in s.agent.workflows.report(wid)
    assert not s.db.all('SELECT * FROM approvals')
