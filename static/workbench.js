import {call, values} from './api.js';
import {by, el, label, setTag, table} from './dom.js';
import {showMap, showProbe} from './matrix.js';
import {showEvents, showInventory, showMembers, showProgress, showReport, showSweep} from './maintenance.js';

const PAGE = 7;
let overview;
let first = 0;
let selected = 0;
let lastEvent = 0;
let frame = 0;
let reading = 0;
let reportRequest = 0;
let writing = false;

function alertUser(message, error = false) {
  const notice = by('notice');
  notice.hidden = false;
  notice.classList.toggle('error', error);
  notice.textContent = message;
}

function sayError(error) {
  const details = error.details || {};
  const place = [details.stripe === undefined ? '' : `条带 ${details.stripe}`,
    details.member === undefined ? '' : `成员 ${details.member}`, details.state ? label(details.state) : ''].filter(Boolean);
  alertUser(`${error.message || '请求失败'}${place.length ? `（${place.join(' · ')}）` : ''}`, true);
}

async function refresh() {
  const request = ++frame;
  const state = await call('orient');
  const count = Math.min(PAGE,state.geometry.stripes - first);
  const [mapping, probe, inventory, reports, progress, sweeps] = await Promise.all([
    call(`map?first=${first}&count=${count}`), call(`stripe?index=${selected}`), call('inventory'), call('reports'),
    call('sweep'),
    state.members.some(member => member.state === 'rebuilding') ? call('progress').catch(error => {
      if (error.code !== 'no_replacement') throw error;
      return null;
    }) : null,
  ]);
  if (request !== frame) return;
  overview = state;
  setTag(by('mode'),state.mode);
  by('revision').textContent = `修订 ${state.revision}`;
  by('metrics').replaceChildren(...[['逻辑容量',`${state.blocks} 块`],['单块大小',`${state.geometry.block_bytes} B`],
    ['已写条带',`${state.written}/${state.geometry.stripes}`]].map(([name,value]) => {
    const box = el('div'); box.append(el('dt',name),el('dd',value)); return box;
  }));
  by('byte-width').textContent = `每块 ${state.geometry.block_bytes} 字节，最多连续读写 96 块。`;
  const readCount = by('read-form').elements.count;
  readCount.max = Math.min(96,state.blocks);
  if (Number(readCount.value) > Number(readCount.max)) readCount.value = readCount.max;
  for (const id of ['read-form','write-form']) by(id).elements.start.max = state.blocks - 1;
  for (const id of ['scrub-form','sweep-form']) {
    by(id).elements.first.max = state.geometry.stripes - 1;
    by(id).elements.count.max = state.geometry.stripes;
    if (Number(by(id).elements.count.value) > state.geometry.stripes) by(id).elements.count.value = state.geometry.stripes;
  }
  by('sweep-form').elements.limit.max = state.geometry.stripes;
  showMap(mapping,state,selected,index => { selected = index; refresh().catch(sayError); });
  showProbe(probe,state);
  showMembers(state,mutate);
  showInventory(inventory);
  showProgress(progress);
  fillReports(reports);
  fillSweeps(sweeps);
}

async function mutate(route, parameters, control) {
  if (!overview || writing) return;
  writing = true;
  if (control) control.disabled = true;
  try {
    const result = await call(route,{...parameters,expected:overview.revision});
    if (result.detail?.blocked) {
      alertUser(`条带 ${result.detail.blocked.stripe} 暂无法重建。此前已完成 ${result.detail.completed.length} 条。`, true);
    } else {
      const text = route === 'offline' ? '已隔离' : label(route);
      alertUser(result.changed === false ? '当前片段已经有效。' : `${text}完成 · 修订 ${result.revision}`);
    }
    await refresh();
    await events();
  } catch (error) {
    sayError(error);
    if (error.code === 'stale_revision') refresh().catch(sayError);
  } finally {
    writing = false;
    if (control && route !== 'activate') control.disabled = false;
    if (control && route === 'activate' && !by('rebuild').hidden) {
      const current = by('rebuild-progress');
      control.disabled = current.value !== current.max;
    }
  }
}

function submit(id, action) {
  by(id).addEventListener('submit', event => {
    event.preventDefault();
    Promise.resolve(action(values(event.currentTarget),event.submitter)).catch(sayError);
  });
}

function fillReports(reports, identity = by('report-select').value) {
  const options = reports.map(report => {
    const origin = report.sweep ? ` · 任务 ${report.sweep} 批次 ${report.batch}` : '';
    const item = el('option', `报告 ${report.id}${origin} · 修订 ${report.revision}`); item.value = report.id; return item;
  });
  const placeholder = el('option','选择报告'); placeholder.value = '';
  by('report-select').replaceChildren(placeholder,...options);
  by('report-select').value = identity;
}

