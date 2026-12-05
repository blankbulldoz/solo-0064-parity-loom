import json
import re
from urllib.parse import parse_qs

from .errors import invalid
from .geometry import integer


MAX_BODY = 220_000
MAX_NUMBER = (1 << 63) - 1
_DECIMAL = re.compile(r'[0-9]{1,19}\Z')
_HEX = re.compile(r'[0-9a-fA-F]+\Z')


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


def step_payload(body, geometry):
    budget = body_int(body, 'budget')
    fields = ('urgent_start', 'urgent_count')
    if not any(field in body for field in fields):
        return budget, None
    if not all(field in body for field in fields):
        raise invalid('急用范围须同时给出 urgent_start 与 urgent_count')
    first = body_int(body, 'urgent_start')
    count = body_int(body, 'urgent_count')
    integer(first, 0, geometry.blocks - 1, 'urgent_start')
    integer(count, 1, geometry.blocks - first, 'urgent_count')
    return budget, (first, count)


def write_payload(body, geometry):
    start = body_int(body, 'start')
    entries = body.get('blocks')
    if not isinstance(entries, list):
        raise invalid('blocks 须为十六进制块数组')
    geometry.span(start, len(entries))
    size = geometry.block_bytes * 2
    if any(not isinstance(entry, str) or len(entry) != size or not _HEX.fullmatch(entry) for entry in entries):
        raise invalid(f'每个块须恰好包含 {size} 个十六进制字符')
    return start, [bytes.fromhex(entry) for entry in entries], body_int(body, 'expected', optional=True)
