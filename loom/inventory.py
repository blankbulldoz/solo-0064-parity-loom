from collections import Counter
import re


_FRAGMENT = re.compile(r'epoch-\d{6,}/(\d{5})-([a-f0-9]{32})\.blk\Z')


def size_groups(view, media):
    stripes = view.stripes()
    known = view.generations()
    lanes = []
    for member in view.members():
        lane = media.directory(member.slot)
        expected = {media.path(member, stripe) for stripe in stripes}
        counts = Counter(current=0, retained=0, unrecognized=0)
        files = counts.copy()
        for candidate in lane.glob('*/*'):
            if not candidate.is_file():
                continue
            if candidate in expected:
                name = 'current'
            elif recorded(candidate, lane, known):
                name = 'retained'
            else:
                name = 'unrecognized'
            counts[name] += candidate.stat().st_size
            files[name] += 1
        for candidate in lane.iterdir() if lane.is_dir() else ():
            if candidate.is_file():
                counts['unrecognized'] += candidate.stat().st_size
                files['unrecognized'] += 1
        lanes.append(dict(member=member.slot, epoch=member.epoch, state=member.state, bytes=dict(counts),
                          files=dict(files), missing_current=len(expected) - files['current']))
    return lanes


def recorded(path, lane, known):
    match = _FRAGMENT.fullmatch(path.relative_to(lane).as_posix())
    return match is not None and (int(match[1]), match[2]) in known
