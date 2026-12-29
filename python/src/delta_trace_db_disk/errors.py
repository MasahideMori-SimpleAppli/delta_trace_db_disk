# coding: utf-8


class DiskDatabaseError(Exception):
    """
    (en) The base class of the errors related to the files of the database.

    (ja) データベースのファイルに関するエラーの基底クラスです。
    """


class DatabaseLockedError(DiskDatabaseError):
    """
    (en) Another process (or another object) has already opened the database.

    (ja) データベースが、既に別のプロセス（または別のオブジェクト）で開かれています。
    """


class CorruptedError(DiskDatabaseError):
    """
    (en) A file is damaged. The database never skips damaged data silently.

    (ja) ファイルが壊れています。壊れたデータを黙って読み飛ばすことはありません。
    """


class DecodeError(DiskDatabaseError):
    """
    (en) The database cannot be read with the specified encode and decode: they were not
    specified, were specified for a database made without them, or use a wrong key.

    (ja) 指定された encode と decode では、データベースを読めません。指定していない、
    変換せずに作ったデータベースに指定した、鍵が違う、のどれかです。
    """


class UnsupportedFormatError(DiskDatabaseError):
    """
    (en) The files were made by a newer, unknown version of the format.

    (ja) ファイルが、このバージョンでは扱えない新しい形式で作られています。
    """


class WriteFailedError(DiskDatabaseError):
    """
    (en) Writing to the disk failed. The object stops accepting writes.
    Close it and open the database again.

    (ja) ディスクへの書き込みに失敗しました。以後の書き込みは受け付けません。
    いったん閉じてから、データベースを開き直してください。
    """
