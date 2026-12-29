/// (en) The base class of the errors related to the files of the database.
///
/// (ja) データベースのファイルに関するエラーの基底クラスです。
class DiskDatabaseException implements Exception {
  final String message;

  DiskDatabaseException(this.message);

  @override
  String toString() => "$runtimeType: $message";
}

/// (en) Another process, another isolate or another object has already opened
/// the database.
///
/// (ja) データベースが、既に別のプロセス、isolate、オブジェクトのどれかで開かれています。
class DatabaseLockedException extends DiskDatabaseException {
  DatabaseLockedException(super.message);
}

/// (en) A file is damaged. The database never skips damaged data silently.
///
/// (ja) ファイルが壊れています。壊れたデータを黙って読み飛ばすことはありません。
class CorruptedException extends DiskDatabaseException {
  CorruptedException(super.message);
}

/// (en) The database cannot be read with the specified encode and decode: they
/// were not specified, were specified for a database made without them, or use a
/// wrong key.
///
/// (ja) 指定された encode と decode では、データベースを読めません。指定していない、
/// 変換せずに作ったデータベースに指定した、鍵が違う、のどれかです。
class DecodeException extends DiskDatabaseException {
  DecodeException(super.message);
}

/// (en) The files were made by a newer, unknown version of the format.
///
/// (ja) ファイルが、このバージョンでは扱えない新しい形式で作られています。
class UnsupportedFormatException extends DiskDatabaseException {
  UnsupportedFormatException(super.message);
}

/// (en) Writing to the disk failed, and the change was not saved. If the object
/// stops accepting writes, close it and open the database again.
///
/// (ja) ディスクへの書き込みに失敗し、変更は保存されませんでした。以後の書き込みも
/// 受け付けなくなったときは、いったん閉じてから、データベースを開き直してください。
class WriteFailedException extends DiskDatabaseException {
  WriteFailedException(super.message);
}
