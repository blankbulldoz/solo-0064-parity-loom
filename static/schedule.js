import {by, el, table, tag} from './dom.js';

const DEFAULT_PLAN = {
  windows: [
    {name: 'W1', capacity: 1, repair_quota: 1},
    {name: 'W2', capacity: 1, repair_quota: 1},
    {name: 'W3', capacity: 1, repair_quota: 1},
  ],
  members: [
    {member: 0, windows: [1, 2]},
    {member: 1, windows: [1]},
    {member: 2, windows: [0, 1]},
  ],
  repair_stripes: [0, 1, 2],
};

export function scheduleText() {
  return JSON.stringify(DEFAULT_PLAN, null, 2);
}

function assessmentRows(plan) {
  const rows = [];
  for (const stripe of plan.stripe_assessment) {
    const blocked = stripe.members
      .filter(entry => !entry.rebuildable)
      .map(entry => `成员${entry.member}`)
      .join('、');
    rows.push([
      stripe.stripe,
      stripe.bad.length ? stripe.bad.join('、') : '—',
      stripe.repairable ? tag('recoverable') : tag('unavailable'),
      stripe.repair_member === null ? '—' : `成员 ${stripe.repair_member}`,
      blocked || '全部可重建',
    ]);
  }
  return table(['条带', '现役坏片成员', '可先修', '修复槽位', '停用即不可重建的成员'], rows);
}

function windowRows(plan) {
  return table(['时段', '容量', '修复名额', '本段前先修条带', '同时停用成员', '检查'],
    plan.windows.map(window => [
      window.name, window.capacity, window.repair_quota,
      window.pre_repairs.length ? window.pre_repairs.join('、') : '—',
      window.members.length ? window.members.map(item => `成员 ${item}`).join('、') : '（不停用）',
      tag(window.check === 'pass' ? 'sound' : 'unavailable'),
    ]));
}

function blockerNode(blocker) {
  const line = el('li');
  line.append(el('b', `成员 ${blocker.member}`),
    el('span', blocker.blocker.reason, 'blocker-reason'));
  const meta = [];
  if (blocker.blocker.window !== undefined && blocker.blocker.window !== null) {
    meta.push(`时段 ${blocker.blocker.window}`);
  }
  if (blocker.blocker.stripe !== undefined && blocker.blocker.stripe !== null) {
    meta.push(`条带 ${blocker.blocker.stripe}`);
  }
  if (meta.length) line.append(el('small', meta.join(' · '), 'mono'));
  return line;
}

export function showSchedule(plan) {
  const host = by('linechange-result');
  host.replaceChildren();
  const summary = el('p', `覆盖 ${plan.covered}/${plan.total} 个待办成员 · 共需先修 ${plan.repair_count} 处`
    + `（依据修订 ${plan.revision} 的只读快照，阵列未改动）`);
  host.append(summary, el('h3', '可执行时段与前置修复'), windowRows(plan));
  if (plan.unscheduled.length) {
    const list = el('ul', null, 'blockers');
    for (const item of plan.unscheduled) list.append(blockerNode(item));
    host.append(el('h3', '未排进的待办与最先卡住的约束'), list);
  }
  host.append(el('h3', '排程前介质实测（逐条带停用判断）'), assessmentRows(plan));
}
