from dataclasses import dataclass


@dataclass(frozen=True)
class Layout:
    stripe: int
    parity: int
    data: tuple[int, ...]

    def roles(self):
        width = len(self.data)
        return [dict(member=member, role='parity' if member == self.parity else 'data',
                     lba=None if member == self.parity else self.stripe * width + self.data.index(member))
                for member in range(width + 1)]


def locate(geometry, stripe):
    parity = stripe % geometry.members
    return Layout(stripe, parity, tuple(i for i in range(geometry.members) if i != parity))


def groups(geometry, addresses):
    result = {}
    for lba in addresses:
        stripe, offset = divmod(lba, geometry.width)
        result.setdefault(stripe, {})[lba] = offset
    return result
