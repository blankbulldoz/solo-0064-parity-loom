from hashlib import sha256


def digest(payload):
    return sha256(payload).hexdigest()


def combine(blocks, size):
    parity = bytearray(size)
    for block in blocks:
        if len(block) != size:
            raise ValueError('片段长度与阵列块大小不一致')
        for offset, byte in enumerate(block):
            parity[offset] ^= byte
    return bytes(parity)


def encode(layout, data, size):
    fragments = dict(zip(layout.data, data, strict=True))
    fragments[layout.parity] = combine(data, size)
    return fragments
