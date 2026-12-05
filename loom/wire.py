import json
import re
from urllib.parse import parse_qs

from .errors import invalid
from .geometry import integer


MAX_BODY = 220_000
MAX_NUMBER = (1 << 63) - 1
_DECIMAL = re.compile(r'[0-9]{1,19}\Z')
_HEX = re.compile(r'[0-9a-fA-F]+\Z')
_TOKEN = re.compile(r'[0-9a-f]{32}\Z')


def query_values(query):
    values = parse_qs(query, keep_blank_values=True, max_num_fields=8)
    if any(len(entries) != 1 for entries in values.values()):
        raise invalid('查询字段不能重复')
    return {field: entries[0] for field, entries in values.items()}


def query_int(query, name, default=None, *, low=0, high=MAX_NUMBER):
    value = query.get(name)
    if value is None and default is not None:
        return default
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise invalid(f'查询字段 {name} 须为十进制整数')
    return integer(int(value), low, high, name)


def json_body(headers, stream):
    length = headers.get('Content-Length', '')
    if headers.get_content_type() != 'application/json' or headers.get('Transfer-Encoding'):
        raise invalid('请求需要定长 application/json 正文')
    query_int({'length': length}, 'length', low=2, high=MAX_BODY)
    try:
        data = json.loads(stream.read(int(length)))
    except (ValueError, RecursionError) as error:
        raise invalid('正文必须是有效 JSON 对象') from error
    if not isinstance(data, dict):
        raise invalid('正文必须是 JSON 对象')
    return data


def body_int(body, name, *, optional=False):
    value = body.get(name)
    if optional and value is None:
        return None
    return integer(value, 0, MAX_NUMBER, name)


def write_payload(body, geometry):
    start = body_int(body, 'start')
    entries = body.get('blocks')
    if not isinstance(entries, list):
        raise invalid('blocks 须为十六进制块数组')
    geometry.span(start, len(entries))
    size = geometry.block_bytes * 2
    if any(not isinstance(entry, str) or len(entry) != size or not _HEX.fullmatch(entry) for entry in entries):
        raise invalid(f'每个块须恰好包含 {size} 个十六进制字符')
    return start, [bytes.fromhex(entry) for entry in entries], \
        body_int(body, 'expected', optional=True), conditions_payload(body, start, len(entries))


def conditions_payload(body, start, count):
    raw = body.get('conditions')
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise invalid('conditions 须为地址到条件令牌的对象')
    target = set(range(start, start + count))
    conditions = {}
    for key, token in raw.items():
        if not isinstance(key, str) or not _DECIMAL.fullmatch(key):
            raise invalid('conditions 的键须为十进制逻辑块地址')
        lba = int(key)
        if lba not in target:
            raise invalid(f'条件地址 {lba} 不在本次写入范围内')
        if token is not None and (not isinstance(token, str) or not _TOKEN.fullmatch(token)):
            raise invalid('条件令牌须为 32 位十六进制字符串或 null')
        conditions[lba] = token
    missing = target - conditions.keys()
    if missing:
        raise invalid(f"条件提交缺少逻辑块 {min(missing)} 的条件")
    return conditions
