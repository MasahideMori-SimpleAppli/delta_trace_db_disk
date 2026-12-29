# coding: utf-8
"""
データベースを AES-GCM で暗号化する見本。

    pip install delta-trace-db-disk cryptography
    python encryption.py

ファイルは encryption_example（Dart、webcrypto）と同じ形なので、同じ鍵で互いに開けます。
"""
import os
import tempfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from delta_trace_db import RawQueryBuilder

from delta_trace_db_disk import DecodeError, DeltaTraceDiskDatabase


def aes_gcm(key: bytes) -> dict:
    """
    encode と decode を作る。結果は、12バイトの nonce、暗号文、16バイトのタグ。
    nonce は毎回乱数で作る。同じ鍵での暗号化は、約40億回（2の32乗）までにすること。

    Parameters
    ----------
    key : bytes
        16、24、32バイトのどれか。Dart の見本でも開くなら、16か32バイト。
    """
    cipher = AESGCM(key)

    def encode(data: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + cipher.encrypt(nonce, data, None)

    def decode(data: bytes) -> bytes:
        return cipher.decrypt(data[:12], data[12:], None)  # 鍵かデータが違えば、例外になる

    return {"encode": encode, "decode": decode}


def main() -> None:
    # 鍵を失うと、バックアップも含めて二度と開けない。データベースとは別の、安全な場所に保管すること
    key = AESGCM.generate_key(bit_length=256)
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "db")
        with DeltaTraceDiskDatabase(path, **aes_gcm(key)) as db:
            db.execute_query(RawQueryBuilder.add("notes", [{"text": "secret"}]).build())
        with DeltaTraceDiskDatabase(path, **aes_gcm(key)) as db:
            print(db.collection_to_dict("notes")["data"])  # [{'text': 'secret'}]
        try:
            DeltaTraceDiskDatabase(path, **aes_gcm(AESGCM.generate_key(bit_length=256)))
        except DecodeError as e:
            print(e)


if __name__ == "__main__":
    main()
