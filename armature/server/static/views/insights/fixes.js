// "What fixes are waiting on me?" Proposed fixes for patterns that keep getting flagged.
import { element } from '../../dom.js';
import { page } from './index.js';
import { filters, section, select, skeletonRows } from './ui.js';
import { fixesAnswer } from './words.js';

export const QUESTION = 'What fixes are waiting on me?';

export const STATUSES = [
  ['waiting', 'Waiting for you', 'Waiting', 'New fixes are proposed each Monday from the past week’s flags.'],
  ['in_progress', 'In progress', 'In progress', 'No approved fixes are in progress. An approved fix opens as a draft pull request and stays here until it merges.'],
  ['done', 'Done', 'Done', 'No fixes have merged yet. Each merged fix will show how often its pattern was flagged before and since.'],
  ['declined', 'Declined', 'Declined', 'No fixes were declined.'],
];

export function render(body, ctx) {
  const status = STATUSES.some(([id]) => id === ctx.query.get('status')) ? ctx.query.get('status') : 'waiting';
  const filterBar = filters(ctx.teamControl(), select({
    label: 'Status', value: status, options: STATUSES.map(([id, , label]) => [id, label]), onChange: (value) => ctx.setQuery({ status: value === 'waiting' ? '' : value }),
  }));
  return page(body, ctx, {
    question: QUESTION, filterBar, what: 'fixes',
    skeleton: () => skeletonRows(3),
    load: () => ctx.api(`/api/teams/${encodeURIComponent(ctx.team.id)}/insights/fixes?status=${encodeURIComponent(status)}`),
    draw: (data, head) => {
      head.answerNode.replaceChildren(fixesAnswer(data));
      head.scopeNode.replaceChildren('A fix is proposed when the same pattern is flagged again and again. It can be a new automated check, a one-time cleanup, or a change to review or author guidance.');
      const [, title, , empty] = STATUSES.find(([id]) => id === status);
      const items = data[status] || [];
      return section({ title, count: items.length || null }, items.length ? element('p', { class: 'in-empty' }, `${items.length} items.`)
        : element('div', { class: 'in-explain' }, element('p', {}, empty),
          status === 'waiting' ? element('p', {}, element('a', { class: 'in-link', href: ctx.links.findings() }, 'See what keeps getting flagged')) : null));
    },
  });
}
