from dataclasses import dataclass


@dataclass(frozen=True)
class Member:
    slot: int
    epoch: int
    state: str


@dataclass(frozen=True)
class Stripe:
    index: int
    token: str
    revision: int
    digests: tuple[str, ...]


@dataclass(frozen=True)
class Observation:
    state: str
    payload: bytes | None = None

    @property
    def good(self):
        return self.state == 'valid'
