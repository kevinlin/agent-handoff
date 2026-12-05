// Exercise the shipped shell with a small DOM, without a browser dependency.
// `html` is the page the server sends (injected markdown blocks and embedded
// payload included); every executable <script> of it runs, in order, as a browser would.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {html, payload, hostile} = JSON.parse(fs.readFileSync(0, 'utf8'));
class Element {
  constructor(tag = 'div') { this.tag = tag; this.children = []; this.attrs = {}; this.listeners = {}; this.style = {}; this.hidden = false; this.classList = {toggle() {}}; }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text || ''; }
  set innerHTML(value) { this.markup = String(value); this.children = []; sinks.push(this.markup); }
  get innerHTML() { return this.markup || ''; }
  append(node) { this.children.push(node); }
  setAttribute(key, value) { this.attrs[key] = value; }
  getAttribute(key) { return this.attrs[key]; }
  set src(value) { this.attrs.src = value; }
  addEventListener(event, callback) { this.listeners[event] = callback; }
  focus() { this.focused = true; }
}
const sinks = [];   // every string assigned as markup, in order
const elements = new Map();
const get = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
const tabs = ['overview', 'goal', 'transcript', 'cost', 'facts', 'denials'].map(name => {
  const tab = get('tab-' + name); tab.id = 'tab-' + name; tab.setAttribute('aria-controls', name); return tab;
});
const embedded = html.match(/<script id="handoff-payload" type="application\/json">([\s\S]*?)<\/script>/);
assert.ok(embedded, 'the served page carries its payload');
assert.deepEqual(JSON.parse(embedded[1]), payload);
get('handoff-payload').textContent = embedded[1];
const document = {getElementById: get, createElement: tag => new Element(tag), querySelectorAll: () => tabs};
// `window` is the context's own global, so `window.HandoffViewer` is also `HandoffViewer`.
const sandbox = {document, navigator: {clipboard: {writeText: async () => {}}}};
sandbox.window = sandbox;
vm.createContext(sandbox);
const scripts = [...html.matchAll(/<script(?![^>]*\btype=)[^>]*>([\s\S]*?)<\/script>/g)];
assert.equal(scripts.length, 3, 'vendor-marked, viewer-markdown and the shell');
for (const script of scripts) vm.runInContext(script[1], sandbox);
get('tab-cost').listeners.click();
assert.equal(get('cost-frame').attrs.src, payload.cost_url);
get('tab-transcript').listeners.click();
assert.equal(get('transcript-frame').attrs.src, payload.jobs[0].url);
assert.equal(get('transcript-frame').hidden, false);
get('job-select').value = payload.jobs[1].job_id;
get('job-select').listeners.change();
assert.equal(get('transcript-frame').attrs.src, payload.jobs[1].url);
get('tab-facts').listeners.keydown({key: 'ArrowRight', preventDefault() {}});
assert.equal(get('tab-denials').attrs['aria-selected'], 'true');
assert.equal(get('tab-denials').focused, true);
assert.equal(get('facts').hidden, true);
assert.equal(get('denials').hidden, false);
get('tab-overview').listeners.keydown({key: 'ArrowRight', preventDefault() {}});
assert.equal(get('tab-goal').attrs['aria-selected'], 'true', 'Goal is the second tab');
assert.equal(get('goal').hidden, false);
assert.equal(get('overview').hidden, true);
function visit(node, fn) { fn(node); for (const child of node.children) visit(child, fn); }
for (const element of elements.values()) visit(element, node => {
  assert.ok(!node.attrs.src || node.attrs.src.includes('?token=fixture-token'));
  assert.ok(!Object.keys(node.attrs).some(key => /^on/i.test(key)));
  assert.ok(!['img', 'svg', 'script'].includes(node.tag)); // All new data nodes are inert.
});
if (payload.overview.image) {
  assert.equal(get('timeline').attrs.src, payload.overview.image);
  assert.equal(get('diagram').hidden, false);
  assert.equal(get('toggle-wrap').hidden, !payload.overview.mapped);
  if (payload.overview.mapped) {
    const buttons = get('overlay').children;
    assert.equal(buttons.length, payload.overview.hotspots.length);
    buttons[0].listeners.click();
    assert.equal(get('tab-facts').attrs['aria-selected'], 'true');
    buttons.find((_, i) => payload.overview.hotspots[i].job === 'job-a').listeners.click();
    assert.equal(get('transcript-frame').attrs.src, payload.jobs[0].url);
  }
} else {
  assert.equal(get('generation').hidden, false);
  assert.equal(get('prompt').textContent, payload.prompt);
}

