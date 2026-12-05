import {by, el, label, table, tag} from './dom.js';

export function showMembers(overview, operate) {
  const items = overview.members.map(member => {
    const line = el('li');
    line.append(el('span', `成员 ${member.slot}`), tag(member.state), el('small', `代次 ${member.epoch}`, 'mono'));
    const buttons = el('div', null, 'member-actions');
    const choices = member.state === 'online' ? [['offline','隔离']] :
      member.state === 'offline' ? [['reattach','复验归位'],['begin','换盘']] : [];
    for (const [route, title] of choices) {
      const button = el('button', title);
      button.type = 'button';
      button.setAttribute('aria-label', `${title}成员 ${member.slot}`);
      button.addEventListener('click', () => operate(route, {member:member.slot}, button));
      buttons.append(button);
    }
    line.append(buttons);
    return line;
  });
  by('members').replaceChildren(...items);
}

export function showProgress(progress) {
  by('rebuild').hidden = !progress;
  if (!progress) return;
  by('rebuild-text').textContent = `成员 ${progress.member} 已验证 ${progress.done}/${progress.written} 条，待处理 ${progress.remaining.length} 条。`;
  by('rebuild-progress').max = Math.max(1, progress.written);
  by('rebuild-progress').value = progress.written ? progress.done : 1;
  by('activate').disabled = progress.remaining.length !== 0;
}

export function showInventory(result) {
  by('inventory').replaceChildren(table(['成员','当前字节','历史字节','未识别','缺件'], result.members.map(member =>
    [member.member,member.bytes.current,member.bytes.retained,member.bytes.unrecognized,member.missing_current])));
}

export function showReport(report) {
  const origin = report.sweep ? ` · 任务 ${report.sweep.id} 批次 ${report.sweep.batch}` : '';
  const summary = el('p', `报告 ${report.id}${origin} · 修订 ${report.revision} · ${report.members.map(member => `成员 ${member.slot} ${label(member.state)}`).join('、')}`);
  const rows = report.stripes.map(stripe => [stripe.stripe,tag(stripe.state),stripe.invalid.length ? stripe.invalid.join('、') : '—']);
  by('report').replaceChildren(summary, table(['条带','检查结论','不可用成员'], rows));
}

export function showSweep(result) {
  const range = `条带 ${result.first}–${result.first + result.count - 1}`;
  const head = el('p', `任务 ${result.sweep} · ${range} · 每批上限 ${result.limit} · 已执行 ${result.batches} 批 · 当前修订 ${result.revision}`);
  const state = el('p', result.done ? '范围已全覆盖，可按预算指定条带重验。' : `还欠 ${result.pending.length} 条首次观察：${result.pending.join('、')}`);
  const rows = result.stripes.map(entry => {
    if (entry.class === 'pending') return [entry.stripe,tag('pending'),'—','—','—','—'];
    const obs = entry.observation;
    const causes = entry.causes ? entry.causes.map(label).join('、') : '—';
    const fresh = entry.class === 'current' ? (entry.reverified ? '本轮已复验' : '本轮未复验') : '—';
    return [entry.stripe,tag(entry.class),label(obs.state),causes,fresh,`报告 ${obs.report} · 批次 ${obs.batch} · 修订 ${obs.revision}`];
  });
  by('sweep-report').replaceChildren(head, state,
    table(['条带','证据时效','检查结论','失效原因','介质复验','证据出处'], rows));
}

export function showEvents(items) {
  for (const record of items) {
    const row = el('div', null, 'event');
    row.append(el('span', `#${record.seq} ${label(record.kind)}`), el('small', `修订 ${record.revision}`));
    if ('member' in record.detail) row.append(el('small', `成员 ${record.detail.member}`));
    if ('start' in record.detail) row.append(el('small', `起始 ${record.detail.start} · ${record.detail.count} 块`));
    by('events').prepend(row);
  }
}
