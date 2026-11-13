// "Is the extra model spend worth it?" Spend, where it goes, comparisons, and recommendations waiting for approval.
import { element } from '../../dom.js';
import { MEASURES, delta, figureText, modelName, specialistName } from './format.js';
import { daysFrom, page } from './index.js';
import { changeMark, emptyState, filters, periodSelect, ranked, section, select, skeletonRows, tile } from './ui.js';
import { modelsAnswer, scopeLine } from './words.js';

export const QUESTION = 'Is the extra model spend worth it?';
const SPEND_BETTER = { better: 'down', change: 'percent', unit: 'usd', digits: 2 };

export function render(body, ctx) {
  const { query } = ctx;
  const days = daysFrom(query, 90);
  const specialist = query.get('specialist') || '';
  const holder = element('span');
  const filterBar = filters(ctx.teamControl(), periodSelect(days, (value) => ctx.setQuery({ days: value })), holder);
  const params = new URLSearchParams({ days: String(days), ...(specialist ? { specialist } : {}) });
  return page(body, ctx, {
    question: QUESTION, filterBar, what: 'model spend',
    skeleton: () => [
      element('div', { class: 'in-tiles in-tiles-3', 'aria-hidden': 'true' }, ['spend', 'comparison_spend', 'cost_per_pr'].map((id) => tile({ measure: MEASURES[id], value: undefined, days }))),
      section({ title: 'Where the spend goes' }, skeletonRows(5)),
    ],
    load: () => ctx.api(`/api/teams/${encodeURIComponent(ctx.team.id)}/insights/models?${params}`),
    draw: (data, head) => {
      const names = (data.by_specialist || []).map((row) => row.name);
      if (specialist && !names.includes(specialist)) names.push(specialist);
      holder.replaceChildren(select({ label: 'Reviewer', value: specialist, options: [['', 'All reviewers'], ...names.map((name) => [name, specialistName(name)])], onChange: (value) => ctx.setQuery({ specialist: value }) }));
      head.answerNode.replaceChildren(modelsAnswer(data));
      head.scopeNode.replaceChildren(scopeLine({ scope: data.scope }));
      const pair = (key) => data[key] || {};
      const tiles = element('div', { class: 'in-tiles in-tiles-3' },
        tile({ measure: MEASURES.spend, value: pair('spend_usd').value ?? null, previous: pair('spend_usd').previous ?? null, days }),
        tile({ measure: MEASURES.comparison_spend, value: pair('comparison_spend_usd').value ?? null, previous: pair('comparison_spend_usd').previous ?? null, days, none: 'None yet' }),
        tile({ measure: MEASURES.cost_per_pr, value: pair('cost_per_reviewed_pr_usd').value ?? null, previous: pair('cost_per_reviewed_pr_usd').previous ?? null, days }));
      const spendList = (rows, label, nameOf) => ranked(rows.map((row) => ({
        name: nameOf(row.name), amount: row.spend_usd, value: figureText(row.spend_usd, 'usd', 2), after: changeMark(delta(row.spend_usd, row.previous, SPEND_BETTER, days)),
        onClick: label === 'By reviewer' ? () => ctx.setQuery({ specialist: row.name === specialist ? '' : row.name }) : null, current: label === 'By reviewer' && row.name === specialist,
      })), { label });
      const bySpecialist = data.by_specialist || [];
      const byModel = data.by_model || [];
      const where = (bySpecialist.length || byModel.length) ? element('div', { class: 'in-two' },
        element('div', {}, element('h3', { class: 'in-h3' }, 'By reviewer'), bySpecialist.length ? spendList(bySpecialist, 'By reviewer', specialistName) : emptyState('No spend by reviewer in this period.')),
        element('div', {}, element('h3', { class: 'in-h3' }, 'By model'), byModel.length ? spendList(byModel, 'By model', modelName) : emptyState('No spend by model in this period.')))
        : null;
      return [
        tiles,
        where ? section({ title: 'Where the spend goes', takeaway: bySpecialist.length > 1 ? 'Select a reviewer to see only its spend.' : null }, where) : null,
        section({ title: 'Comparisons' }, (data.comparisons || []).length ? null : explain(
          'No comparisons have run yet.',
          'A comparison reviews the same pull requests a second time with another model or effort level, for example concurrency at high effort against extra high. Each row will say what the change bought: the same findings for less, more real issues, or a difference within normal variation.',
        )),
        section({ title: 'Recommendations waiting for approval' }, (data.recommendations || []).length ? null : explain(
          'Nothing is waiting for your approval.',
          'When a comparison shows a cheaper setting finds the same issues, the change appears here with its evidence. Nothing changes until you approve it.',
        )),
      ];
    },
  });
}

function explain(first, second) {
  return element('div', { class: 'in-explain' }, element('p', {}, first), element('p', {}, second));
}
