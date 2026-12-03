def seed(array):
    geometry = array.geometry
    if array.orient()['revision']:
        return
    count = min(geometry.blocks, 5 * geometry.width)
    payload = [bytes((lba * 37 + index * 13) % 256 for index in range(geometry.block_bytes))
               for lba in range(count)]
    array.write(0, payload, 0)
