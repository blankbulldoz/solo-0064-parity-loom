export const by = id => document.getElementById(id);

export function el(name, text, cls) {
  const node = document.createElement(name);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

export const labels = {
  healthy:'成员在线', degraded:'降级', limited:'部分可读', online:'在线', offline:'已隔离', rebuilding:'重建中',
  sound:'校验通过', recoverable:'可重建', unavailable:'无法重建', equation_mismatch:'校验方程异常',
  valid:'有效', implicit:'隐式零', missing:'文件缺失', bad_length:'长度异常', bad_digest:'摘要异常', io_error:'读取失败',
  direct:'直接读取', reconstructed:'重建读取', write:'写入', reattach:'复验归位', repair:'定点修复',
  begin:'建立替换代次', step:'处理重建', activate:'校验投用',
  attached:'会话已建立', paused_quota:'额度用尽待续', match_found:'已命中候选',
  borrowed_verified:'已借片·余片可恢复', borrowed_unverified:'借片但余片未证实',
  completed:'已封存采用记录', search_exhausted:'候选已扫完', evidence_invalidated:'证据已按新版本作废',
  same_address_mismatch:'同址旧内容不符', other_address_mismatch:'异址同长不符', match:'命中目标摘要',
  read_missing:'候选文件缺失', read_bad_length:'候选长度异常', read_io_error:'候选读取失败',
  catalog_lineage:'目录谱系', file_scan:'磁盘补扫', borrow_adopt:'借片投用',
};

export const label = value => labels[value] || value;

function tone(value) {
  if (['healthy','online','sound','valid','match','completed','borrowed_verified'].includes(value)) return 'good';
  if (['degraded','offline','rebuilding','recoverable','reconstructed','paused_quota','match_found',
       'attached','borrowed_unverified'].includes(value)) return 'warn';
  if (['limited','unavailable','equation_mismatch','missing','bad_length','bad_digest','io_error',
       'same_address_mismatch','other_address_mismatch','evidence_invalidated','search_exhausted',
       'read_missing','read_bad_length','read_io_error'].includes(value)) return 'bad';
  return '';
}

export function setTag(node, value) {
  node.className = `tag ${tone(value)}`;
  node.textContent = label(value);
  return node;
}

export const tag = value => setTag(el('span'), value);

export function table(headers, rows) {
  const node = el('table');
  const heading = el('tr');
  for (const header of headers) heading.append(el('th', header));
  const head = el('thead');
  head.append(heading);
  const body = el('tbody');
  for (const row of rows) {
    const tr = el('tr');
    for (const value of row) {
      const cell = el('td');
      cell.append(value instanceof Node ? value : String(value));
      tr.append(cell);
    }
    body.append(tr);
  }
  node.append(head, body);
  return node;
}
