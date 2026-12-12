// Focus offline data policy, adapted from KidAgent's local visual viewer.
import { compile, LANG_VERSION, LIMITS, SPECS, TARGET_HELP, showType, type El } from './src/lang/library.ts';
import { parseProgram, type Expr } from './src/lang/parse.ts';
import { renderTree } from './src/blocks/render.ts';
import { newState, type Target, type WState } from './src/blocks/types.ts';

export { LANG_VERSION };
const allowed = new Set(`Stack Text Card Callout Table Metric BarChart LineChart AreaChart PieChart RadarChart Series
Dag DagNode Graph GraphNode GraphEdge Tabs TabItem Faq FaqItem Tooltip Entity Relation Erd GeoPoint GeoMap
InfraNode InfraZone InfraLink InfraMap SeqParticipant SeqMessage SeqNote SeqGroup SequenceDiagram`.split(/\s+/));
export const printable = (s: string) => !/[\p{Cc}\p{Cs}\p{Cf}]/u.test(s);
const markup = /`|!\s*\[|\[[^\n]*\]\s*[:(\[]|(?:\b(?:https?|ftp|file|mailto|javascript):|\bwww\.|\bdata:[^\s]+[,;])|<\/?[a-z!][^>]*>/iu;
const rich = /^(?: {4}|\s*(?:#{1,6}\s|>|[-*+]\s|\d+\.\s|~{3}|\|))|\*[^*\n]+\*|_[^_\n]+_|~~/m;

export function localTarget(t: Target) {
  return t.kind === 'tab' || t.kind === 'faq' ||
    ((t.kind === 'tip' || t.kind === 'node') && !!(t.tip?.detail || t.tip?.full) && !t.tip?.code && !t.tip?.link);
}

export function layout(root: El, width: number, state: WState) {
  const {block, warnings} = renderTree(root, width, state, {settings: {tableMinCol: 10, scrollStep: 6}});
  if (warnings.length || !block.rows.length || block.rows.length > 900 || block.w > width || block.targets.length > 1200)
    throw Error(`Invalid or excessive layout at ${width} columns. Shorten labels or simplify.`);
  return block;
}

export function validate(source: unknown): El {
  if (typeof source !== 'string' || !source.trim() || source.length > LIMITS.source || !printable(source.replaceAll('\n', '')))
    throw Error(`Use printable source of at most ${LIMITS.source} characters.`);
  const prog = parseProgram(source);
  if (prog.errors.length) throw Error(prog.errors.slice(0, 2).join(' ').slice(0, 300));
  if (prog.order[0] !== 'root') throw Error('Put root first.');
  let work = 0, chars = 0, components = 0;
  const reached = new Set(['root']), active = new Set(['root']);
  function walk(x: Expr, depth: number) {
    if (++work > 30000 || depth > 96) throw Error('Excessive expansion or nesting.');
    switch (x.k) {
      case 'call':
        if (!allowed.has(x.name) || ++components > LIMITS.elements) throw Error(`Unsupported or excessive components at line ${x.line}.`);
        x.args.forEach(a => walk(a, depth + 1));
        break;
      case 'arr': x.items.forEach(a => walk(a, depth + 1)); break;
      case 'ref': {
        const target = prog.statements.get(x.name);
        if (!target || active.has(x.name)) throw Error(`Missing or cyclic reference at line ${x.line}.`);
        reached.add(x.name); active.add(x.name);
        walk(target.expr, depth + 1);
        active.delete(x.name);
        break;
      }
      case 'str':
        if ((chars += x.v.length) > 250000 || !printable(x.v.replaceAll('\n', '')) || markup.test(x.v))
          throw Error(`Use concise plain text without links, images or controls at line ${x.line}.`);
        break;
      case 'num':
        if (!Number.isFinite(x.v) || Math.abs(x.v) > 1e15) throw Error('Use finite, bounded numbers.');
        break;
      case 'bool': case 'null': break;
      default: throw Error('No actions or objects.');
    }
  }
  walk(prog.statements.get('root')!.expr, 0);
  if (reached.size !== prog.statements.size) throw Error('Remove unused definitions.');
  const c = compile(source, {mode:'strict'});
  if (!c.ok || !c.root) throw Error(c.errors.slice(0, 2).join(' ').slice(0, 300) || 'Invalid widget.');
  function check(el: El) {
    const p = el.props;
    if ((el.type === 'Tooltip' && ['code','language','link','linkLabel'].some(k => p[k] !== undefined)) ||
        (el.type === 'Text' && p.variant === 'code') || rich.test(p.answer ?? p.detail ?? ''))
      throw Error('Use plain text for details, not code, links or Markdown.');
    if (p.height != null && (!Number.isInteger(p.height) || p.height < 1 || p.height > 100))
      throw Error('Chart height must be between 1 and 100 rows.');
    if (el.type === 'Tabs' && (p.items.some((t: El) => !t.props.content.length || !t.props.label.trim()) ||
        new Set(p.items.map((t: El) => t.props.label)).size !== p.items.length)) throw Error('Use distinct, named tabs with content.');
    if (el.type === 'FaqItem' && (!p.question.trim() || !p.answer.trim())) throw Error('Give reveals a label and an answer.');
    const nested = (value: any) => {
      if (Array.isArray(value)) value.forEach(nested);
      else if (value && typeof value === 'object') check(value);
    };
    Object.values(p).forEach(nested);
  }
  check(c.root);
  for (const width of [20, 42, 78, 120]) {
    const pending: WState[] = [newState()];
    const seen = new Set<string>();
    let layouts = 0;
    const draw = (state: WState) => {
      if (++layouts > 300) throw Error('Too many combinations of panels and details.');
      return layout(c.root!, width, state);
    };
    while (pending.length) {
      const state = pending.pop()!;
      const key = JSON.stringify(Object.entries(state.tab).filter(([, i]) => i !== 0).sort());
      if (seen.has(key)) continue;
      seen.add(key);
      const block = draw(state);
      let interactive = false;
      for (const t of block.targets) {
        if (!localTarget(t)) continue;
        if (t.kind === 'tab') {
          const last = t.id.lastIndexOf(':'), group = t.id.slice(4, last), index = Number(t.id.slice(last + 1));
          if ((state.tab[group] ?? 0) !== index) {
            interactive = true;
            pending.push({...newState(), tab: {...state.tab, [group]: index}});
          }
        } else if (t.kind === 'faq') {
          interactive = true; state.faq[t.id] = true;
        } else {
          if (t.tip?.detail?.trim()) interactive = true;
          draw({...state, tip:t.id});
        }
      }
      if (seen.size === 1 && !interactive) throw Error('Add a meaningful local interaction: distinct tabs, a reveal or a labelled detail.');
      if (Object.keys(state.faq).length) draw(state);
    }
  }
  return c.root;
}

export function reference() {
  const signatures = SPECS.filter(s => allowed.has(s.name)).map(s => {
    const params = s.name === 'Tooltip' ? s.params.slice(0, 3) : s.params;
    return `${s.name}(${params.map(p => `${p.name}${p.opt ? '?' : ''}: ${p.name === 'variant' && s.name === 'Text' ? 'title|heading|body|muted' : showType(p.t)}`).join(', ')}) ${TARGET_HELP[s.name] ?? ''}`.trimEnd();
  });
  return ['OpenUI Lang: root = Stack([...]) first. One assignment per line; globally unique identifiers, no unused definitions. Double-quoted strings, positional arguments, null for skipped optional arguments, arrays. Short labels. Plain text only. No links, Markdown, pictures, code or actions. Include meaningful local interaction.',
    'Dag edges are [fromId,toId] pairs; Graph uses GraphEdge. Table tooltip targets are one-based: row:1, col:Name or cell:1.Name. Supply both hint and detail. Use only these signatures:', ...signatures].join('\n');
}
