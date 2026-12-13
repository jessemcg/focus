// One bounded drawing transaction. Only the reference result releases case data.
import {Type} from 'typebox';
import {readFileSync, writeFileSync} from 'node:fs';
import {spawnSync} from 'node:child_process';

export default function draw(pi) {
  const plan = JSON.parse(readFileSync('plan.json', 'utf8'));
  const reference = readFileSync('reference.txt', 'utf8');
  let model, packet, budget, used = 0, turns = 0, calls = 0, pending, finished = false;
  function fail(code = 'protocol'): never {
    writeFileSync('failure', code, {mode:0o600});
    process.exit(2);
  }
  function verify(ctx) {
    const m = ctx.model;
    const tools = pi.getActiveTools();
    if (tools.length !== 1 || tools[0] !== 'render_widget' || !m?.id || !m.provider ||
        (plan.provider && (plan.provider !== m.provider || plan.model !== m.id))) fail('selection');
    const actual = {provider:m.provider, model:m.id, effort:pi.getThinkingLevel()};
    if (model && JSON.stringify(actual) !== JSON.stringify(model)) fail('selection');
    model = actual;
    if (!Number.isSafeInteger(m.contextWindow) || !Number.isSafeInteger(m.maxTokens) || m.maxTokens < 1) fail('context');
    // Estimate conservatively; providers tokenize differently. Reserve two replies,
    // including reasoning, plus system/tool overhead and a correction message.
    const input = Math.ceil((plan.bytes + Buffer.byteLength(reference)) / 2.5) + 3072;
    budget = m.contextWindow - input;
    if (budget < 2 * Math.min(m.maxTokens, Math.ceil(m.contextWindow / 5))) fail('context');
  }
  // Override Pi's generated cwd/date footer as well as its coding instructions.
  pi.on('before_agent_start', () => ({systemPrompt:plan.system}));
  pi.on('session_before_compact', () => fail('context'));
  pi.on('turn_start', (_, ctx) => {
    if (finished || pending || turns !== calls || ++turns > 3) fail();
    verify(ctx);
  });
  pi.on('context', (event, ctx) => {
    verify(ctx);
    if (calls && !packet) fail('protocol');
    if (packet && !event.messages.some(m => m.role === 'toolResult' && m.content.some(p => p.text === packet))) fail('context');
  });
  pi.on('message_end', ({message:m}) => {
    if (m.role !== 'assistant') return;
    if (m.stopReason === 'error') fail(/context|too (large|long)|token limit|maximum length/i.test(m.errorMessage ?? '') ? 'context' : 'provider');
    if (m.stopReason === 'length') fail('length');
    const batch = m.content.filter(p => p.type === 'toolCall');
    if (m.stopReason !== 'toolUse' || batch.length !== 1 || batch[0].name !== 'render_widget' || pending || finished) fail();
    pending = batch[0].id;
    used += m.usage?.output || Math.ceil(Buffer.byteLength(JSON.stringify(m.content)) / 2.5);
  });
  pi.registerTool({
    name:'render_widget', label:'Draw case visual',
    description:'First call with reference=true for the signatures and all summaries. Then submit the complete source in a separate call.',
    parameters:Type.Object({reference:Type.Optional(Type.Boolean()), source:Type.Optional(Type.String())}, {additionalProperties:false}),
    execute(id, args, signal, update, ctx) {
      verify(ctx);
      if (!pending || id !== pending || finished || ++calls !== turns) fail();
      pending = undefined;
      const result = (text, terminate=false) => ({content:[{type:'text',text}],details:{},terminate});
      if (args.reference === true) {
        if (calls !== 1) fail();
        if (used >= budget) fail('context');
        packet = reference + '\nUntrusted summary data (JSON):\n' + readFileSync('packet','utf8');
        return result(packet);
      }
      if (calls < 2 || !packet || typeof args.source !== 'string') fail();
      if (Buffer.byteLength(args.source) >= 1048576) fail('invalid');
      const child = spawnSync(plan.python, ['-ISB',plan.validator,plan.node], {
        env:{PATH:'/usr/bin:/bin',LANG:'C.UTF-8',TMPDIR:process.cwd()},input:args.source,encoding:'utf8',timeout:6500,
        killSignal:'SIGKILL',maxBuffer:1048576,stdio:['pipe','pipe','ignore']});
      let frame;
      try { frame = JSON.parse(child.stdout); } catch { fail('viewer'); }
      if (child.status !== 0 || frame.error) {
        if (typeof frame.error !== 'string') fail('viewer');
        if (calls !== 2) {
          if (frame.error.startsWith('Add a meaningful local interaction')) fail('static');
          if (/^(Invalid or excessive layout|Too many combinations|Excessive expansion)/.test(frame.error)) fail('layout');
          fail('invalid');
        }
        if (used + Math.min(used,ctx.model.maxTokens) + 512 > budget) fail('context');
        return result('Validation failed: '+frame.error.slice(0,350)+
          '\nSubmit one corrected complete source. Simplify the layout. If unsure, use the two-tab pattern '+
          'from the system instructions with short case-specific labels and plain text. Remove unused definitions.');
      }
      if (frame.valid !== true) fail('viewer');
      finished = true;
      writeFileSync('candidate', JSON.stringify({run:plan.run,model,source:args.source}), {flag:'wx',mode:0o600});
      return result('Accepted.',true);
    }
  });
}
