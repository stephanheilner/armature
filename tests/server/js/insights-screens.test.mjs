import assert from 'node:assert/strict';
import { test } from 'node:test';

// A small DOM: enough tree operations for the Insights page frame and its states to run under node.
class FakeNode {
  constructor() {
    this.parent = null;
  }

  get isConnected() { return Boolean(this.connected) || Boolean(this.parent?.isConnected); }

  replaceWith(...nodes) {
    const parent = this.parent;
    if (!parent) return;
    const at = parent.children.indexOf(this);
    for (const node of nodes) node.parent = parent;
    parent.children.splice(at, 1, ...nodes);
    this.parent = null;
  }
}
class FakeText extends FakeNode {
  constructor(text) {
    super();
    this.text = String(text);
  }
}
class FakeElement extends FakeNode {
  constructor(tag) {
    super();
    this.tag = tag;
    this.attributes = {};
    this.children = [];
    this.listeners = {};
    this.className = '';
    this.style = {};
    this.value = '';
    const classes = new Set();
    this.classList = { add: (name) => classes.add(name), remove: (name) => classes.delete(name), contains: (name) => classes.has(name) };
  }

  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  get firstChild() { return this.children[0] || null; }
  get childNodes() { return [...this.children]; }

  append(...nodes) {
    for (const node of nodes) {
      node.parent?.removeChild(node);
      node.parent = this;
      this.children.push(node);
    }
  }

  removeChild(node) {
    this.children = this.children.filter((child) => child !== node);
    node.parent = null;
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.append(...nodes.map((node) => (typeof node === 'string' ? new FakeText(node) : node)));
  }

  set textContent(text) { this.replaceChildren(new FakeText(text)); }
  get textContent() { return texts(this).join(''); }
  querySelector() { return null; }
}
globalThis.Node = FakeNode;
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_, tag) => new FakeElement(tag),
  createTextNode: (text) => new FakeText(text),
  activeElement: null,
  title: '',
};
globalThis.location = { hash: '', pathname: '/', search: '' };
globalThis.history = { replaceState: () => {} };
globalThis.requestAnimationFrame = () => 0;

const STATIC = new URL('../../../armature/server/static/', import.meta.url);
const { page, reloader } = await import(new URL('views/insights/index.js', STATIC));
const { errorState } = await import(new URL('views/insights/ui.js', STATIC));
const people = await import(new URL('views/insights/people.js', STATIC));
const person = await import(new URL('views/insights/person.js', STATIC));
const pr = await import(new URL('views/insights/pr.js', STATIC));

function texts(node) {
  if (node instanceof FakeText) return [node.text];
  if (node instanceof FakeElement) return node.children.flatMap(texts);
  return [];
}
const words = (node) => texts(node).join(' ').replace(/\s+/g, ' ');
const find = (node, test) => (test(node) ? node : (node.children || []).map((child) => find(child, test)).find(Boolean) || null);
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

function context({ lead = true, api = async () => ({}), aborted = false } = {}) {
  return {
    lead, signal: { aborted }, query: new URLSearchParams(), args: [], team: { id: 't1' }, repos: [], slots: new Map(),
    teamControl: () => null, setQuery: async () => {}, findRepo: () => null, api,
    links: { people: () => '#/insights/people', person: (id) => `#/insights/person/${id}`, findings: () => '#/insights/findings', overview: () => '#/insights' },
  };
}

test('an error says what failed and what to do, by cause', () => {
  assert.equal(words(errorState('the team overview', { status: 0, message: 'Could not reach the server.' }, null)), 'Couldn’t load the team overview. The server didn’t respond.');
  assert.equal(words(errorState('people', { status: 403, message: 'Forbidden' }, null)), 'Couldn’t load people. You don’t have access to this.');
  assert.equal(words(errorState('findings', { status: 500, message: 'Database is locked.' }, null)), 'Couldn’t load findings. Database is locked.');
  const retry = find(errorState('findings', { status: 500, message: 'x' }, () => {}), (node) => node.tag === 'button');
  assert.equal(words(retry), 'Try again');
});

test('a failed load shows the error, and Try again loads the page again', async () => {
  const body = new FakeElement('div');
  let calls = 0;
  const load = async () => {
    calls += 1;
    if (calls === 1) throw Object.assign(new Error('Database is locked.'), { status: 500 });
    return { n: 3 };
  };
  await page(body, context(), { question: 'How is the team doing?', what: 'the team overview', load, draw: (data) => new FakeText(`Loaded ${data.n}`) });
  assert.ok(words(body).includes('Couldn’t load the team overview. Database is locked. Try again'));
  find(body, (node) => node.tag === 'button').listeners.click();
  await settle();
  assert.equal(calls, 2);
  assert.ok(words(body).includes('Loaded 3'));
  assert.ok(!words(body).includes('Couldn’t load'));
});

