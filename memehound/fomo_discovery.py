"""Not part of the public version: the store for a private data feed.

Only the address check is kept, because other modules use it.
"""
_BASE58_INDEX = {c: i for i, c in enumerate("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")}


def is_solana_mint(value) -> bool:
    """Return true only for base58 text that decodes to one 32-byte key."""
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        return False
    number = 0
    for character in value:
        if character not in _BASE58_INDEX:
            return False
        number = number * 58 + _BASE58_INDEX[character]
    decoded = b"\0" * (len(value) - len(value.lstrip("1")))
    if number:
        decoded += number.to_bytes((number.bit_length() + 7) // 8, "big")
    return len(decoded) == 32


class FomoDiscoveryReader:
    def __init__(self, *args, **kwargs):
        raise FileNotFoundError("this data feed is not part of the public version")


FomoDiscoveryStore = FomoDiscoveryReader