// The Goal tab.
const body = get('goal-body');
assert.equal(body.children.some(node => node.tag === 'details'), !payload.goal.matched && !!payload.goal.raw);
if (!payload.goal.matched) assert.equal(body.children[0].textContent, 'no goal file matches this receipt');
else {
  const provenance = body.children.find(node => node.className === 'banner');
  assert.equal(provenance.textContent, payload.goal.source === 'snapshot'
    ? 'Saved with this receipt' : 'Working-tree goal.md, matched by jobId');
}
const goalRoot = payload.goal.matched ? body : body.children.find(node => node.tag === 'details');
const headings = [];
visit(goalRoot, node => { if (node.tag === 'h3') headings.push(node.textContent); });
assert.deepEqual(headings, payload.goal.sections.map(section => section.heading), 'every section, in order');
// A job id that matches an indexed job is a button into its transcript.
let jobButtons = 0;
visit(goalRoot, node => { if (node.tag === 'button' && node.className === 'link') jobButtons += 1; });
const idColumn = payload.goal.tasks ? payload.goal.tasks.headers.indexOf('jobId') : -1;
assert.equal(jobButtons, payload.goal.tasks ? payload.goal.tasks.rows.filter(row =>
  payload.jobs.some(job => job.job_id === row[idColumn].replace(/^`|`$/g, ''))).length : 0);

// Everything the shell turned into markup is markdown output, checked as markup: an
// escaped `&lt;img onerror=bad&gt;` is inert text, so a substring scan would flag it wrongly.
const ALLOWED_TAGS = new Set(['p','br','hr','a','img','em','strong','del','code',
  'pre','blockquote','ul','ol','li','h1','h2','h3','h4','h5','h6',
  'table','thead','tbody','tr','th','td']);
const ALLOWED_ATTRS = new Set(['href','src','alt','title','class','rel','align']);
const SAFE_SCHEME = /^(https?:|mailto:|#)/i;
function markupViolations(rendered) {
  const found = [];
  for (const m of rendered.matchAll(/<\/?([a-zA-Z][\w-]*)((?:\s+[^<>]*)?)\/?>/g)) {
    const tag = m[1].toLowerCase();
    if (!ALLOWED_TAGS.has(tag)) { found.push(`tag <${tag}>`); continue; }
    for (const a of (m[2] || '').matchAll(/([a-zA-Z-]+)\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/g)) {
      const name = a[1].toLowerCase();
      const value = a[2].replace(/^["']|["']$/g, '');
      if (!ALLOWED_ATTRS.has(name)) found.push(`attr ${name}`);
      if ((name === 'href' || name === 'src') && !SAFE_SCHEME.test(value.trim()))
        found.push(`scheme ${value}`);
    }
  }
  return found;
}
assert.ok(sinks.length > 0, 'the goal reached the page as markdown');
for (const markup of sinks) assert.deepEqual(markupViolations(markup), [], markup);
if (hostile) {
  // A placeholder cell is the text `-`, never an empty list item.
  assert.ok(sinks.includes('-'), 'a "-" task cell renders as "-"');
  assert.ok(sinks.every(markup => markup !== '-' || !/<(ul|li)>/.test(markup)));
  // A line-oriented section keeps its line breaks.
  assert.ok(sinks.some(markup => /status: consensus<br>\s*round 1: job-x/.test(markup)), 'one line per line');
  // The hostile input is in a section and in a task cell; both must survive as visible text.
  assert.ok(sinks.some(markup => /&lt;img src=x onerror=bad&gt;/.test(markup)), 'hostile tag shown as text');
  assert.ok(sinks.filter(markup => /&lt;img src=x onerror=bad&gt;/.test(markup)).length >= 2, 'in a section and in a cell');
  assert.ok(sinks.every(markup => !/href="javascript:/i.test(markup) && !/src="javascript:/i.test(markup)));
  assert.ok(sinks.some(markup => /javascript:alert\(1\)/.test(markup)), 'unsafe link target shown as text');
}
let hostileVisible = false;
for (const node of elements.values()) visit(node, child => { if (child.textContent.includes('<img onerror=bad>')) hostileVisible = true; });
assert.ok(hostileVisible);
console.log('Shell tabs, authenticated resources, hotspots, goal markdown, and text-only evidence: OK');
