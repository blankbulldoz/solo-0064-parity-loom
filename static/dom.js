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
  begin:'建立替换代次', step:'处理重建', activate:'校验投用', sweep:'创建巡检任务', sweep_batch:'巡检批次',
  current:'可用于当前判断', historical:'仅历史捕获', pending:'待补观察', catalog:'目录变化', topology:'拓扑变化',
};

export const label = value => labels[value] || value;

function tone(value) {
  if (['healthy','online','sound','valid','current'].includes(value)) return 'good';
  if (['degraded','offline','rebuilding','recoverable','reconstructed','historical','pending'].includes(value)) return 'warn';
  if (['limited','unavailable','equation_mismatch','missing','bad_length','bad_digest','io_error'].includes(value)) return 'bad';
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
