"""Independent BON/LX codec derived from the inspected client format.

This implements the observed wire representation. Compatibility with another
server version must be checked with an authenticated, read-only role request.
"""
from __future__ import annotations

import hashlib
import math
import secrets
import struct
import zlib
from typing import Any

MAX_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 200_000
MAX_DEPTH = 64


class ProtocolError(ValueError):
    pass


def _varint(value: int) -> bytes:
    if not 0 <= value <= MAX_BYTES:
        raise ProtocolError("Length exceeds the supported range")
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def encode(value: Any, dictionary: list[str] | None = None) -> bytes:
    output = bytearray()
    strings: dict[str, int] = {s:i for i,s in enumerate(dictionary or [])}
    next_string = len(dictionary or [])

    def visit(item, depth=0):
        nonlocal next_string
        if depth > MAX_DEPTH:
            raise ProtocolError("Object nesting is too deep")
        if item is None:
            output.append(0)
        elif isinstance(item, bool):
            output.extend((6, int(item)))
        elif isinstance(item, int):
            if -(1 << 31) <= item < (1 << 31):
                output.append(1)
                output.extend(struct.pack("<i", item))
            elif -(1 << 53) < item < (1 << 53):
                output.append(2)
                output.extend(struct.pack("<q", item))
            else:
                raise ProtocolError("Integer exceeds the client safe-integer range")
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise ProtocolError("Non-finite number")
            if item.is_integer():
                visit(int(item), depth)
            else:
                output.append(4)
                output.extend(struct.pack("<d", item))
        elif isinstance(item, str):
            if item in strings:
                output.append(99)
                output.extend(_varint(strings[item]))
            else:
                data = item.encode("utf-8")
                output.append(5)
                output.extend(_varint(len(data)))
                output.extend(data)
                strings[item] = next_string
                next_string += 1
        elif isinstance(item, (bytes, bytearray, memoryview)):
            output.append(7)
            output.extend(_varint(len(item)))
            output.extend(item)
        elif isinstance(item, (list, tuple)):
            if len(item) > MAX_ITEMS:
                raise ProtocolError("Array is too large")
            output.append(9)
            output.extend(_varint(len(item)))
            for child in item:
                visit(child, depth + 1)
        elif isinstance(item, dict):
            # New 创世 encodes all own properties of plain objects, including $.
            keys = [str(key) for key in item]
            if len(keys) > MAX_ITEMS or any(not isinstance(key, str) for key in item):
                raise ProtocolError("Object keys must be strings and within the limit")
            # Match JavaScript's enumeration of ordinary object properties.
            is_index = lambda key: key.isascii() and key.isdecimal() and str(int(key)) == key and int(key) < 4294967295
            indexes = sorted((key for key in keys if is_index(key)), key=int)
            keys = indexes + [key for key in keys if not is_index(key)]
            output.append(8)
            output.extend(_varint(len(keys)))
            for key in keys:
                visit(key, depth + 1)
                visit(item[key], depth + 1)
        else:
            raise ProtocolError("Unsupported BON value type")
        if len(output) > MAX_BYTES:
            raise ProtocolError("Message is too large")

    visit(value)
    return bytes(output)


def decode(data: bytes, dictionary: list[str] | None = None) -> Any:
    if not data or len(data) > MAX_BYTES:
        raise ProtocolError("Invalid message length")
    position = 0
    strings = list(dictionary or [])

    def take(count):
        nonlocal position
        if count < 0 or position + count > len(data):
            raise ProtocolError("Truncated BON message")
        chunk = data[position:position + count]
        position += count
        return chunk

    def vint():
        result = 0
        for shift in range(0, 35, 7):
            value = take(1)[0]
            result |= (value & 127) << shift
            if not value & 128:
                if result > MAX_BYTES:
                    raise ProtocolError("Length exceeds limit")
                return result
        raise ProtocolError("Invalid variable-length integer")

    def visit(depth=0):
        if depth > MAX_DEPTH:
            raise ProtocolError("Object nesting is too deep")
        kind = take(1)[0]
        if kind == 0:
            return None
        if kind in (1, 2, 3, 4, 10):
            fmt, size = {1: ("<i", 4), 2: ("<q", 8), 3: ("<f", 4),
                         4: ("<d", 8), 10: ("<q", 8)}[kind]
            return struct.unpack(fmt, take(size))[0]
        if kind == 5:
            try:
                value = take(vint()).decode("utf-8", errors="strict")
            except UnicodeError as exc:
                raise ProtocolError("Invalid UTF-8 string") from exc
            strings.append(value)
            return value
        if kind == 6:
            value = take(1)[0]
            if value not in (0, 1):
                raise ProtocolError("Invalid boolean")
            return bool(value)
        if kind == 7:
            return take(vint())
        if kind in (8, 9):
            count = vint()
            if count > MAX_ITEMS:
                raise ProtocolError("Collection is too large")
            if kind == 9:
                return [visit(depth + 1) for _ in range(count)]
            result = {}
            for _ in range(count):
                key = visit(depth + 1)
                if not isinstance(key, (str, int)):
                    raise ProtocolError("Invalid object key")
                result[str(key)] = visit(depth + 1)
            return result
        if kind == 99:
            index = vint()
            if index >= len(strings):
                raise ProtocolError("Invalid string reference")
            return strings[index]
        raise ProtocolError("Unknown BON type")

    result = visit()
    if position != len(data):
        raise ProtocolError("Trailing bytes after BON value")
    return result


