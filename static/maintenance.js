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

const scopeText = scope => scope ? `逻辑地址 ${scope.start} 起 ${scope.count} 块` : '未指定（按条带顺序）';
const currentText = {valid:'当前有效', rework:'已尝试·待再补', blocked:'已尝试·暂阻塞'};
const currentTone = {valid:'good', rework:'warn', blocked:'bad'};

export function showProgress(progress) {
  by('rebuild').hidden = !progress;
  if (!progress) return;
  const counts = `当前有效 ${progress.valid.length} 条 · 还要再补 ${progress.remaining.length} 条`;
  by('rebuild-text').textContent = `成员 ${progress.member} · ${counts} · 急用范围 ${scopeText(progress.urgent)} · 已进行 ${progress.rounds} 轮。`;
  by('rebuild-progress').max = Math.max(1, progress.written);
  by('rebuild-progress').value = progress.written ? progress.done : 0;
  by('activate').disabled = progress.remaining.length !== 0;

  const rows = progress.attempted.map(entry => {
    const scheduled = entry.urgent || entry.kind === 'urgent' ? '急用' : '冷区';
    const reason = entry.reason?.code === 'unrecoverable' ? '缺可信片段' : '';
    const state = el('span', `${currentText[entry.current]}${reason ? `（${reason}）` : ''}`, `tag ${currentTone[entry.current]}`);
    return [entry.stripe, scheduled, entry.attempts, entry.round, state];
  });
  const pending = progress.remaining.length ? progress.remaining.join('、') : '—';
  const blocked = progress.blocked.length ? ` · 暂阻塞 ${progress.blocked.join('、')}` : '';
  by('rebuild-detail').replaceChildren(
    el('p', `待再补 ${pending}${blocked}`, 'rebuild-note'),
    ...(rows.length ? [table(['条带','类别','尝试次数','轮次','状态'], rows)] : []));
}

export function showInventory(result) {
  by('inventory').replaceChildren(table(['成员','当前字节','历史字节','未识别','缺件'], result.members.map(member =>
    [member.member,member.bytes.current,member.bytes.retained,member.bytes.unrecognized,member.missing_current])));
}

export function showReport(report) {
  const summary = el('p', `报告 ${report.id} · 修订 ${report.revision} · ${report.members.map(member => `成员 ${member.slot} ${label(member.state)}`).join('、')}`);
  const rows = report.stripes.map(stripe => [stripe.stripe,tag(stripe.state),stripe.invalid.length ? stripe.invalid.join('、') : '—']);
  by('report').replaceChildren(summary, table(['条带','检查结论','不可用成员'], rows));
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
