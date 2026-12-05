import {call, values} from './api.js';
import {by, el, label, setTag, table} from './dom.js';
import {showMap, showProbe} from './matrix.js';
import {showEvents, showInventory, showMembers, showProgress, showReport} from './maintenance.js';

const PAGE = 7;
let overview;
let first = 0;
let selected = 0;
let lastEvent = 0;
let frame = 0;
let reading = 0;
let reportRequest = 0;
let writing = false;
let lastRead = null;

function alertUser(message, error = false) {
  const notice = by('notice');
  notice.hidden = false;
  notice.classList.toggle('error', error);
  notice.textContent = message;
}

function sayError(error) {
  if (error.code === 'block_conflict' && error.details?.conflicts?.length) {
    const lbas = error.details.conflicts.map(item => item.lba);
    const first = Math.min(...lbas);
    const count = Math.max(...lbas) - first + 1;
    alertUser(`${error.message}（冲突地址：${lbas.join('、')}；可重读 start=${first}&count=${count} 后重试）`, true);
    return;
  }
  const details = error.details || {};
  const place = [details.stripe === undefined ? '' : `条带 ${details.stripe}`,
    details.member === undefined ? '' : `成员 ${details.member}`, details.state ? label(details.state) : ''].filter(Boolean);
  alertUser(`${error.message || '请求失败'}${place.length ? `（${place.join(' · ')}）` : ''}`, true);
}

async function refresh() {
  const request = ++frame;
  const state = await call('orient');
  const count = Math.min(PAGE,state.geometry.stripes - first);
  const [mapping, probe, inventory, reports, progress] = await Promise.all([
    call(`map?first=${first}&count=${count}`), call(`stripe?index=${selected}`), call('inventory'), call('reports'),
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
  by('scrub-form').elements.first.max = state.geometry.stripes - 1;
  by('scrub-form').elements.count.max = state.geometry.stripes;
  if (Number(by('scrub-form').elements.count.value) > state.geometry.stripes) by('scrub-form').elements.count.value = state.geometry.stripes;
  showMap(mapping,state,selected,index => { selected = index; refresh().catch(sayError); });
  showProbe(probe,state);
  showMembers(state,mutate);
  showInventory(inventory);
  showProgress(progress);
  fillReports(reports);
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
    const item = el('option', `报告 ${report.id} · 修订 ${report.revision}`); item.value = report.id; return item;
  });
  const placeholder = el('option','选择报告'); placeholder.value = '';
  by('report-select').replaceChildren(placeholder,...options);
  by('report-select').value = identity;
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
    lastRead = result;
    const heading = el('p', `读取修订 ${result.revision}`);
    by('read-result').replaceChildren(heading,table(['地址','来源','十六进制','条件'], result.blocks.map(block =>
      [block.lba,label(block.source),el('span',block.hex,'mono byte-cell'),el('span',block.condition ?? 'null','mono byte-cell')])));
  } catch (error) {
    if (request !== reading) return;
    by('read-result').replaceChildren();
    throw error;
  }
});
submit('write-form', (fields, control) => {
  const start = Number(fields.start);
  const blocks = fields.blocks.trim().split(/\s+/);
  if (!fields.conditional.checked) {
    return mutate('write', {start, blocks}, control);
  }
  const target = new Set(blocks.map((_, offset) => start + offset));
  const snapshot = lastRead?.blocks ?? [];
  const covered = snapshot.filter(block => target.has(block.lba));
  if (covered.length !== target.size) {
    alertUser('条件提交前，请先完整读取本次写入覆盖的地址。', true);
    return;
  }
  const conditions = Object.fromEntries(covered.map(block => [String(block.lba), block.condition]));
  return conditionalWrite(start, blocks, conditions, control);
});

async function conditionalWrite(start, blocks, conditions, control) {
  if (!overview || writing) return;
  writing = true;
  control.disabled = true;
  try {
    const result = await call('write', {start, blocks, conditions});
    alertUser(`条件提交完成 · 修订 ${result.revision}`);
    await refresh();
    await events();
  } catch (error) {
    sayError(error);
    if (error.code === 'block_conflict') refresh().catch(sayError);
  } finally {
    writing = false;
    control.disabled = false;
  }
}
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
refresh().then(events).catch(sayError);
