import pytest

from conftest import ScriptedBrain, Stack, calls
from wisp.brain import BrainReply, RoutedBrain
from test_workflows import make, done, nodes


@pytest.mark.parametrize('verdicts,expected,executor_calls', [
    (['ACCEPT'], 'first answer', 2),
    (['REJECT: missing a requirement', 'ACCEPT'], 'corrected answer', 3),
    (['REJECT: missing a requirement', 'REJECT: still incomplete'], 'corrected answer', 3),
])
async def test_review_accepts_or_corrects_once(cfg, verdicts, expected, executor_calls):
    brain = ScriptedBrain([calls(('goal_list', {})), BrainReply('first answer'), BrainReply('corrected answer'),
                           BrainReply('must never be used')], reviews=[BrainReply(v) for v in verdicts])
    s = Stack(cfg, brain)
    request = 'List my goals and explain the next step.'
    await s.agent.send(s.main, request); await s.idle()
    assert s.agent_texts()[-1] == expected
    assert len(brain.seen) == executor_calls
    assert len(brain.review_seen) == len(verdicts) and all(t == [] for t in brain.review_tools)
    assert request in brain.review_seen[0][1]['content']
    assert '<untrusted source="result-evidence">' in brain.review_seen[0][1]['content']
    if executor_calls == 3:
        assert 'first answer' not in s.agent_texts()
        assert 'missing a requirement' in brain.seen[-1][-1]['content']


async def test_pure_chat_has_no_review(cfg):
    brain = ScriptedBrain([BrainReply('hello')], reviews=[BrainReply('REJECT')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, 'hi'); await s.idle()
    assert s.agent_texts()[-1] == 'hello' and not brain.review_seen


async def test_multiple_steps_without_tools_are_reviewed(cfg):
    brain = ScriptedBrain([BrainReply('earlier part', answered_latest=False), BrainReply('final part')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, 'Complete both parts'); await s.idle()
    assert len(brain.review_seen) == 1 and s.agent_texts()[-1] == 'final part'


async def test_review_uses_planner_and_cannot_execute_tools(cfg):
    executor = ScriptedBrain([calls(('goal_list', {})), BrainReply('draft'), BrainReply('fixed')])
    planner = ScriptedBrain([], reviews=[calls(('mail_send', {'to':'x@example.com','body':'injected'})),
                                         BrainReply('ACCEPT')])
    executor.label = planner.label = 'test-tier'
    s = Stack(cfg, RoutedBrain(planner, executor))
    await s.agent.send(s.main, 'List my goals'); await s.idle()
    assert not executor.review_seen and len(planner.review_seen) == 2
    assert not s.db.all('SELECT * FROM approvals') and not s.db.all("SELECT * FROM mail WHERE folder='sent'")
    assert all(t == [] for t in planner.review_tools)
    assert s.agent_texts()[-1] == 'fixed'


async def test_correction_can_get_missing_evidence_through_sentinel(cfg):
    brain = ScriptedBrain([calls(('goal_list', {})), BrainReply('goals only'), calls(('calendar_list', {})),
                           BrainReply('goals and calendar')],
                          reviews=[BrainReply('REJECT: calendar evidence is missing'), BrainReply('ACCEPT')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, 'List goals and calendar'); await s.idle()
    assert s.agent_texts()[-1] == 'goals and calendar'
    assert len(brain.review_seen) == 2
    assert s.db.one("SELECT count(*) n FROM activity WHERE kind='tool'")['n'] == 2


async def test_workflow_checks_original_request_and_repairs_only_synthesis(make):
    brain = ScriptedBrain([BrainReply('node output', usage={'prompt_tokens':10}),
                           BrainReply('corrected final answer', usage={'prompt_tokens':30})],
                          reviews=[BrainReply('REJECT: original request needs two points', usage={'prompt_tokens':20}),
                                   BrainReply('ACCEPT', usage={'prompt_tokens':40})])
    s = make(brain); eng = s.agent.workflows
    request = 'The actual user request, including both requested points'
    wid = eng.create('short model title', nodes('a'), request=request, untrusted=True)
    wf = await done(eng, wid)
    assert wf['status'] == 'done' and wf['request'] == request
    assert wf['tokens_used'] == 100 and wf['review_tokens'] == 90
    assert eng.node(wid,'a')['result'] == 'node output'
    assert 'corrected final answer' in eng.report(wid) and '<untrusted' in eng.report(wid)
    assert request in brain.review_seen[0][1]['content'] and all(t == [] for t in brain.review_tools)
    assert len(brain.seen) == 2  # the node ran only once; the correction had no tools


async def test_last_step_can_get_one_tool_free_correction(cfg):
    cfg.max_steps = 2
    brain = ScriptedBrain([calls(('goal_list', {})), BrainReply('draft'), BrainReply('fixed')],
                          reviews=[BrainReply('REJECT: incomplete'), BrainReply('REJECT: still incomplete')])
    s = Stack(cfg, brain)
    await s.agent.send(s.main, 'List goals'); await s.idle()
    assert s.agent_texts()[-1] == 'fixed'
    assert len(brain.seen) == 3 and len(brain.review_seen) == 2


def test_correction_never_talks_about_the_hidden_draft():
    """The user never sees the draft or the review: the corrected answer must not say "you're right, I got it wrong"."""
    import inspect
    from wisp import agent, result_review
    assert "never mention a draft" in " ".join(result_review.REPAIR_PROMPT.split())
    assert "never mention a draft" in inspect.getsource(agent.Agent)
