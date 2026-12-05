import {call} from './api.js';
import {by, el, table, tag, setTag} from './dom.js';

let session = null;
let busy = false;

function notice(message, error = false) {
  const node = by('borrow-notice');
  node.hidden = false;
  node.classList.toggle('error', error);
  node.textContent = message;
}

function short(value, length = 10) {
  return value ? String(value).slice(0, length) : '—';
}

function setBusy(value) {
  busy = value;
  document.querySelectorAll('.borrow-panel button, .borrow-panel input').forEach(node => {
    node.disabled = value;
  });
}

function renderSummary(state) {
  const target = state.target || {};
  const source = state.source || {};
  const geo = target.geometry || {};
  const sgeo = source.geometry || {};
  const stuck = (state.stuck_slots || []).map(item => tag(`槽 ${item.slot} 卡住`));
  const boxes = [
    ['会话', el('span', state.session_id, 'mono')],
    ['目标', `条带 ${target.stripe} · 逻辑地址 ${state.address ?? target.address} · ${geo.members ?? '?'} 成员/${geo.block_bytes ?? '?'}B`],
    ['目标版本', el('span', short(target.token, 12), 'mono')],
    ['源介质', `${source.label || '—'} · ${sgeo.members ?? '?'} 成员/${sgeo.block_bytes ?? '?'}B`],
    ['扫描进度', `游标 ${state.cursor}/${(state.plan || []).length} · 累计候选读取 ${state.reads_total}`],
    ['卡住槽', stuck.length ? stuck : [el('span', '无', 'mono')]],
  ];
  const box = el('dl', null, 'borrow-summary-grid');
  for (const [name, value] of boxes) {
    const item = el('div', null, 'borrow-summary-item');
    item.append(el('dt', name));
    const dd = el('dd');
    if (Array.isArray(value)) dd.append(...value);
    else if (value instanceof Node) dd.append(value);
    else dd.textContent = value;
    item.append(dd);
    box.append(item);
  }
  by('borrow-summary').replaceChildren(box);
  setTag(by('borrow-status'), state.status || 'attached');
  by('borrow-controls').hidden = false;
}

function renderCandidates(state) {
  const rows = (state.plan || []).map(candidate => {
    const source = candidate.source || {};
    const verdict = candidate.latest_verdict;
    const coordinate = `M${source.member} · S${source.stripe} · e${source.epoch ?? '?'} · ${short(source.token, 8)}`;
    const judged = candidate.judgements && candidate.judgements.length
      ? candidate.judgements[candidate.judgements.length - 1] : null;
    return [
      candidate.ordinal,
      candidate.origin === 'catalog_lineage' ? '目录谱系' : '磁盘补扫',
      el('span', coordinate, 'mono byte-cell'),
      source.lba ?? '—',
      candidate.generation === 'current' ? '当前版本' : '历史版本',
      verdict ? tag(verdict) : el('span', '未读', 'muted'),
      judged && judged.slot !== null && judged.slot !== undefined ? `槽 ${judged.slot}` : '—',
    ];
  });
  by('borrow-candidates').replaceChildren(
    table(['#', '来源', '源片段坐标', '源逻辑地址', '代次', '最新判定', '目标槽'], rows));
}

function renderTrace(state, extra) {
  const items = [];
  for (const batch of state.scan_batches || []) {
    const line = el('div', null, 'event');
    const evaluated = (batch.evaluated || []).map(item => `#${item.ordinal}:${item.verdict}${item.slot ? `→槽${item.slot}` : ''}`).join('，');
    line.append(el('span', `第 ${batch.seq} 批 · 额度 ${batch.requested_budget} · 实读 ${batch.reads} · ${batch.stop || '继续'}`),
      el('small', evaluated || '无候选读取'));
    if (batch.version_rejudgement) {
      const rj = batch.version_rejudgement;
      line.append(el('small', `版本重判 ${short(rj.from_token, 8)}→${short(rj.to_token, 8)}，复判 ${rj.candidates_rejudged} 条`));
    }
    items.push(line);
  }
  for (const event of state.version_events || []) {
    const line = el('div', null, 'event warn-event');
    line.append(el('span', `目标发布新版本 ${short(event.from_token, 8)} → ${short(event.to_token, 8)}`),
      el('small', `修订 ${event.from_revision} → ${event.to_revision}`));
    items.push(line);
  }
  if (extra) items.unshift(el('div', null, 'event', extra));
  by('borrow-trace').replaceChildren(...items);
}

function renderRecord(record) {
  if (!record) { by('borrow-record').replaceChildren(); return; }
  const wf = record.adopted_fragment.which_fragment;
  const checks = (record._verify && record._verify.checks) || [];
  const rows = [
    ['记录编号', record.record_id],
    ['采用介质', `${record.adopted_fragment.which_medium.label}（${record.adopted_fragment.which_medium.root}）`],
    ['采用片段', `成员 ${wf.member} / 代次 ${wf.epoch} / 条带 ${wf.stripe} / ${wf.token}`],
    ['片段文件', wf.path],
    ['源逻辑地址', wf.source_logical_address,],
    ['片段摘要', el('span', record.adopted_fragment.sha256, 'mono byte-cell')],
    ['目标绑定', `条带 ${record.target.stripe} · 槽 ${record.matching.target_slot} · 版本 ${short(record.matching.judged_against_token, 12)}`],
    ['余片验证', (record.remaining_verification || []).map(v => `槽 ${v.slot}: ${v.match ? '摘要一致可恢复' : '未证实'}`).join('；')],
    ['写回结果', `${record.apply.post_probe.state} · 回执 #${record.apply.receipt_seq} · 写回 ${record.apply.writes.length} 片`],
    ['源只读举证', record.source.readonly_attestation.manifest_unchanged ? '清单前后一致，源介质未被改写' : '清单不一致！'],
    ['复核命令', record.verification_recipe],
  ];
  if (checks.length) {
    rows.push(['独立复核', checks.map(c => `${c.name}:${c.ok ? '通过' : '失败'}`).join('；')]);
  }
  by('borrow-record').replaceChildren(table(['采用记录字段', '内容'], rows));
}

