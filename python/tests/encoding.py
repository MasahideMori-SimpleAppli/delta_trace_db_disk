# coding: utf-8
"""
試験用の encode と decode。標準ライブラリだけで作った、暗号に似た変換（安全ではないので、実際には使わないこと）。

環境変数 DTDB_TEST_ENCODE に区切りの大きさ（通常は 65536）を設定して install を呼ぶと、全てのデータベースをこの変換で開く。
既存の試験を、変換したファイルでも行うためのもの。
"""
import hashlib
import os

from delta_trace_db_disk import DeltaTraceDiskDatabase, _coded


def functions(key: bytes = b"key"):
    """変換するたびに違うバイト列になり、鍵やデータが違うと decode が例外を出す。"""

    def mix(nonce: bytes, b: bytes) -> bytes:
        stream = hashlib.shake_128(key + nonce).digest(len(b))
        return (int.from_bytes(b, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(b), "big")

    def encode(b: bytes) -> bytes:
        nonce = os.urandom(12)
        c = nonce + mix(nonce, b)
        return c + hashlib.blake2b(c, key=key, digest_size=16).digest()

    def decode(b: bytes) -> bytes:
        c, tag = b[:-16], b[-16:]
        if hashlib.blake2b(c, key=key, digest_size=16).digest() != tag:
            raise ValueError("wrong key or data")
        return mix(c[:12], c[12:])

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
