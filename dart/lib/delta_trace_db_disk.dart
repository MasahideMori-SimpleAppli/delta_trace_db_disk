/// (en) A disk-based version of DeltaTraceDB. It executes the same queries as
/// DeltaTraceDatabase of the package delta_trace_db, saves every change, and
/// keeps the history.
///
/// (ja) DeltaTraceDB のディスク保存版です。パッケージ delta_trace_db の DeltaTraceDatabase と
/// 同じクエリを実行し、全ての変更を保存して、履歴を残します。
library;

export 'src/core.dart' show HistoryEntry;
export 'src/database.dart';
export 'src/database_sync.dart' hide engineOf;
export 'src/errors.dart';
export 'src/queries.dart' hide queryFromDict, transactionQueryFromDict;
export 'src/update.dart' show EnumFieldUpdateType, FieldUpdate;
