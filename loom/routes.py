from .errors import missing
from .wire import (body_bool, body_int, body_session, body_text, query_int,
                   query_session, write_payload)


API = '/loom-api/'


def get(array, route, query):
    number = lambda field, fallback=None, **bounds: query_int(query, field, fallback, **bounds)
    if route == 'orient':
        return array.orient()
    if route == 'map':
        return array.map(number('first', 0), number('count', 1))
    if route == 'read':
        return array.read(number('start'), number('count'))
    if route == 'stripe':
        return array.probe(number('index'))
    if route == 'reports':
        return array.reports(number('id', low=1) if 'id' in query else None)
    if route == 'progress':
        return array.progress()
    if route == 'events':
        if 'seq' in query:
            return array.events(sequence=number('seq', low=1))
        return array.events(after=number('after', 0), limit=number('limit', 20, low=1, high=100))
    if route == 'inventory':
        return array.inventory()
    if route == 'borrow/state':
        return array.borrow_state(query_session(query))
    if route == 'borrow/sessions':
        return array.borrow_sessions()
    if route == 'borrow/record':
        return array.borrow_record(query_session(query) if 'session' in query else None)
    raise missing('未找到读取入口')


def post(array, route, body):
    if route == 'write':
        return array.write(*write_payload(body, array.geometry))
    if route == 'scrub':
        return array.scrub(body_int(body, 'first'), body_int(body, 'count'))
    if route in ('offline', 'reattach', 'repair', 'begin', 'step', 'activate'):
        args = {key: body_int(body, key) for key in {
            'offline': ('member',), 'reattach': ('member',), 'repair': ('member', 'stripe'),
            'begin': ('member',), 'step': ('budget',), 'activate': (),
        }[route]}
        return array.change(route, expected=body_int(body, 'expected', optional=True), **args)
    if route == 'borrow/attach':
        return array.borrow_attach(
            body_text(body, 'source'), body_int(body, 'stripe'),
            address=body_int(body, 'address', optional=True),
            label=body_text(body, 'label', max_len=64, optional=True))
    if route == 'borrow/scan':
        return array.borrow_scan(body_session(body), body_int(body, 'budget'),
                                 stop_on_match=body_bool(body, 'stop_on_match', default=True))
    if route == 'borrow/rejudge':
        return array.borrow_rejudge(body_session(body))
    if route == 'borrow/adopt':
        return array.borrow_adopt(body_session(body), body_int(body, 'candidate'))
    if route == 'borrow/apply':
        return array.borrow_apply(body_session(body))
    if route == 'borrow/verify':
        return array.borrow_verify(body_session(body))
    raise missing('未找到写入入口')