def wire_encode(value: Any, encoding: str = "lx", *, key: int | None = None) -> bytes:
    data = encode(value)
    if encoding == "":
        return data
    if encoding not in ("lx", "x"):
        raise ProtocolError("This build supports plain BON, X and LX")
    if encoding == 'lx':
        import lz4.frame
        frame = bytearray(lz4.frame.compress(data, block_linked=False, store_size=False))
    else:
        frame = bytearray(secrets.token_bytes(4) + data)
    key = secrets.randbelow(248) + 2 if key is None else key
    if not 2 <= key <= 249:
        raise ProtocolError("Invalid LX key byte")
    for index in range(min(100, len(frame)) if encoding == 'lx' else len(frame)):
        frame[index] ^= key
    frame[0:2] = b"pl" if encoding == 'lx' else b'px'
    frame[2] = (frame[2] & 0xAA) | ((key >> 7 & 1) << 6) | ((key >> 6 & 1) << 4) | ((key >> 5 & 1) << 2) | (key >> 4 & 1)
    frame[3] = (frame[3] & 0xAA) | ((key >> 3 & 1) << 6) | ((key >> 2 & 1) << 4) | ((key >> 1 & 1) << 2) | (key & 1)
    return bytes(frame)


def wire_decode(data: bytes, dictionary: list[str] | None = None) -> Any:
    if len(data) > MAX_BYTES:
        raise ProtocolError("Wire message is too large")
    if data.startswith(b"pl"):
        if len(data) < 8:
            raise ProtocolError("Truncated LX frame")
        import lz4.frame
        frame = bytearray(data)
        key = sum(((frame[2] >> bit & 1) << (7 - index)) for index, bit in enumerate((6, 4, 2, 0)))
        key |= sum(((frame[3] >> bit & 1) << (3 - index)) for index, bit in enumerate((6, 4, 2, 0)))
        for index in range(2, min(100, len(frame))):
            frame[index] ^= key
        frame[:4] = b"\x04\x22\x4d\x18"
        decompressor = lz4.frame.LZ4FrameDecompressor()
        try:
            data = decompressor.decompress(bytes(frame), max_length=MAX_BYTES + 1)
        except RuntimeError as exc:
            raise ProtocolError("Invalid LZ4 frame") from exc
        if not decompressor.eof or len(data) > MAX_BYTES or decompressor.unused_data:
            raise ProtocolError("LX frame exceeds limits or has trailing bytes")
    elif data.startswith(b'px'):
        if len(data) < 5:
            raise ProtocolError('Truncated X frame')
        key = sum(((data[2] >> bit & 1) << (7 - index)) for index, bit in enumerate((6, 4, 2, 0)))
        key |= sum(((data[3] >> bit & 1) << (3 - index)) for index, bit in enumerate((6, 4, 2, 0)))
        data = bytes(value ^ key for value in data[4:])
        if data.startswith(b'\x1f\x8b'):
            decoder=zlib.decompressobj(16+zlib.MAX_WBITS)
            try:
                data=decoder.decompress(data,MAX_BYTES+1)
            except zlib.error as exc:
                raise ProtocolError('Invalid compressed X frame') from exc
            if not decoder.eof or len(data)>MAX_BYTES or decoder.unused_data:
                raise ProtocolError('Compressed X frame exceeds limits or has trailing bytes')
    elif data.startswith(b"pt"):
        raise ProtocolError("Observed an encoding not implemented in this build")
    return decode(data, dictionary)


def packet(cmd: str, params: dict, seq: int, timestamp_ms: int, token: str = '', ack: int = 0, *, signing=False) -> dict:
    body = encode(params)
    result = {"ack": ack, "body": body, "cmd": cmd, "seq": seq, "time": timestamp_ms}
    if signing:
        digest = hashlib.md5(body).hexdigest()
        signed = f"{token}|{cmd}|{seq}|{timestamp_ms}|{digest}|xianyu-ws-packet-sign-v1"
        result['sign'] = hashlib.md5(signed.encode("utf-8")).hexdigest()
    return result
