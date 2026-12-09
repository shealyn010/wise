import asyncio

from conftest import Stack
from wisp.agent import COMPRESS_AT
from wisp.brain import DemoBrain, BrainReply, SUMMARY_CHECK_PROMPT


async def test_idle_precompression_emits_status_and_preserves_labels(cfg):
    s = Stack(cfg)
    for i in range(int(COMPRESS_AT * .8)):
        s.agent.post_message(s.main, 'user', 'text', f'偏好 {i}')
    assert not s.agent.summary(s.main)
    await s.agent.send(s.main, 'hello')
    await s.idle()
    await s.agent._precompress[s.main]
    assert s.agent.summary(s.main)
    events = s.bus.history
    assert any(e['type'] == 'compression' and e['running'] for e in events)
    assert any(e['type'] == 'status' and 'Organizing' in e['text'] for e in events)
    assert [e['running'] for e in events if e['type'] == 'compression'] == [True, False]


async def test_new_message_cancels_idle_work_and_summary_write_is_atomic(cfg):
    s = Stack(cfg)
    started, canceled = asyncio.Event(), asyncio.Event()
    async def slow(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            canceled.set()
    for i in range(int(COMPRESS_AT * .8)):
        s.agent.post_message(s.main, 'user', 'text', f'note {i}')
    original = s.agent._summarize
    s.agent._summarize = slow
    await s.agent.send(s.main, 'hello')
    await s.idle()
    await started.wait()
    s.agent._summarize = original
    await s.agent.send(s.main, 'another question')
    await s.idle()
    assert canceled.is_set()
    await s.agent._precompress[s.main]
    assert s.agent.summary(s.main)


async def test_only_one_repair_and_rejected_notes_recorded(cfg):
    class Rejecting(DemoBrain):
        async def complete(self, messages, tools):
            if messages[0]['content'] == SUMMARY_CHECK_PROMPT:
                return BrainReply('REJECT: missing fact')
            return await super().complete(messages, tools)
    s = Stack(cfg, Rejecting())
    for i in range(45):
        s.agent.post_message(s.main, 'user', 'text', f'note {i}')
    assert await s.agent.compress(s.main, s.db.one('SELECT MAX(id) n FROM messages')['n'])
    assert len(s.db.all("SELECT * FROM brain_usage WHERE reason='compress repair'")) == 1
    assert s.db.one("SELECT * FROM activity WHERE summary LIKE 'Summary still has unresolved%'")
