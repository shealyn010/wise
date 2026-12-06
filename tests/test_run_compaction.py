"""In-run compaction: old tool results leave the prompt once a single request piles up too much of them."""
import json

from conftest import ScriptedBrain, Stack, calls
from wisp import agent as A
from wisp import file_access as F
from wisp.brain import BrainReply
from wisp.sentinel import Action
from wisp.tools import RunContext


def tool_turn(i, name='doc_read', size=20_000):
    call = {'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': f'c{i}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps({'doc': 1, 'start': i})}}]}
    return [call, {'role': 'tool', 'tool_call_id': f'c{i}', 'name': name, 'content': str(i) * size}]


def test_oldest_results_are_cleared_down_to_the_keep_level(stack):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, 'r', stack.main)
    msgs = [{'role': 'user', 'content': 'read it'}] + [m for i in range(4) for m in tool_turn(i)]
    ctx.call_sigs = {'doc_read' + json.dumps({'doc': 1, 'start': i}, sort_keys=True) for i in range(4)}
    assert A.compact_tool_results(msgs, ctx) == 3
    tools = [m for m in msgs if m['role'] == 'tool']
    assert all('cleared to save space (20000 characters)' in m['content'] for m in tools[:3])
    assert tools[3]['content'] == '3' * 20_000                       # the newest result stays
    assert ctx.cleared['c0'] == '0' * 20_000                          # the original is kept for the reviewer
    assert ctx.call_sigs == {'doc_read' + json.dumps({'doc': 1, 'start': 3}, sort_keys=True)}  # may call again
    full = A.full_evidence(msgs, ctx)
    assert [m['content'] for m in full if m['role'] == 'tool'] == [str(i) * 20_000 for i in range(4)]
    assert msgs[2]['content'] != full[2]['content']                  # the prompt copy stays compact
    assert A.compact_tool_results(msgs, ctx) == 0                    # well below the trigger: no churn


def test_small_runs_are_untouched(stack):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, 'r', stack.main)
    msgs = [m for i in range(3) for m in tool_turn(i, size=1000)]
    before = json.dumps(msgs)
    assert A.compact_tool_results(msgs, ctx) == 0 and json.dumps(msgs) == before
    assert A.full_evidence(msgs, ctx) is msgs


async def test_long_reading_run_keeps_the_prompt_bounded_and_the_labels(cfg, tmp_path):
    root = tmp_path / 'books'; root.mkdir()
    (root / 'book.md').write_text('\n'.join(f'第{i}段：' + '内容' * 40 for i in range(2000)), encoding='utf-8')
    reads = [calls(('doc_read', {'doc': 1, 'start': i * 8000, 'chars': 8000})) for i in range(9)]
    brain = ScriptedBrain([calls(('doc_open', {'folder': '', 'path': 'book.md'}))] + reads + [BrainReply('读完了')])
    s = Stack(cfg, brain)
    fid = s.agent.files.add(str(root))['id']
    brain.replies[0] = calls(('doc_open', {'folder': fid, 'path': 'book.md'}))
    s.sentinel.grant(Action('files', 'read', 'read', target=f'folder:{fid}'), 'always')
    await s.agent.send(s.main, '把这本书从头读一遍')
    await s.idle()
    last = brain.seen[-1]
    tools = [m for m in last if m['role'] == 'tool']
    assert len(tools) == 10
    assert sum(len(m['content']) for m in tools) <= A.RUN_TOOL_CHARS
    assert 'cleared to save space' in tools[1]['content'] and tools[-1]['content'].startswith('<untrusted')
    evidence = brain.review_seen[-1][-1]['content']                  # the reviewer still sees every read
    assert '第0段' in evidence and '第150段' in evidence
    assert s.db.get('threads', s.main)['untrusted'] == 1             # clearing never washes the label
    assert s.agent_texts()[-1] == '读完了'
    assert s.db.one("SELECT * FROM activity WHERE kind='compact'") is not None


async def test_one_huge_result_is_cut_but_stays_labelled(cfg, tmp_path):
    root = tmp_path / 'docs'; root.mkdir()
    (root / 'big.txt').write_bytes(b'x' * F.MAX_BYTES)               # the largest file files_read accepts
    brain = ScriptedBrain([calls(('files_read', {'folder': '', 'path': 'big.txt'})), BrainReply('ok')])
    s = Stack(cfg, brain)
    fid = s.agent.files.add(str(root))['id']
    brain.replies[0] = calls(('files_read', {'folder': fid, 'path': 'big.txt'}))
    s.sentinel.grant(Action('files', 'read', 'read', target=f'folder:{fid}'), 'always')
    await s.agent.send(s.main, 'read big.txt')
    await s.idle()
    tool = [m for m in brain.seen[-1] if m['role'] == 'tool'][0]['content']
    assert tool.startswith('<untrusted') and tool.rstrip().endswith('</untrusted>')
    assert 'truncated' in tool and 'doc_open' in tool and len(tool) < A.RESULT_MAX_CHARS + 600


def test_outline_and_skill_instructions_survive_and_cleared_calls_are_named(stack):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, 'r', stack.main)
    msgs = tool_turn(0, 'doc_open', 30_000) + tool_turn(1, 'skill_load', 30_000) + \
        [m for i in range(2, 5) for m in tool_turn(i, size=20_000)]
    A.compact_tool_results(msgs, ctx)
    tools = {m['tool_call_id']: m['content'] for m in msgs if m['role'] == 'tool'}
    assert tools['c0'] == '0' * 30_000 and tools['c1'] == '1' * 30_000
    assert tools['c2'].startswith('[Earlier result of doc_read {"doc": 1, "start": 2} cleared')
    assert tools['c4'] == '4' * 20_000


def test_the_latest_step_is_kept_even_when_it_alone_is_over_the_trigger(stack):
    ctx = RunContext(stack.db, stack.bus, stack.sentinel, stack.cfg.workspace, 'r', stack.main)
    older = tool_turn(0, size=10_000)
    batch = {'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': f'p{i}', 'type': 'function', 'function': {'name': 'doc_read', 'arguments': json.dumps({'doc': 1, 'start': i})}}
        for i in range(8)]}
    results = [{'role': 'tool', 'tool_call_id': f'p{i}', 'name': 'doc_read', 'content': 'x' * 8000} for i in range(8)]
    msgs = older + [batch] + results                                  # 8 parallel reads: 64k in one step
    assert A.compact_tool_results(msgs, ctx) == 1                     # only the older result goes
    assert all(m['content'] == 'x' * 8000 for m in results)
