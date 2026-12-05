import json
import re
from urllib.parse import parse_qs

from .errors import invalid
from .geometry import integer


MAX_BODY = 220_000
MAX_NUMBER = (1 << 63) - 1
_DECIMAL = re.compile(r'[0-9]{1,19}\Z')
_HEX = re.compile(r'[0-9a-fA-F]+\Z')
_SESSION = re.compile(r'^bs-[0-9a-f]{12}\Z')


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


def query_session(query, name='session'):
    value = query.get(name)
    if not isinstance(value, str) or not _SESSION.fullmatch(value):
        raise invalid(f'查询字段 {name} 须为借片会话编号')
    return value


def body_session(body):
    value = body.get('session')
    if not isinstance(value, str) or not _SESSION.fullmatch(value):
        raise invalid('session 须为借片会话编号')
    return value


def body_text(body, name, *, max_len=4096, optional=False):
    value = body.get(name)
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise invalid(f'{name} 须为长度不超过 {max_len} 的非空文本')
    return value


def body_bool(body, name, *, default=True):
    value = body.get(name, default)
    if type(value) is not bool:
        raise invalid(f'{name} 须为布尔值')
    return value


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
