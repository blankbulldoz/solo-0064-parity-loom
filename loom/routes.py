from .errors import missing
from .wire import body_int, body_ints, query_int, write_payload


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
    if route == 'sweep':
        return array.sweep(number('id', low=1) if 'id' in query else None)
    if route == 'progress':
        return array.progress()
    if route == 'events':
        if 'seq' in query:
            return array.events(sequence=number('seq', low=1))
        return array.events(after=number('after', 0), limit=number('limit', 20, low=1, high=100))
    if route == 'inventory':
        return array.inventory()
    raise missing('未找到读取入口')


def post(array, route, body):
    if route == 'write':
        return array.write(*write_payload(body, array.geometry))
    if route == 'scrub':
        return array.scrub(body_int(body, 'first'), body_int(body, 'count'))
    if route == 'sweep':
        return array.sweep_create(body_int(body, 'first'), body_int(body, 'count'), body_int(body, 'limit'))
    if route == 'sweep-batch':
        return array.sweep_batch(body_int(body, 'sweep'), body_ints(body, 'focus', optional=True),
                                 body_int(body, 'budget', optional=True))
    if route in ('offline', 'reattach', 'repair', 'begin', 'step', 'activate'):
        args = {key: body_int(body, key) for key in {
            'offline': ('member',), 'reattach': ('member',), 'repair': ('member', 'stripe'),
            'begin': ('member',), 'step': ('budget',), 'activate': (),
        }[route]}
        return array.change(route, expected=body_int(body, 'expected', optional=True), **args)
    raise missing('未找到写入入口')
