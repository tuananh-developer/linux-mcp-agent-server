import test from 'node:test';
import assert from 'node:assert/strict';
import { AgentRunner } from '../src/linux_mcp_agent/web/agent-client.mjs';

test('model chooses MCP tools and receives actual results before the final answer', async () => {
  const seen = [], events = [];
  let round = 0;
  const runner = new AgentRunner({ tools: () => [{ name: 'get_system_metrics' }], onEvent: e => events.push(e),
    generate: async messages => {
      seen.push(JSON.parse(JSON.stringify(messages)));
      return { message: round++ === 0 ? { role: 'assistant', content: '', tool_calls: [{ id: 'call_metrics', function: { name: 'get_system_metrics', arguments: {} } }] } : { role: 'assistant', content: 'CPU observed: 12%' } };
    }, execute: async name => { assert.equal(name, 'get_system_metrics'); return { cpuUsagePercent: 12 }; },
  });
  assert.equal(await runner.run('How is the host?'), 'CPU observed: 12%');
  assert.equal(JSON.parse(seen[1].at(-1).content).cpuUsagePercent, 12);
  assert.equal(seen[1].at(-1).role, 'tool');
  assert.equal(seen[1].at(-1).tool_call_id, 'call_metrics');
  assert.equal(events.filter(e => e.type === 'tool-result').length, 1);
});

test('does not execute unknown tools or logs without user consent', async () => {
  for (const name of ['run_shell', 'read_allowed_log', 'analyze_ssh_logs', 'search_allowed_logs']) {
    let round = 0, executed = false;
    const runner = new AgentRunner({ tools: () => [{ name: 'read_allowed_log' }, { name: 'analyze_ssh_logs' }],
      generate: async messages => ({ message: round++ === 0 ? { role: 'assistant', content: '', tool_calls: [{ function: { name, arguments: {} } }] } : { role: 'assistant', content: messages.at(-1).content } }),
      execute: async () => { executed = true; },
    });
    assert.match(await runner.run('Check'), /error/);
    assert.equal(executed, false);
  }
});

test('bounded loop rolls back unfinished conversations', async () => {
  const runner = new AgentRunner({ tools: () => [], execute: async () => {}, generate: async () => ({ message: { role: 'assistant', content: '', tool_calls: [{ function: { name: 'unknown', arguments: {} } }] } }) });
  await assert.rejects(runner.run('loop'), /giới hạn 10 lần gọi tool/);
  assert.equal(runner.running, false); assert.deepEqual(runner.messages, []);
});

test('cancellation prevents tool execution after a pending model response', async () => {
  const controller = new AbortController(); let executed = false;
  const runner = new AgentRunner({ tools: () => [{ name: 'get_system_metrics' }], execute: async () => { executed = true; }, generate: async () => { controller.abort(); return { message: { role: 'assistant', content: '', tool_calls: [{ function: { name: 'get_system_metrics', arguments: {} } }] } }; } });
  await assert.rejects(runner.run('check', { signal: controller.signal }), /dừng/);
  assert.equal(executed, false); assert.deepEqual(runner.messages, []);
});

test('allows SSH log analysis only after explicit user consent', async () => {
  let round = 0, executed = false;
  const runner = new AgentRunner({
    tools: () => [{ name: 'analyze_ssh_logs' }],
    generate: async () => ({
      message: round++ === 0
        ? { role: 'assistant', content: '', tool_calls: [{ function: { name: 'analyze_ssh_logs', arguments: { lines: 200 } } }] }
        : { role: 'assistant', content: 'SSH summary received.' },
    }),
    execute: async name => { executed = name === 'analyze_ssh_logs'; return { status: 'ok' }; },
  });
  assert.equal(await runner.run('Analyze SSH logs', { allowLogs: true }), 'SSH summary received.');
  assert.equal(executed, true);
});


test('allows multi-source log search only after explicit user consent', async () => {
  let round = 0, executed = false;
  const runner = new AgentRunner({
    tools: () => [{ name: 'search_allowed_logs' }],
    generate: async () => ({
      message: round++ === 0
        ? { role: 'assistant', content: '', tool_calls: [{ function: { name: 'search_allowed_logs', arguments: { query: 'error' } } }] }
        : { role: 'assistant', content: 'Found recent errors.' },
    }),
    execute: async name => { executed = name === 'search_allowed_logs'; return { matchesReturned: 1 }; },
  });
  assert.equal(await runner.run('Find recent errors in the configured logs', { allowLogs: true }), 'Found recent errors.');
  assert.equal(executed, true);
});


