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


def urgent(root):
    """Drive an urgent scope beside cold stripes through an overwrite, a
    blocked cold region, a service restart and the final activation check."""
    kept = {}
    cold_run = []
    with station(root, Geometry(4, 6, 8)) as s:
        s.write(0, *range(1, 19))
        s.lane('offline', 1)
        s.lane('begin', 1)
        started = s.send('progress')
        assert started['remaining'] == [0, 1, 2, 3, 4, 5] and started['urgent'] is None

        first = s.send('step', dict(budget=1, urgent_start=12, urgent_count=6))['detail']
        assert first['tried'] == [dict(stripe=4, kind='urgent', outcome='completed')]
        placed = s.send('progress')
        assert placed['urgent'] == dict(start=12, count=6)
        assert placed['urgent_remaining'] == [5] and placed['cold_remaining'] == [0, 1, 2, 3]

        s.write(12, 21, 22, 23)
        overwritten = s.send('progress')
        assert overwritten['rework'] == [4] and overwritten['urgent_remaining'] == [4, 5]
        assert next(item for item in overwritten['attempted']
                    if item['stripe'] == 4)['current'] == 'rework'

        for _ in range(3):
            round_detail = s.send('step', dict(budget=1))['detail']
            assert round_detail['spent'] == 1
            cold_run.append(round_detail['tried'][0]['kind'])
        assert cold_run == ['urgent', 'cold', 'urgent']
        assert s.send('progress')['urgent_remaining'] == []
        assert s.send('progress')['remaining'] == [1, 2, 3]

        kept['partner-0-1'] = s.file(1, 0).read_bytes()
        s.file(1, 0).write_bytes(b'!')
        blocked_round = s.send('step', dict(budget=2))['detail']
        assert [item['stripe'] for item in blocked_round['tried']] == [1, 2]
        assert blocked_round['tried'][0]['outcome'] == 'blocked'
        assert blocked_round['tried'][1]['outcome'] == 'completed'
        assert blocked_round['spent'] == 2 and blocked_round['blocked_stripes'] == [1]
        third = s.send('step', dict(budget=1))['detail']
        assert third['tried'] == [dict(stripe=3, kind='cold', outcome='completed')]
        saved = s.send('progress')
        assert saved['remaining'] == [1] and saved['blocked'] == [1]
        assert next(item for item in saved['attempted']
                    if item['stripe'] == 1)['current'] == 'blocked'
        assert set(saved['valid']).issubset({item['stripe'] for item in saved['attempted']
                                             if item['current'] == 'valid'})

    with station(root) as s:
        resumed = s.send('progress')
        assert resumed['remaining'] == [1] and resumed['blocked'] == [1]
        assert resumed['urgent'] == dict(start=12, count=6) and resumed['urgent_remaining'] == []
        assert resumed['rounds'] == saved['rounds'] and resumed['since_cold'] == saved['since_cold']
        assert next(item for item in resumed['attempted']
                    if item['stripe'] == 1)['attempts'] == 1
        retry = s.send('step', dict(budget=1))['detail']
        assert retry['tried'] == [dict(stripe=1, kind='cold', outcome='blocked')]
        assert retry['spent'] == 1 and retry['completed'] == [] and retry['remaining'] == [1]
        assert retry['blocked_stripes'] == [1] and retry['blocked']['stripe'] == 1
        assert next(item for item in s.send('progress')['attempted']
                    if item['stripe'] == 1)['attempts'] == 2
        s.file(1, 0).write_bytes(kept['partner-0-1'])
        healed = s.send('step', dict(budget=1))['detail']
        assert healed['completed'] == [1] and healed['remaining'] == []
        final = s.send('progress')
        assert all(item['current'] == 'valid' for item in final['attempted']), final
        assert final['remaining'] == [] and final['blocked'] == []
        assert final['urgent_remaining'] == [] and final['cold_remaining'] == []
        s.send('activate', {})
        blocks = s.data(0, 18)
        assert [item['source'] for item in blocks] == ['direct'] * 18
        assert [item['hex'] for item in blocks[12:15]] == ['15' * 8, '16' * 8, '17' * 8]
        s.send('progress', status=409, error='no_replacement')
    return dict(urgent=placed['urgent'], rework=overwritten['rework'], cold_run=cold_run,
                blocked=saved['blocked'], resumed=resumed['remaining'], final_valid=final['valid'])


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


WALKS = dict(orient=orient, map=mapping, write=write, read=read, offline=offline, reattach=reattach,
             scrub=scrub, reports=reports, repair=repair, begin=begin, progress=progress, step=step,
             activate=activate, events=events, inventory=inventory, stripe=stripe)
REOPENED = dict(urgent=urgent, restart=restart)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workflow', nargs='?', default='all', choices=['all', *WALKS, *REOPENED])
    name = parser.parse_args().workflow
    for selected in [*WALKS, *REOPENED] if name == 'all' else [name]:
        with TemporaryDirectory(prefix='loom-walk-') as directory:
            root = Path(directory)
            if selected in REOPENED:
                observation = REOPENED[selected](root)
            else:
                with station(root, Geometry(4, 6, 8)) as live:
                    observation = WALKS[selected](live)
        print(json.dumps(dict(workflow=selected, observation=observation), ensure_ascii=False))


if __name__ == '__main__':
    main()
