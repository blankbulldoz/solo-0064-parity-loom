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

export function showHandoff(progress) {
  const panel = by('handoff');
  panel.hidden = !progress;
  by('handoff-begin-form').hidden = Boolean(progress);
  if (!progress) return;
  const {target, blocks, blocked, state} = progress;
  by('handoff-text').textContent =
    `目标 ${target.members} 成员 · ${target.stripes} 条带 · ${target.block_bytes} B/块；` +
    `已复制 ${blocks.copied}/${blocks.total}，待追平 ${blocks.outstanding}（其中新覆盖 ${blocks.dirty}）。状态：${state === 'cutover' ? '已切换' : '复制中'}。`;
  by('handoff-progress').max = Math.max(1, blocks.total);
  by('handoff-progress').value = blocks.total - blocks.outstanding;
  const blockedBox = by('handoff-blocked');
  if (blocked) {
    blockedBox.hidden = false;
    blockedBox.textContent = `卡在源条带 ${blocked.source_stripe} · LBA ${blocked.lba}（目标条带 ${blocked.target_stripe}）：${blocked.message}`;
  } else {
    blockedBox.hidden = true;
  }
  by('handoff-cutover').disabled = state !== 'copying' || blocks.outstanding !== 0 || Boolean(blocked);
  by('handoff-step-form').hidden = state === 'cutover';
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