test('retries one empty final model response after MCP tool results', async () => {
  const seen = [];
  let round = 0;
  const runner = new AgentRunner({
    tools: () => [{ name: 'search_allowed_logs' }],
    generate: async messages => {
      seen.push(JSON.parse(JSON.stringify(messages)));
      const current = round++;
      if (current === 0) {
        return { message: { role: 'assistant', content: '', tool_calls: [{
          id: 'call_logs',
          function: { name: 'search_allowed_logs', arguments: { aliases: ['ssh'] } },
        }] } };
      }
      if (current === 1) return { message: { role: 'assistant', content: '' } };
      return { message: { role: 'assistant', content: 'SSH logs show a successful service start and no failed login in this sample.' } };
    },
    execute: async () => ({ matchesReturned: 2 }),
  });

  const answer = await runner.run('Analyze recent SSH logs', { allowLogs: true });
  assert.match(answer, /SSH logs show/);
  assert.equal(round, 3);
  assert.equal(seen[2].at(-1).role, 'user');
  assert.match(seen[2].at(-1).content, /previous final response was empty/);
});


test('does not use tool results from a previous turn to retry a blank answer', async () => {
  let round = 0;
  const runner = new AgentRunner({
    tools: () => [{ name: 'get_system_metrics' }],
    generate: async () => {
      const current = round++;
      if (current === 0) {
        return { message: { role: 'assistant', content: '', tool_calls: [{
          id: 'call_metrics',
          function: { name: 'get_system_metrics', arguments: {} },
        }] } };
      }
      if (current === 1) return { message: { role: 'assistant', content: 'The host metrics were received.' } };
      return { message: { role: 'assistant', content: '' } };
    },
    execute: async () => ({ cpuUsagePercent: 12 }),
  });

  assert.equal(await runner.run('Read host metrics'), 'The host metrics were received.');
  await assert.rejects(runner.run('A separate question'), /câu trả lời trống/);
  assert.equal(round, 3);
});



test('accepts five tool calls in one provider response', async () => {
  const requested = Array.from({ length: 5 }, (_, index) => ({
    id: 'call_' + index,
    function: { name: 'get_system_metrics', arguments: {} },
  }));
  const executed = [];
  let round = 0;
  const runner = new AgentRunner({
    tools: () => [{ name: 'get_system_metrics' }],
    generate: async () => ({
      message: round++ === 0
        ? { role: 'assistant', content: '', tool_calls: requested }
        : { role: 'assistant', content: 'Completed five bounded tool calls.' },
    }),
    execute: async name => {
      executed.push(name);
      return { cpuUsagePercent: 12 };
    },
  });

  assert.equal(await runner.run('Read several configured sources'), 'Completed five bounded tool calls.');
  assert.equal(executed.length, 5);
});


test('rejects a tool batch that would exceed the ten-call turn budget before executing it', async () => {
  const makeCalls = count => Array.from({ length: count }, (_, index) => ({
    id: 'call_' + count + '_' + index,
    function: { name: 'get_system_metrics', arguments: {} },
  }));
  let round = 0;
  let executed = 0;
  const runner = new AgentRunner({
    tools: () => [{ name: 'get_system_metrics' }],
    generate: async () => ({
      message: round++ === 0
        ? { role: 'assistant', content: '', tool_calls: makeCalls(6) }
        : { role: 'assistant', content: '', tool_calls: makeCalls(5) },
    }),
    execute: async () => {
      executed += 1;
      return { cpuUsagePercent: 12 };
    },
  });

  await assert.rejects(
    runner.run('Read too many sources in one turn'),
    /giới hạn 10 lần gọi tool/,
  );
  assert.equal(executed, 6);
  assert.equal(runner.running, false);
  assert.deepEqual(runner.messages, []);
});

test('allows ten sequential tool calls and then a final answer within the bounded round budget', async () => {
  let generationCount = 0;
  let executedCount = 0;
  const runner = new AgentRunner({
    tools: () => [{ name: 'search_allowed_logs' }],
    generate: async () => {
      const current = generationCount++;
      if (current < 10) {
        return {
          message: {
            role: 'assistant',
            content: '',
            tool_calls: [{
              id: 'call_log_' + current,
              function: {
                name: 'search_allowed_logs',
                arguments: { aliases: ['source-' + current], lines_per_source: 20 },
              },
            }],
          },
        };
      }
      return { message: { role: 'assistant', content: 'Completed the requested source-by-source review.' } };
    },
    execute: async () => {
      executedCount += 1;
      return { matchesReturned: 1 };
    },
  });

  assert.equal(
    await runner.run('Review ten configured log sources one by one', { allowLogs: true }),
    'Completed the requested source-by-source review.',
  );
  assert.equal(generationCount, 11);
  assert.equal(executedCount, 10);
  assert.equal(runner.running, false);
});