test('a page whose route was left draws nothing when its data arrives', async () => {
  const body = new FakeElement('div');
  await page(body, context({ aborted: true }), { question: 'Q?', what: 'x', load: async () => ({}), draw: () => new FakeText('Drawn') });
  assert.ok(!words(body).includes('Drawn'));
  assert.ok(find(body, (node) => node.attributes?.['aria-busy'] === 'true'));
});

test('a reload that finishes after a newer one never replaces it', async () => {
  const body = new FakeElement('div');
  body.connected = true;
  const pending = [];
  const reload = reloader(body, (fresh) => new Promise((resolve) => pending.push(() => { fresh.append(new FakeText(`render ${pending.length}`)); resolve(); })), { aborted: false });
  const first = reload();
  const second = reload();
  assert.ok(body.classList.contains('in-stale'));
  pending[1]();
  assert.equal(await second, true);
  assert.equal(words(body), 'render 2');
  pending[0]();
  assert.equal(await first, false);
  assert.equal(words(body), 'render 2');
  assert.ok(!body.classList.contains('in-stale'));
});

test('People shows the no-permission state below team lead, without asking the server', async () => {
  const body = new FakeElement('div');
  let asked = false;
  await people.render(body, context({ lead: false, api: async () => { asked = true; return {}; } }));
  assert.equal(asked, false);
  assert.ok(words(body).includes('People pages are visible to team leads.'));
  assert.ok(words(body).includes('Ask an admin for the team lead role to see how everyone contributes.'));
});

test('A person page someone may not see, and one that does not exist, each get their own state', async () => {
  const denied = new FakeElement('div');
  await person.render(denied, { ...context({ lead: false, api: async () => { throw Object.assign(new Error('no'), { status: 403 }); } }), args: ['person', 'p9'] });
  assert.ok(words(denied).includes('People pages are visible to team leads and to the person themself.'));
  assert.ok(words(denied).includes('Ask an admin for the team lead role'));

  const missing = new FakeElement('div');
  await person.render(missing, { ...context({ api: async () => { throw Object.assign(new Error('no'), { status: 404 }); } }), args: ['person', 'gone'] });
  assert.ok(words(missing).includes('No such person'));
  assert.ok(words(missing).includes('This person isn’t on the team, or was merged into someone else.'));
  assert.ok(find(missing, (node) => node.tag === 'a' && node.attributes.href === '#/insights/people'));

  const broken = new FakeElement('div');
  await person.render(broken, { ...context({ api: async () => { throw Object.assign(new Error('Database is locked.'), { status: 500 }); } }), args: ['person', 'p1'] });
  assert.ok(words(broken).includes('Couldn’t load this person. Database is locked.'));
});

test('the Person route takes a person id or a GitHub login', async () => {
  const asked = [];
  const api = async (path) => { asked.push(path); throw Object.assign(new Error('no'), { status: 404 }); };
  await person.render(new FakeElement('div'), { ...context({ api }), args: ['person', 'mei-chen'] });
  await person.render(new FakeElement('div'), { ...context({ api }), args: ['person', 'ed91e2c1-f35a-4cce-bb05-ab49df2c7be9'] });
  assert.deepEqual(asked, ['/api/teams/t1/insights/people/by-login/mei-chen?days=30', '/api/teams/t1/insights/people/ed91e2c1-f35a-4cce-bb05-ab49df2c7be9?days=30']);
  assert.equal(person.isPersonId('ED91E2C1-F35A-4CCE-BB05-AB49DF2C7BE9'), true);
  assert.equal(person.isPersonId('octocat'), false);
});

test('the pull request route reads repo and number, and an unknown repo is a missing page without a request', async () => {
  const asked = [];
  const api = async (path) => { asked.push(path); throw Object.assign(new Error('no'), { status: 404 }); };
  const repoCtx = (findRepo) => ({ ...context({ api }), findRepo, links: { ...context().links, repo: () => '#/insights/repo/lib', pr: () => null } });
  await pr.render(new FakeElement('div'), { ...repoCtx((token) => (token === 'lib' ? { id: 'r1', name: 'lib' } : null)), args: ['pr', 'lib', '12'] });
  await pr.render(new FakeElement('div'), { ...repoCtx(() => null), args: ['pr', 'p77'] });
  assert.deepEqual(asked, ['/api/teams/t1/insights/repos/r1/prs/12', '/api/teams/t1/insights/prs/p77']);
  const missing = new FakeElement('div');
  await pr.render(missing, { ...repoCtx(() => null), args: ['pr', 'nope', '12'] });
  assert.equal(asked.length, 2);
  assert.ok(words(missing).includes('No such pull request'));
});
