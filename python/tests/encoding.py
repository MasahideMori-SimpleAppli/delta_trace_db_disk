# coding: utf-8
"""
試験用の encode と decode。暗号に似た変換だが、安全ではないので、実際には使わないこと。
dart/test/encoding.dart と同じ形。

環境変数 DTDB_TEST_ENCODE に区切りの大きさ（通常は 65536）を設定して install を呼ぶと、全てのデータベースをこの変換で開く。
既存の試験を、変換したファイルでも行うためのもの。
"""
import os
import zlib

from delta_trace_db_disk import DeltaTraceDiskDatabase, _coded


def functions(key: bytes = b"key"):
    """変換するたびに違うバイト列になり、鍵やデータが違うと decode が例外を出す。"""

    def mix(nonce: bytes, b: bytes) -> bytes:
        pad = bytes((i * i * 7 + key[i % len(key)] + nonce[i % 12]) & 255 for i in range(251))
        pad = (pad * (len(b) // 251 + 1))[:len(b)]
        return (int.from_bytes(b, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(b), "big")

    def tag(b: bytes) -> bytes:
        return zlib.crc32(b, zlib.crc32(key)).to_bytes(4, "little")

    def encode(b: bytes) -> bytes:
        nonce = os.urandom(12)
        c = nonce + mix(nonce, b)
        return c + tag(c)

    def decode(b: bytes) -> bytes:
        if tag(b[:-4]) != b[-4:]:
            raise ValueError("wrong key or data")
        return mix(b[:12], b[12:-4])

    return {"encode": encode, "decode": decode}


CHUNK = int(os.environ.get("DTDB_TEST_ENCODE") or 0)
ON = CHUNK > 0
PLAIN_ONLY = "変換していないファイルの中身か、変換を指定しない別のプロセスを使う試験"


def install() -> None:
    if not ON or hasattr(DeltaTraceDiskDatabase, "_test_init"):
        return
    _coded.CHUNK = CHUNK
    init = DeltaTraceDiskDatabase._test_init = DeltaTraceDiskDatabase.__init__
    DeltaTraceDiskDatabase.__init__ = lambda self, *a, **k: init(self, *a, **{**functions(), **k})
