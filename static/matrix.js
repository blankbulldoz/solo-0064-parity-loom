import {by, el, setTag, tag} from './dom.js';

export function showMap(result, overview, selected, select) {
  const head = el('tr');
  head.append(el('th', '条带'));
  for (const member of overview.members) {
    const column = el('th', `成员 ${member.slot}`);
    column.title = `介质代次 ${member.epoch}`;
    head.append(column);
  }
  const rows = result.stripes.map(stripe => {
    const line = el('tr', null, stripe.index === selected ? 'selected' : '');
    const rowHead = el('th');
    rowHead.scope = 'row';
    const pick = el('button', String(stripe.index).padStart(2, '0'), 'matrix-select');
    pick.type = 'button';
    pick.setAttribute('aria-pressed', String(stripe.index === selected));
    pick.setAttribute('aria-label', `检查条带 ${stripe.index}`);
    pick.addEventListener('click', () => select(stripe.index));
    rowHead.append(pick);
    line.append(rowHead);
    for (const fragment of stripe.fragments) {
      const cell = el('td');
      const kind = fragment.role === 'parity' ? 'parity' : 'data';
      const text = kind === 'parity' ? '校验' : `块 ${fragment.lba}`;
      cell.append(el('span', text, `cell ${kind}${stripe.version ? '' : ' implicit'}`));
      line.append(cell);
    }
    return line;
  });
  by('map').tHead.replaceChildren(head);
  by('map').tBodies[0].replaceChildren(...rows);
  const start = result.stripes[0].index;
  const end = result.stripes.at(-1).index;
  by('map-range').textContent = `条带 ${start}–${end} / 共 ${overview.geometry.stripes} 条 · 修订 ${result.revision}`;
  by('previous').disabled = start === 0;
  by('next').disabled = end + 1 >= overview.geometry.stripes;
}

export function showProbe(result, overview) {
  by('probe-title').textContent = `条带 ${result.stripe} · 探针`;
  by('probe-revision').textContent = `检查时修订 ${result.revision}`;
  setTag(by('probe-state'), result.state);
  by('probe-id').textContent = result.version ? `当前版本 ${result.version}` : '此条带尚未写入';
  const choices = [];
  const items = result.fragments.map(fragment => {
    const line = el('li');
    line.append(el('span', `成员 ${fragment.member}`), el('span', fragment.role === 'parity' ? '校验' : `逻辑块 ${fragment.lba}`));
    if (fragment.digest) {
      const fingerprint = el('span', fragment.digest.slice(0, 8), 'digest mono');
      fingerprint.title = fragment.digest;
      line.append(fingerprint);
    }
    line.append(tag(fragment.health));
    if (result.state === 'recoverable' && result.invalid.includes(fragment.member) &&
        overview.members[fragment.member].state === 'online') choices.push(el('option', fragment.member));
    return line;
  });
  by('fragments').replaceChildren(...items);
  by('repair-form').elements.member.replaceChildren(...choices);
  by('repair-form').hidden = !choices.length;
}
