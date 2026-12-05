from .codec import digest
from .durability import publish_file, sync_directory
from .records import Observation


class Media:
    def __init__(self, root, block_bytes):
        self.root = root
        self.block_bytes = block_bytes

    def directory(self, slot, epoch=None):
        lane = self.root / f'member-{slot:02}'
        return lane if epoch is None else lane / f'epoch-{epoch:06}'

    def path(self, member, stripe):
        return self.directory(member.slot, member.epoch) / f'{stripe.index:05}-{stripe.token}.blk'

    def inspect(self, member, stripe, *, physical=False):
        if not physical and member.state != 'online':
            return Observation(member.state)
        try:
            with self.path(member, stripe).open('rb') as handle:
                data = handle.read(self.block_bytes + 1)
        except FileNotFoundError:
            return Observation('missing')
        except OSError:
            return Observation('io_error')
        if len(data) != self.block_bytes:
            return Observation('bad_length')
        if digest(data) != stripe.digests[member.slot]:
            return Observation('bad_digest')
        return Observation('valid', data)

    def store(self, member, stripe, payload):
        publish_file(self.path(member, stripe), payload)

    def discard(self, member, stripe):
        """Remove a fragment that the catalog no longer references.

        Works for any member state. A missing file is already the desired
        result; after a committed release it cannot come back as current
        because the catalog no longer names this generation.
        """
        path = self.path(member, stripe)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        sync_directory(path.parent)