function render(state, record) {
  session = state;
  renderSummary(state);
  renderCandidates(state);
  renderTrace(state);
  if (record) renderRecord(record);
  else if (state.record) {
    call(`borrow/record?session=${state.session_id}`).then(renderRecord).catch(() => {});
  }
}

async function refreshState() {
  if (!session) return;
  const state = await call(`borrow/state?session=${session.session_id}`);
  render(state);
}

function initBorrow() {
  by('borrow-attach-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    try {
      const fields = values(event.currentTarget);
      const state = await call('borrow/attach', {
        source: fields.source.trim(),
        stripe: Number(fields.stripe),
        address: fields.address === '' ? null : Number(fields.address),
        label: fields.label || null,
      });
      render(state);
      notice(`会话 ${state.session_id} 已建立：候选队列 ${state.plan.length} 片，卡住槽 ${state.stuck_slots.map(s => s.slot).join('、') || '无'}。`);
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
    } finally {
      setBusy(false);
    }
  });

  by('borrow-scan-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || !session) return;
    setBusy(true);
    try {
      const budget = Number(values(event.currentTarget).budget);
      const state = await call('borrow/scan', {session: session.session_id, budget});
      render(state);
      const batch = state.last_batch || {};
      const rj = state.last_rejudgement;
      const parts = [`本批实读 ${batch.reads ?? budget} 片，游标 ${state.cursor}/${state.plan.length}，状态 ${state.status}`];
      if (rj && rj.version_changed) parts.push(`目标版本已变，复判已有证据 ${rj.candidates_rejudged} 条`);
      if (state.match) parts.push(`命中候选 #${state.match.ordinal} → 目标槽 ${state.match.slot}`);
      if (state.stuck_slots.length) parts.push(`仍卡槽 ${state.stuck_slots.map(s => s.slot).join('、')}`);
      notice(parts.join('；'));
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
    } finally {
      setBusy(false);
    }
  });

  by('borrow-rejudge').addEventListener('click', async () => {
    if (busy || !session) return;
    setBusy(true);
    try {
      const result = await call('borrow/rejudge', {session: session.session_id});
      render(result.state);
      const rj = result.rejudgement;
      notice(rj.version_changed
        ? `已按新目标 ${short(rj.to_token, 12)} 重判：复判 ${rj.candidates_rejudged} 条；失效证据 ${rj.evidence_invalidated.length} 份。`
        : '目标版本未变化，现有判定仍然有效。', rj.evidence_invalidated.length > 0);
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
    } finally {
      setBusy(false);
    }
  });

  by('borrow-adopt').addEventListener('click', async () => {
    if (busy || !session) return;
    const ordinal = session.match ? session.match.ordinal : null;
    if (ordinal === null) { notice('尚无命中候选：请先用额度扫描出 verdict=match 的片段。', true); return; }
    setBusy(true);
    try {
      const state = await call('borrow/adopt', {session: session.session_id, candidate: ordinal});
      render(state);
      const verification = state.adoption?.remaining_verification || [];
      const ok = verification.every(item => item.match);
      notice(`已借用候选 #${ordinal}（目标槽 ${state.adoption.target.slot}）；其余缺片验证：` +
        verification.map(v => `槽 ${v.slot} ${v.match ? '摘要一致、可恢复' : '不能恢复'}`).join('；'), !ok);
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
    } finally {
      setBusy(false);
    }
  });

  by('borrow-apply').addEventListener('click', async () => {
    if (busy || !session) return;
    setBusy(true);
    try {
      const record = await call('borrow/apply', {session: session.session_id});
      record._verify = await call('borrow/verify', {session: session.session_id}).catch(() => null);
      renderRecord(record);
      await refreshState();
      notice(`已写回目标并封存采用记录 ${record.record_id}；条带探针 ${record.apply.post_probe.state}。`);
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
      await refreshState().catch(() => {});
    } finally {
      setBusy(false);
    }
  });

  by('borrow-verify').addEventListener('click', async () => {
    if (busy || !session) return;
    setBusy(true);
    try {
      const result = await call('borrow/verify', {session: session.session_id});
      const record = await call(`borrow/record?session=${session.session_id}`);
      renderRecord({...record, _verify: result});
      notice(result.verified ? `记录复核通过：${result.checks.filter(c => c.ok).length}/${result.checks.length} 项检查。`
        : `复核发现失败项：${result.failures.join('、')}`, !result.verified);
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
    } finally {
      setBusy(false);
    }
  });

  by('borrow-load-latest').addEventListener('click', async () => {
    if (busy) return;
    setBusy(true);
    try {
      const listing = await call('borrow/sessions');
      const latest = listing.sessions[0];
      if (!latest) { notice('当前目标根下还没有借片会话。', true); return; }
      const state = await call(`borrow/state?session=${latest.session_id}`);
      render(state);
      notice(`已载入最近会话 ${latest.session_id}（${latest.status}）。`);
    } catch (error) {
      notice(`${error.message}（${error.code}）`, true);
    } finally {
      setBusy(false);
    }
  });
}

export {initBorrow};
