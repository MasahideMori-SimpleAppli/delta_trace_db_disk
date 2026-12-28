# coding: utf-8
from delta_trace_db_disk._update import EnumFieldUpdateType, FieldUpdate
from delta_trace_db_disk.database import DeltaTraceDiskDatabase, HistoryEntry
from delta_trace_db_disk.errors import CorruptedError, DatabaseLockedError, DiskDatabaseError, \
    UnsupportedFormatError, WriteFailedError
from delta_trace_db_disk.queries import EnumExtraQueryType, ExtraQuery, ExtraQueryResult, HistoryQuery, HistoryResult, \
    UndoQuery, UndoResult

__all__ = [
    "CorruptedError",
    "DatabaseLockedError",
    "DeltaTraceDiskDatabase",
    "DiskDatabaseError",
    "EnumExtraQueryType",
    "EnumFieldUpdateType",
    "ExtraQuery",
    "ExtraQueryResult",
    "FieldUpdate",
    "HistoryEntry",
    "HistoryQuery",
    "HistoryResult",
    "UndoQuery",
    "UndoResult",
    "UnsupportedFormatError",
    "WriteFailedError",
]


def __getattr__(name):
    if name == "LocalServer":  # 使わないプロセスでは、読み込まない
        from delta_trace_db_disk._server import LocalServer
        return LocalServer
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
