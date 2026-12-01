import asyncio
from dataclasses import replace
import time

import pytest
from test_workflows import StepBrain, done, make, nodes
from conftest import calls
from wisp.brain import BrainReply


@pytest.mark.parametrize('paths,overlap', [(['same.txt', 'folder/../same.txt'], False),
                                        (['one.txt', 'two.txt'], True)])
async def test_workflow_file_writes_lock_resolved_path(make, paths, overlap):
    s = make(StepBrain(scripts={n: [calls(('file_write', {'path': p, 'content': n})), BrainReply('written')]
                               for n, p in zip(['a', 'b'], paths)}))
    spans = {}
    original = s.agent.tools['file_write']
    async def write(ctx, args):
        spans[ctx.workflow[1]] = [time.monotonic()]
        await asyncio.sleep(0.12)
        result = await original.handler(ctx, args)
        spans[ctx.workflow[1]].append(time.monotonic())
        return result
    s.agent.tools['file_write'] = replace(original, handler=write)
    wid = s.agent.workflows.create('writes', nodes('a', 'b'))
    assert (await done(s.agent.workflows, wid))['status'] == 'done'
    actual = max(v[0] for v in spans.values()) < min(v[1] for v in spans.values())
    assert actual is overlap


async def test_memory_writes_lock_without_declared_resources(make):
    s = make(StepBrain(scripts={n: [calls(('memory_write', {'file': 'user.md', 'content': n})), BrainReply('saved')]
                               for n in ['a', 'b']}))
    live = peak = 0
    original = s.agent.tools['memory_write']
    async def write(ctx, args):
        nonlocal live, peak
        live += 1; peak = max(peak, live)
        await asyncio.sleep(0.1)
        result = await original.handler(ctx, args)
        live -= 1
        return result
    s.agent.tools['memory_write'] = replace(original, handler=write)
    wid = s.agent.workflows.create('memory', nodes('a', 'b'))
    assert (await done(s.agent.workflows, wid))['status'] == 'done'
    assert peak == 1
