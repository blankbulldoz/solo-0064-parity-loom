from dataclasses import dataclass

from .errors import invalid


def integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise invalid(f'{name}须为 {low} 至 {high} 之间的整数')
    return value


@dataclass(frozen=True)
class Geometry:
    members: int
    stripes: int
    block_bytes: int

    def __post_init__(self):
        integer(self.members, 3, 6, '成员数')
        integer(self.stripes, 1, 512, '条带数')
        integer(self.block_bytes, 8, 1024, '块大小')

    @property
    def width(self):
        return self.members - 1

    @property
    def blocks(self):
        return self.stripes * self.width

    def span(self, start, count):
        integer(start, 0, self.blocks - 1, '起始地址')
        integer(count, 1, min(96, self.blocks - start), '块数')
        return range(start, start + count)

    def bounds(self, first, count):
        integer(first, 0, self.stripes - 1, '起始条带')
        integer(count, 1, self.stripes - first, '条带数量')
        return range(first, first + count)
