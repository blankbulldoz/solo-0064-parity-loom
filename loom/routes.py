from .errors import missing
from .wire import body_int, query_int, step_payload, write_payload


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
    raise missing('未找到读取入口')


def post(array, route, body):
    if route == 'write':
        return array.write(*write_payload(body, array.geometry))
    if route == 'scrub':
        return array.scrub(body_int(body, 'first'), body_int(body, 'count'))
    if route == 'step':
        budget, urgent = step_payload(body, array.geometry)
        return array.change(route, budget=budget, urgent=urgent,
                            expected=body_int(body, 'expected', optional=True))
    if route in ('offline', 'reattach', 'repair', 'begin', 'activate'):
        args = {key: body_int(body, key) for key in {
            'offline': ('member',), 'reattach': ('member',), 'repair': ('member', 'stripe'),
            'begin': ('member',), 'activate': (),
        }[route]}
        return array.change(route, expected=body_int(body, 'expected', optional=True), **args)
    raise missing('未找到写入入口')
