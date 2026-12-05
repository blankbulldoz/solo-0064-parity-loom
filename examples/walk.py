"""Bounded operator walkthroughs backed by a temporary HTTP workspace."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from loom.geometry import Geometry
from loom.service import Array
from loom.web import Server


class Station:
    def __init__(self, url, array):
        self.url = url
        self.array = array

    def send(self, route, body=None, status=200, error=None):
        payload = json.dumps(body).encode() if body is not None else None
        endpoint = f'{self.url}/loom-api/{route}'
        request = Request(endpoint, data=payload, headers={'Content-Type': 'application/json'})
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as failure:
            response = failure
        with response:
            answer = json.load(response)
            assert response.status == status, (route, answer)
        if error:
            assert answer['error'] == error, (route, answer)
        return answer

    def file(self, index, member):
        with self.array.catalog.transaction() as view:
            return self.array.media.path(view.members()[member], view.stripe(index))

    def write(self, start, *values, expected=None):
        blocks = [f'{byte:02x}' * 8 for byte in values]
        return self.send('write', dict(start=start, blocks=blocks, expected=expected))

    def data(self, start, count):
        return self.send(f'read?start={start}&count={count}')['blocks']

    def lane(self, action, slot):
        return self.send(action, dict(member=slot))


@contextmanager
def station(root, geometry=None):
    array = Array(root, geometry)
    with Server(array, 0, quiet=True) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .025}, daemon=True)
        thread.start()
        try:
            yield Station(f'http://127.0.0.1:{server.server_address[1]}', array)
        finally:
            server.shutdown()
            thread.join()


def orient(s):
    for path, mime in [('/', 'text/html'), ('/assets/workbench.js', 'text/javascript')]:
        with urlopen(s.url + path, timeout=5) as response:
            assert response.headers.get_content_type() == mime
            assert ('栅衡'.encode() if path == '/' else b'./matrix.js') in response.read()
    before = s.send('orient')
    s.lane('offline', 0)
    after = s.send('orient')
    assert before['logical_bytes'] == after['logical_bytes'] == 144 and after['mode'] == 'degraded'
    return [before['mode'], after['mode'], after['logical_bytes']]


def mapping(s):
    result = s.send('map?first=0&count=5')['stripes']
    slots = [next(slot['member'] for slot in line['fragments'] if slot['role'] == 'parity') for line in result]
    assert slots == [0, 1, 2, 3, 0]
    assert s.send('map?first=5&count=2', status=400)['error'] == 'invalid_input'
    return slots


def write(s):
    receipt = s.write(2, 19, 20)
    assert set(receipt['detail']['versions']) == {'0', '1'}
    stale = s.send('write', dict(start=2, blocks=['ff' * 8], expected=0), 409, 'stale_revision')
    s.lane('offline', 0)
    s.lane('offline', 1)
    s.send('write', dict(start=2, blocks=['ff' * 8]), 409, 'write_unavailable')
    s.lane('reattach', 0)
    content = [item['hex'] for item in s.data(2, 2)]
    assert content == ['13' * 8, '14' * 8]
    return [receipt['revision'], stale['details']['current'], content]


def read(s):
    s.write(0, 1, 2, 3)
    s.lane('offline', 1)
    data = s.data(0, 4)
    assert [item['source'] for item in data] == ['reconstructed','direct','direct','implicit']
    s.lane('offline', 0)
    blocked = s.send('read?start=0&count=2', status=409, error='unrecoverable')
    assert s.data(1, 1)[0]['hex'] == '02' * 8 and blocked['details']['target'] == 1
    return [item['source'] for item in data]


def offline(s):
    s.write(0, 8)
    original = s.file(0, 1).read_bytes()
    s.send('offline', dict(member=1, expected=0), 409, 'stale_revision')
    result = s.lane('offline', 1)
    assert s.data(0, 1)[0]['source'] == 'reconstructed' and s.file(0, 1).read_bytes() == original
    return result['detail']


def reattach(s):
    s.write(0, 4)
    s.lane('offline', 3)
    good = s.lane('reattach', 3)
    s.lane('offline', 3)
    s.write(0, 9)
    refused = s.send('reattach', dict(member=3), 409, 'reattach_incomplete')
    assert refused['details']['stripe'] == 0 and good['detail']['epoch'] == 0
    return refused['details']


def scrub(s):
    s.write(0, 8, 16, 32, 3)
    s.lane('offline', 0)
    s.file(0, 1).write_bytes(b'Z' * 8)
    report = s.send('scrub', dict(first=0, count=3))
    assert report['summary'] == {'unavailable': 1, 'recoverable': 1, 'implicit': 1}
    observations = [entry['health'] for entry in report['stripes'][0]['fragments']]
    assert observations[:2] == ['offline', 'bad_digest']
    return observations


def reports(s):
    s.write(0, 4)
    identity = s.send('scrub', dict(first=0, count=1))['id']
    s.lane('offline', 1)
    report = s.send(f'reports?id={identity}')
    assert s.send('reports')[0]['id'] == identity and report['members'][1]['state'] == 'online'
    assert s.send('stripe?index=0')['state'] == 'recoverable'
    s.send('reports?id=999', status=404, error='not_found')
    return report['summary']


def repair(s):
    s.write(0, 7)
    s.file(0, 1).unlink()
    s.file(0, 2).write_bytes(b'!')
    s.send('repair', dict(stripe=0, member=1), 409, 'unrecoverable')
    s.file(0, 2).write_bytes(bytes(8))
    restored = s.send('repair', dict(stripe=0, member=1))
    again = s.send('repair', dict(stripe=0, member=1))
    assert s.file(0, 1).read_bytes() == b'\x07' * 8 and restored['detail']['changed'] and not again['changed']
    return restored['detail']


def begin(s):
    s.write(0, 11)
    s.send('begin', dict(member=1), 409, 'replacement_not_applicable')
    old_path = s.file(0, 1)
    s.lane('offline', 1)
    change = s.lane('begin', 1)
    assert change['detail']['epoch'] == 1 and old_path.is_file() and not s.file(0, 1).exists()
    return change['detail']


def progress(s):
    s.write(0, 4, 8, 16, 32)
    s.lane('offline', 2)
    s.lane('begin', 2)
    s.send('step', dict(budget=1))
    before = s.send('progress')
    s.write(0, 17)
    after = s.send('progress')
    assert before['remaining'] == [1] and after['remaining'] == [0, 1]
    return [before['remaining'], after['remaining']]


def step(s):
    s.write(0, 4, 8, 16, 32)
    s.lane('offline', 2)
    s.lane('begin', 2)
    s.file(1, 3).write_bytes(b'!')
    first = s.send('step', dict(budget=2))['detail']
    assert first['completed'] == [0] and first['blocked']['stripe'] == 1
    retry = s.send('step', dict(budget=1))['detail']
    assert retry['completed'] == [] and s.send('progress')['done'] == 1
    return first


def activate(s):
    s.write(0, 4, 5)
    s.lane('offline', 1)
    s.lane('begin', 1)
    s.send('activate', {}, 409, 'activation_incomplete')
    s.send('step', dict(budget=1))
    s.lane('offline', 3)
    s.send('activate', {}, 409, 'partner_offline')
    s.lane('reattach', 3)
    result = s.send('activate', {})
    assert result['detail']['state'] == 'online' and s.data(0, 1)[0]['source'] == 'direct'
    return result['detail']


def events(s):
    s.write(0, 8)
    s.lane('offline', 0)
    first = s.send('events?after=0&limit=1')
    second = s.send(f"events?after={first['next']}")
    assert first['items'][0]['kind'] == 'write' and second['items'][0]['kind'] == 'offline'
    assert s.send('events?seq=2') == second['items'][0]
    s.send('events?seq=20', status=404, error='not_found')
    return [first['next'], second['next']]


def inventory(s):
    s.write(0, 6)
    s.write(0, 8)
    unknown = s.file(0, 1).with_name('00000-' + 'a' * 32 + '.blk')
    unknown.write_bytes(b'?')
    s.lane('offline', 1)
    lane = s.send('inventory')['members'][1]
    assert lane['bytes'] == {'current': 8, 'retained': 8, 'unrecognized': 1} and lane['state'] == 'offline'
    return lane['bytes']


def stripe(s):
    empty = s.send('stripe?index=4')
    s.write(12, 0)
    data = s.send('stripe?index=4')
    assert empty['state'] == 'implicit' and data['state'] == 'sound' and data['version']
    s.send('stripe?index=8', status=400, error='invalid_input')
    return [empty['state'],data['state']]


def release(s):
    root = s.array.catalog.path.parent
    counts = {}
    with station(root, Geometry(4, 6, 8)) as s:
        s.write(0, *range(1, 10))
        s.write(12, *range(13, 19))
        assert s.send('release', dict(start=0, count=0), 400)['error'] == 'invalid_input'
        assert s.send('release', dict(start=0, count=97), 400)['error'] == 'invalid_input'
        s.lane('offline', 1)
        stale = s.send('release', dict(start=1, count=16, expected=1), 409, 'stale_revision')
        assert stale['details']['current'] == 3
        receipt = s.send('release', dict(start=1, count=16, expected=3))
        detail = receipt['detail']
        assert detail['status'] == 'applied' and detail['changed']
        modes = {entry['stripe']: entry['mode'] for entry in detail['stripes']}
        assert modes == {0: 'rewritten', 1: 'implicit', 2: 'implicit',
                         3: 'empty', 4: 'implicit', 5: 'rewritten'}, modes

        blocks = s.data(0, 18)
        assert blocks[0]['hex'] == '01' * 8 and blocks[0]['source'] == 'reconstructed'
        assert blocks[1]['hex'] == blocks[2]['hex'] == '00' * 8
        assert [item['source'] for item in blocks[1:15]] == ['direct', 'direct'] + ['implicit'] * 12
        assert blocks[15]['hex'] == '00' * 8 and blocks[17]['hex'] == '12' * 8
        assert blocks[17]['source'] == 'direct'

        assert s.send('stripe?index=1')['state'] == 'implicit'
        assert s.send('stripe?index=3')['state'] == 'implicit'
        edge = s.send('stripe?index=0')
        assert edge['state'] == 'recoverable' and edge['invalid'] == [1]
        assert edge['version'] == detail['stripes'][0]['version'] != detail['stripes'][0]['previous']

        lanes = s.send('inventory')['members']
        assert lanes[1]['bytes'] == {'current': 0, 'retained': 0, 'unrecognized': 0}
        assert lanes[1]['missing_current'] == 2
        for slot in (0, 2, 3):
            assert lanes[slot]['bytes']['current'] == 16 and lanes[slot]['missing_current'] == 0
        counts['released_bytes'] = lanes[0]['bytes']['current']

        s.write(3, 0, 0, 0)
        explicit = s.send('stripe?index=1')
        assert explicit['state'] != 'implicit' and explicit['version']
        zero = s.data(3, 3)
        assert [item['hex'] for item in zero] == ['00' * 8] * 3
        assert [item['source'] for item in zero] == ['direct'] * 3
        counts['explicit_bytes'] = s.send('inventory')['members'][0]['bytes']['current']

        noop = s.send('release', dict(start=9, count=3))
        assert noop['detail']['status'] == 'empty' and noop['detail']['changed'] is False
        receipts = [receipt['seq'], noop['seq']]
        persisted = s.data(0, 18)
        zero_persisted = s.data(3, 3)

    with station(root) as s:
        assert s.data(0, 18) == persisted and s.data(3, 3) == zero_persisted
        applied = s.send(f'events?seq={receipts[0]}')
        unchanged = s.send(f'events?seq={receipts[1]}')
        assert applied['kind'] == unchanged['kind'] == 'release'
        assert applied['detail']['status'] == 'applied' and applied['detail']['release'] == detail['release']
        assert unchanged['detail']['status'] == 'empty' and unchanged['detail']['release'] != detail['release']
        assert s.send('stripe?index=3')['state'] == 'implicit'

        forfeited = [s.file(1, 1), s.file(1, 2)]
        for path in forfeited:
            path.write_bytes(b'!')
        full = s.send('release', dict(start=3, count=3))
        assert full['detail']['status'] == 'applied'
        assert s.send('stripe?index=1')['state'] == 'implicit'
        assert not any(path.exists() for path in forfeited)

        s.lane('offline', 2)
        assert s.send('release', dict(start=0, count=1), 409, 'release_unavailable')['details'] == {}
        s.lane('reattach', 2)
        s.lane('offline', 0)
        s.lane('offline', 3)
        assert s.send('release', dict(start=0, count=1), 409, 'release_unavailable')
        s.lane('reattach', 0)
        s.lane('reattach', 3)

        s.write(6, 0, 0, 0)
        kept = s.send('stripe?index=2')
        revision = s.send('orient')['revision']
        receipt_count = len(s.send('events')['items'])
        s.file(0, 0).write_bytes(b'!')
        refused = s.send('release', dict(start=1, count=9), 409, 'release_incomplete')
        assert refused['details']['stripe'] == 0
        assert refused['details']['cause']['code'] == 'unrecoverable'
        assert s.send('orient')['revision'] == revision
        assert s.send('stripe?index=2')['version'] == kept['version']
        assert len(s.send('events')['items']) == receipt_count
        counts['failed_stripe'] = refused['details']['stripe']
    return counts


def restart(root):
    with station(root, Geometry(4, 6, 8)) as s:
        s.write(2, 57, 97)
        with ThreadPoolExecutor(2) as pool:
            def contender(payload):
                try:
                    with urlopen(Request(f'{s.url}/loom-api/write', data=json.dumps(dict(start=2,
                                         blocks=[payload], expected=1)).encode(),
                                         headers={'Content-Type': 'application/json'}), timeout=5) as response:
                        return response.status
                except HTTPError as error:
                    with error:
                        return error.code
            states = sorted(pool.map(contender, ['15' * 8, '16' * 8]))
        assert states == [200, 409]
        persisted = s.data(2, 2)
    with station(root) as s:
        assert s.data(2, 2) == persisted and len(s.send('events')['items']) == 2
    return states


WALKS = dict(orient=orient, map=mapping, write=write, read=read, release=release, offline=offline,
             reattach=reattach, scrub=scrub, reports=reports, repair=repair, begin=begin,
             progress=progress, step=step, activate=activate, events=events, inventory=inventory,
             stripe=stripe)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workflow', nargs='?', default='all', choices=['all', 'restart', *WALKS])
    name = parser.parse_args().workflow
    for selected in [*WALKS, 'restart'] if name == 'all' else [name]:
        with TemporaryDirectory(prefix='loom-walk-') as directory:
            root = Path(directory)
            if selected == 'restart':
                observation = restart(root)
            else:
                with station(root, Geometry(4, 6, 8)) as live:
                    observation = WALKS[selected](live)
        print(json.dumps(dict(workflow=selected, observation=observation), ensure_ascii=False))


if __name__ == '__main__':
    main()