function fillSweeps(sweeps, identity = by('sweep-select').value) {
  const options = sweeps.map(task => {
    const state = task.done ? '已覆盖' : `欠 ${task.count - task.observed} 条`;
    const item = el('option', `任务 ${task.sweep} · 条带 ${task.first}–${task.first + task.count - 1} · ${state}`);
    item.value = task.sweep;
    return item;
  });
  by('sweep-select').replaceChildren(...options);
  if (identity) by('sweep-select').value = identity;
  const current = by('sweep-select').value;
  if (current) loadSweep(current).catch(sayError);
  else by('sweep-report').replaceChildren();
}

async function loadSweep(identity) {
  if (!identity) { by('sweep-report').replaceChildren(); return; }
  const result = await call(`sweep?id=${identity}`);
  showSweep(result);
}

async function events() {
  const result = await call(`events?after=${lastEvent}&limit=30`);
  const fresh = result.items.filter(record => record.seq > lastEvent);
  lastEvent = Math.max(lastEvent,result.next);
  showEvents(fresh);
}

function page(direction) {
  if (!overview) return;
  const target = first + direction * PAGE;
  if (target < 0 || target >= overview.geometry.stripes) return;
  first = target;
  selected = first;
  refresh().catch(sayError);
}

by('refresh').addEventListener('click', () => refresh().catch(sayError));
by('previous').addEventListener('click', () => page(-1));
by('next').addEventListener('click', () => page(1));
by('activate').addEventListener('click', event => mutate('activate',{},event.currentTarget));
by('event-next').addEventListener('click', () => events().catch(sayError));
by('report-select').addEventListener('change', async event => {
  const identity = event.currentTarget.value;
  const request = ++reportRequest;
  if (!identity) { by('report').replaceChildren(); return; }
  try {
    const report = await call(`reports?id=${identity}`);
    if (request === reportRequest) showReport(report);
  } catch(error) { if (request === reportRequest) sayError(error); }
});

submit('read-form', async fields => {
  const request = ++reading;
  try {
    const result = await call(`read?start=${Number(fields.start)}&count=${Number(fields.count)}`);
    if (request !== reading) return;
    const heading = el('p', `读取修订 ${result.revision}`);
    by('read-result').replaceChildren(heading,table(['地址','来源','十六进制'], result.blocks.map(block =>
      [block.lba,label(block.source),el('span',block.hex,'mono byte-cell')])));
  } catch (error) {
    if (request !== reading) return;
    by('read-result').replaceChildren();
    throw error;
  }
});
submit('write-form', (fields, control) => mutate('write',{start:Number(fields.start),blocks:fields.blocks.trim().split(/\s+/)},control));
submit('repair-form', (fields, control) => mutate('repair',{member:Number(fields.member),stripe:selected},control));
submit('step-form', (fields, control) => mutate('step',{budget:Number(fields.budget)},control));
submit('scrub-form', async (fields, control) => {
  control.disabled = true;
  const request = ++reportRequest;
  try {
    const result = await call('scrub',{first:Number(fields.first),count:Number(fields.count)});
    const reports = await call('reports');
    if (request !== reportRequest) return;
    fillReports(reports,result.id);
    showReport(result);
  } finally { control.disabled = false; }
});
submit('sweep-form', async (fields, control) => {
  control.disabled = true;
  try {
    const result = await call('sweep',{first:Number(fields.first),count:Number(fields.count),limit:Number(fields.limit)});
    alertUser(`巡检任务 ${result.detail.sweep} 已创建 · 每批最多 ${result.detail.limit} 条，进度跨重启保留`);
    await refresh();
    by('sweep-select').value = String(result.detail.sweep);
    await loadSweep(by('sweep-select').value);
  } finally { control.disabled = false; }
});
submit('sweep-batch-form', async (fields, control) => {
  if (!fields.sweep) { alertUser('请先创建并选择巡检任务', true); return; }
  control.disabled = true;
  try {
    const body = {sweep:Number(fields.sweep)};
    const focus = fields.focus.trim();
    if (focus) body.focus = focus.split(/[\s,]+/).map(Number);
    if (fields.budget) body.budget = Number(fields.budget);
    const result = await call('sweep-batch',body);
    const state = result.detail.done ? '任务范围已覆盖' : `还欠 ${result.detail.pending} 条首次观察`;
    alertUser(`批次 ${result.detail.batch} 观察条带 ${result.detail.observed.join('、')} · ${state}`);
    await refresh();
  } finally { control.disabled = false; }
});
by('sweep-select').addEventListener('change', event => loadSweep(event.currentTarget.value).catch(sayError));
refresh().then(events).catch(sayError);
