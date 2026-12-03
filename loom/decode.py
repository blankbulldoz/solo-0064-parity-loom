from .codec import combine, digest
from .errors import conflict


class Decoder:
    def __init__(self, media, members, stripe):
        self.media = media
        self.members = members
        self.stripe = stripe
        self.observed = {}

    def observation(self, slot):
        if slot not in self.observed:
            self.observed[slot] = self.media.inspect(self.members[slot], self.stripe)
        return self.observed[slot]

    def reconstruct(self, target):
        required = {member.slot: self.observation(member.slot) for member in self.members if member.slot != target}
        unavailable = {str(slot): result.state for slot, result in required.items() if not result.good}
        if not unavailable:
            candidate = combine((result.payload for result in required.values()), self.media.block_bytes)
            if digest(candidate) == self.stripe.digests[target]:
                return candidate
        raise conflict('unrecoverable', '没有足够可信的片段完成重建',
                       stripe=self.stripe.index, target=target, unavailable=unavailable)

    def read(self, target):
        observation = self.observation(target)
        if observation.good:
            return observation.payload, 'direct'
        return self.reconstruct(target), 'reconstructed'
