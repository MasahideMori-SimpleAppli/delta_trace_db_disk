# coding: utf-8
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Union

from delta_trace_db import Cause, Collection, DeltaTraceDatabase, DryRunQuery, DryRunResult, EnumQueryType, Permission, \
    Query, QueryExecutionResult, QueryResult, TransactionQuery, TransactionQueryResult, UtilQuery
from delta_trace_db.query.nodes.query_node import QueryNode
from delta_trace_db.query.util_warning import UtilWarning

from delta_trace_db_disk import _history, _query as qr
from delta_trace_db_disk._coded import PLAIN, Coded
from delta_trace_db_disk._engine import Engine
from delta_trace_db_disk._files import long_path, replace_file, sync_fd
from delta_trace_db_disk._format import decode_item, encode_json, encode_value
from delta_trace_db_disk._state import scan
from delta_trace_db_disk.errors import DiskDatabaseError
from delta_trace_db_disk.queries import HistoryQuery, HistoryResult, UndoQuery, UndoResult

_logger = logging.getLogger(__name__)
_COMPACTION = ("process", "thread", "manual")


def _may(permissions: Dict[str, Permission], name: str, what: str) -> bool:
    """what（search、add、update、delete、removeCollection）ができるか。"""
    p = permissions.get(name)
    return p is not None and (EnumQueryType[what] in p.allows or what == "search" and EnumQueryType.searchOne in p.allows)


def _may_search(permissions: Dict[str, Permission], name: str, node: Optional[QueryNode]) -> bool:
    """この条件で検索できるか。deny_regex も含めて、search か searchOne のクエリと同じように調べる。"""
    return any(UtilQuery.check_permissions(Query(name, t, query_node=node), permissions)
               for t in (EnumQueryType.search, EnumQueryType.searchOne))


def _query_refs(q: Dict[str, Any]) -> List[str]:
    """履歴のクエリ辞書が参照するコレクションの名前。"""
    out: List[str] = []
    for k in ("target", "copyTo"):
        v = q.get(k)
        if isinstance(v, str) and v:
            out.append(v)
    for j in q.get("joins") or ():
        if isinstance(j, dict) and isinstance(j.get("collection"), str):
            out.append(j["collection"])
    m = q.get("mergeQueryParams")
    if isinstance(m, dict):
        for k in ("base", "output", "serialBase"):
            v = m.get(k)
            if isinstance(v, str) and v:
                out.append(v)
        for v in m.get("source") or ():
            if isinstance(v, str) and v:
                out.append(v)
    return out


@dataclass(frozen=True)
class HistoryEntry:
    """
    (en) One commit in the history.

    (ja) 履歴の中の、1回の確定です。

    Attributes
    ----------
    commit_id : int
        The number of the commit. It starts with 1 and increases by 1.
    time : datetime
        The time of the commit (UTC).
    query : Query | TransactionQuery | None
        The executed query, including the added data. It can be executed on the
        in-memory version. None if the commit was not made by a query.
        Items skipped by skip_duplicate_keys are not included.
    kind : str
        "query", or the name of the method that made the commit.
    query_version : str | None
        The version of the Query class when the query was executed. If it is lower than
        that of the current class (Query.version), the conditions may match other items
        when the query is executed again. restore_to does not execute queries, so it
        always restores the contents of that time.
    undo_of : int | None
        The commit that this commit undid. query is None for such a commit.
    cause : Cause | None
        The Cause of the query, or that of the UndoQuery.
    error : str | None
        Why query or cause could not be restored, although the commit has it. It is
        then None. This happens if the query was saved by an earlier version and has a
        value that the current delta_trace_db refuses. Check this before executing the
        queries again, or the change of this commit will be missing.
    """
    commit_id: int
    time: datetime
    query: Union[Query, TransactionQuery, None]
    kind: str
    query_version: Optional[str] = None
    undo_of: Optional[int] = None
    cause: Optional[Cause] = None
    error: Optional[str] = None


class DeltaTraceDiskDatabase:
    """
    (en) A disk-based database that executes the same queries as
    DeltaTraceDatabase of delta_trace_db.
    A change is on the disk when the query returns a successful result.
    A failed query or transaction changes nothing.
    Only one object can open a database at a time, and it can be used from
    multiple threads.

    (ja) delta_trace_db の DeltaTraceDatabase と同じクエリを実行できる、
    ディスク保存型のデータベースです。
    クエリが成功を返した時点で、変更はディスクに保存されています。
    失敗したクエリやトランザクションは、何も変更しません。
    同時に開けるのは1つのオブジェクトだけで、複数のスレッドから使用できます。
    """

    def __init__(self, path: Union[str, os.PathLike], *, create: bool = True, sync: bool = True,
                 compact_bytes: int = 32 << 20, compaction: str = "process", cache_blocks: int = 50_000,
                 encode: Optional[Callable[[bytes], bytes]] = None, decode: Optional[Callable[[bytes], bytes]] = None):
        """
        (en) Opens the database in a directory. It is created if it does not exist.

        (ja) フォルダにあるデータベースを開きます。無ければ作成します。

        Parameters
        ----------
        path : str | os.PathLike
            The directory of the database.
        create : bool
            If false, FileNotFoundError is raised if the database does not exist.
        sync : bool
            If true, every commit waits until the data is written to the disk.
            If false, writes are faster, but the last commits may be lost when the
            OS stops or the power fails. The database itself stays consistent.
        compact_bytes : int
            When the log becomes larger than this, it is compacted in the background.
            The changes in the log are also kept in memory.
        compaction : str
            "process": compacts in a separate process, so queries are not disturbed.
            "thread": compacts in a thread, for environments that cannot start a process.
            "manual": compacts only when compact() is called.
        cache_blocks : int
            The number of blocks (up to 1000 items each) whose headers are kept in memory.
        encode : Optional[Callable[[bytes], bytes]]
            Converts the data before it is written, for example to encrypt it. It must be specified together
            with decode when the database is created, and always after that. All files, backups and restored
            databases are converted, but export_file is not. Replacing files with older ones is not detected,
            even if the functions detect changes of the data. It is called from multiple threads, so it must be
            thread-safe. With it, compaction is done in a thread instead of a process.
        decode : Optional[Callable[[bytes], bytes]]
            Converts the result of encode back. It must raise an exception if the data or the key is wrong.

        Raises
        ------
        DatabaseLockedError
            If the database is already open.
        DecodeError
            If the database cannot be read with the specified encode and decode.
        CorruptedError
            If a file is damaged.
        """
        if (encode is None) != (decode is None):
            raise ValueError("Specify both encode and decode, or neither.")
        if compaction not in _COMPACTION:
            raise ValueError(f"compaction must be one of {_COMPACTION}.")
        if compact_bytes < 1 or cache_blocks < 1:
            raise ValueError("compact_bytes and cache_blocks must be positive.")
        self._listeners: Dict[str, Dict[Any, Callable[[], None]]] = {}
        self._listener_lock = threading.RLock()
        self._e = Engine(os.fspath(path), create, sync, compact_bytes, compaction, cache_blocks,
                         PLAIN if encode is None or decode is None else Coded(encode, decode))

    def __enter__(self) -> "DeltaTraceDiskDatabase":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def close(self) -> None:
        """
        (en) Closes the database. A running compaction is stopped, and is done again later.

        (ja) データベースを閉じます。実行中の整理は中止され、後でやり直されます。
        """
        self._e.close()

    @property
    def path(self) -> str:
        """
        (en) The directory of the database.

        (ja) データベースのフォルダです。
        """
        return self._e.path

    @property
    def commit_id(self) -> int:
        """
        (en) The number of the last commit. It is 0 if nothing has been written yet.

        (ja) 最後の確定の番号です。まだ何も書き込まれていなければ 0 です。
        """
        return self._e.state.commit_id

    @property
    def collection_names(self) -> List[str]:
        """
        (en) The names of all collections.

        (ja) 全てのコレクションの名前です。
        """
        return list(self._e.snapshot())

    # ------------------------------------------------------------ クエリ
    def execute_query_object(self, query: Any, collection_permissions: Optional[Dict[str, Permission]] = None,
                             allow_history: bool = False) -> QueryExecutionResult:
        """
        (en) Executes a query of any type.
        Server side, verify that the call is legitimate before making this call.

        (ja) 型を問わずにクエリを実行します。
        サーバーサイドでは、この呼び出しの前に正規の呼び出しであるかどうかの検証を行ってください。

        Parameters
        ----------
        query : Any
            Query, TransactionQuery, DryRunQuery, HistoryQuery, UndoQuery, or Dict.
        collection_permissions: Optional[Dict[str, Permission]]
            Collection level operation permissions for the executing user.
            If this is None, everything is allowed.
        allow_history : bool
            Whether HistoryQuery and UndoQuery are allowed when collection_permissions is specified.

        Raises
        ------
        ValueError
            Throws on ValueError if the query is unsupported type, or if a Dict has a wrong or missing value
            (QueryFormatError).
        DiskDatabaseError
            If the files cannot be read or written.
        """
        if isinstance(query, dict):
            name = query.get("className")
            if name == "Query":
                q = Query.from_dict(query)
                # DBの変更後に例外が出ないよう、警告は実行前に作る
                warnings = UtilWarning.unknown_keys(query, Query("", q.type).to_dict()) if q.with_warnings else []
                r = self.execute_query(q, collection_permissions)
                if warnings:
                    r.warnings = warnings + (r.warnings or [])
                return r
            elif name == "TransactionQuery":
                query = TransactionQuery.from_dict(query)
            elif name == "DryRunQuery":
                query = DryRunQuery.from_dict(query)
            elif name == "HistoryQuery":
                query = HistoryQuery.from_dict(query)
            elif name == "UndoQuery":
                query = UndoQuery.from_dict(query)
            else:
                raise ValueError("Unsupported query class")
        if isinstance(query, Query):
            return self.execute_query(query, collection_permissions)
        if isinstance(query, TransactionQuery):
            return self.execute_transaction_query(query, collection_permissions)
        if isinstance(query, DryRunQuery):
            return self.execute_dry_run(query, collection_permissions)
        if isinstance(query, HistoryQuery):
            return self.search_history(query, collection_permissions, allow_history)
        if isinstance(query, UndoQuery):
            return self.undo(query, collection_permissions, allow_history)
        raise ValueError("Unsupported query type")

    def execute_query(self, q: Query, collection_permissions: Optional[Dict[str, Permission]] = None) -> QueryResult:
        """
        (en) Executes a query.
        Server side, verify that the call is legitimate before making this call.

        (ja) クエリを実行します。
        サーバーサイドでは、この呼び出しの前に正規の呼び出しであるかどうかの検証を行ってください。

        Parameters
        ----------
        q : Query
            The query.
        collection_permissions: Optional[Dict[str, Permission]]
            Collection level operation permissions for the executing user.
            If this is None, everything is allowed.

        Raises
        ------
        DiskDatabaseError
            If the files cannot be read or written.
        """
        changed: List[str] = []
        if q.type in qr.READ:
            return self._run(self._snapshot([q]), q, collection_permissions, changed)

        def write(tx):
            r = self._run(tx, q, collection_permissions, changed)
            return r, {"q": self._slim(q)} if r.is_success else None

        try:
            r = self._e.write(write)
        except (ValueError, TypeError):  # ログに書けない値
            return self._error(q, "execute_query ArgumentError")
        if r.is_success:
            self._after(q, changed)
        return r

    def execute_transaction_query(self, q: TransactionQuery, collection_permissions: Optional[
            Dict[str, Permission]] = None) -> TransactionQueryResult:
        """
        (en) Executes a transaction query. If a query fails, nothing is changed.
        removeCollection, merge and copyCollection queries cannot be included.
        Server side, verify that the call is legitimate before making this call.

        (ja) トランザクションクエリを実行します。1つでも失敗した場合は、何も変更しません。
        removeCollection、merge、copyCollectionクエリは含められません。
        サーバーサイドでは、この呼び出しの前に正規の呼び出しであるかどうかの検証を行ってください。

        Parameters
        ----------
        q : TransactionQuery
            The query.
        collection_permissions: Optional[Dict[str, Permission]]
            Collection level operation permissions for the executing user.
            If this is None, everything is allowed.

        Raises
        ------
        DiskDatabaseError
            If the files cannot be read or written.
        """
        changed: List[str] = []
        if not any(i.type in qr.NOT_IN_TRANSACTION for i in q.queries) and all(i.type in qr.READ for i in q.queries):
            return self._transaction(self._snapshot(q.queries), q, collection_permissions, changed)

        def write(tx):
            r = self._transaction(tx, q, collection_permissions, changed)
            if not r.is_success or all(op[0] == "q" for op in tx.ops) and not tx.cols:
                return r, None
            return r, {"q": self._slim(q)}

        try:
            r = self._e.write(write)
        except (ValueError, TypeError):
            _logger.error("execute_transaction_query: Transaction failed", exc_info=True)
            return TransactionQueryResult(False, [], "Transaction failed")
        if r.is_success:
            self._notify(changed)
        return r

    def _transaction(self, view, q: TransactionQuery, permissions, changed: List[str]) -> TransactionQueryResult:
        if any(i.type in qr.NOT_IN_TRANSACTION for i in q.queries):
            return TransactionQueryResult(False, [], "The query contains a type that is not permitted to be executed "
                                                     "within a transaction.")
        results = []
        for k, i in enumerate(q.queries):
            if i.type not in qr.READ:
                view.do("q", k)  # 何番目のクエリの変更かを記録し、履歴からクエリを組み立て直せるようにする
            results.append(self._run(view, i, permissions, changed))
            if not results[-1].is_success:
                _logger.error("execute_transaction_query: Transaction failed")
                return TransactionQueryResult(False, [], "Transaction failed")
        return TransactionQueryResult(True, results)

    @staticmethod
    def _slim(q: Union[Query, TransactionQuery]) -> Dict[str, Any]:
        """ログに残す形。"""
        if isinstance(q, Query):
            return qr.slim(q)
        return {"className": TransactionQuery.className, "version": TransactionQuery.version,
                "queries": [qr.slim(i) for i in q.queries]}

    def execute_dry_run(self, q: DryRunQuery, collection_permissions: Optional[
            Dict[str, Permission]] = None) -> DryRunResult:
        """
        (en) Returns what the query would change, without changing the database.
        The result is the same as that of the real execution. Listeners are not called, serial numbers
        are not consumed, nothing is written to the disk, and other queries are not blocked.
        The same permissions as for the real execution are required.
        The changed items are returned only if the user can search the collection.
        A HistoryQuery or an UndoQuery cannot be checked.

        (ja) データベースを変えずに、クエリで何が変わるかを返します。
        結果は、本当に実行した場合と同じです。リスナーは呼ばれず、連番も進まず、ディスクにも書かず、
        他のクエリも待たせません。必要な権限は、本当に実行する場合と同じです。
        変わる要素は、利用者がコレクションを検索できる場合だけ返します。
        HistoryQuery と UndoQuery は、試し実行できません。

        Parameters
        ----------
        q : DryRunQuery
            The query to check.
        collection_permissions : Optional[Dict[str, Permission]]
            Collection level operation permissions for the executing user.
            If this is None, everything is allowed.

        Raises
        ------
        DiskDatabaseError
            If the files cannot be read.
        """
        multi = isinstance(q.query, TransactionQuery)
        tx = self._e.fork().begin()
        r = (self._transaction if multi else self._run)(tx, q.query, collection_permissions, [])
        if r.is_success and tx.ops:
            try:
                encode_json(self._slim(q.query))
            except (ValueError, TypeError):  # 本当に実行しても、ログに書けずに失敗する
                r = TransactionQueryResult(False, [], "Transaction failed") if multi else self._error(
                    q.query, "execute_query ArgumentError")
        changes = []
        for name in qr.touched_names(q.query.queries if multi else [q.query]) if r.is_success else ():
            can_read = collection_permissions is None or UtilQuery.can_read(name, collection_permissions)
            d = qr.difference(tx, name, q.example_limit if can_read else 0)
            if d is not None:
                changes.append(d)
        return DryRunResult(r, changes)

    def _snapshot(self, queries: List[Query]) -> qr.Snapshot:
        every = any(q.type is EnumQueryType.getSchema and q.target == "*" for q in queries)
        cols = self._e.snapshot(None if every else [
            n for q in queries for n in (q.target, *(j.collection for j in q.joins or ()))])
        return qr.Snapshot(cols, list(cols if every else self._e.state.cols))

    @staticmethod
    def _error(q: Query, message: str) -> QueryResult:
        _logger.error(message, exc_info=True)
        return QueryResult(False, q.target, q.type, [], -1, 0, 0,
                           UtilQuery.missing_parameter(q) or UtilQuery.wrong_kind(q) or message)

    def _run(self, view, q: Query, permissions, changed: List[str]) -> QueryResult:
        warnings: List[Dict[str, Any]] = []
        if q.with_warnings:  # 更新で項目が増えたり、削除で無くなったりする前に調べる
            try:
                if UtilQuery.check_permissions(q=q, collection_permissions=permissions):
                    warnings = qr.warnings(view, q, permissions)
                else:
                    warnings = UtilWarning.not_permitted(q, permissions or {})
            except (DiskDatabaseError, OSError, MemoryError):
                raise
            except Exception:
                _logger.error("execute_query: Checking for warnings failed", exc_info=True)
        r = self._run_one(view, q, permissions, changed)
        if r.is_truncated and not r.result:
            warnings.append({"code": "resultTooLarge", "where": "maxResultBytes", "name": "maxResultBytes",
                             "message": "Even the first item is larger than maxResultBytes. "
                                        "Select fields with resultFields, or use a larger value."})
        r.warnings = warnings or None
        return r

    def _run_one(self, view, q: Query, permissions, changed: List[str]) -> QueryResult:
        try:
            if not UtilQuery.check_permissions(q=q, collection_permissions=permissions):
                return QueryResult(False, q.target, q.type, [], -1, 0, 0, "Operation not permitted.")
            return qr.run(view, q, changed, permissions)
        except (DiskDatabaseError, OSError, MemoryError):  # 保存に関する問題は、クエリの失敗と区別する
            raise
        except ValueError:
            return self._error(q, "execute_query ArgumentError")
        except Exception:
            return self._error(q, "execute_query Unexpected Error")

    # ------------------------------------------------------------ リスナー
    def add_listener(self, target: str, cb: Callable[[], None], name: Optional[str] = None) -> None:
        """
        (en) Registers a callback that is called after a change of the collection has been
        saved. The collection does not have to exist. Listeners are not saved.

        (ja) コレクションの変更が保存された後に呼び出される、コールバックを登録します。
        コレクションは、まだ存在しなくても構いません。リスナーは保存されません。

        Parameters
        ----------
        target : str
            The target collection name.
        cb : Callable[[], None]
            The function to execute when the collection is changed.
        name : Optional[str]
            If set, the listener is registered with that name.
        """
        with self._listener_lock:
            d = dict(self._listeners.get(target, {}))
            d[("cb", cb) if name is None else ("name", name)] = cb
            self._listeners[target] = d

    def remove_listener(self, target: str, cb: Callable[[], None], name: Optional[str] = None) -> None:
        """
        (en) Cancels a registered callback.

        (ja) 登録したコールバックを解除します。

        Parameters
        ----------
        target : str
            The target collection name.
        cb : Callable[[], None]
            The function for which you want to cancel the notification.
        name : Optional[str]
            The name used for the registration.
        """
        with self._listener_lock:
            d = dict(self._listeners.get(target, {}))
            d.pop(("cb", cb) if name is None else ("name", name), None)
            self._listeners[target] = d

    def _after(self, q: Query, changed: List[str]) -> None:
        if q.type == qr.T.removeCollection:
            with self._listener_lock:
                self._listeners.pop(q.target, None)  # インメモリ版と同じく、リスナーもコレクションと共に消える
        self._notify(changed)

    def _notify(self, changed: List[str]) -> None:
        for name in dict.fromkeys(changed):
            # インメモリ版と同じく、名前の無いものを先に呼び、途中で解除されたものは呼ばない
            with self._listener_lock:
                items = sorted(self._listeners.get(name, {}).items(), key=lambda x: x[0][0])
            for key, cb in items:
                with self._listener_lock:
                    if self._listeners.get(name, {}).get(key) != cb:
                        continue
                try:
                    cb()
                except Exception:
                    _logger.error("Callback in listeners failed", exc_info=True)

    # ------------------------------------------------------------ 索引
    def create_index(self, collection: str, field: str, wait: bool = True) -> None:
        """
        (en) Creates an index of a field. Searches by ==, <, <=, >, >= and FieldIn become faster.
        The results of queries do not change. The index is kept when the collection is
        removed, and is used when a collection with the same name is created again.

        (ja) 項目の索引を作成します。==、<、<=、>、>= と FieldIn による検索が速くなります。
        クエリの結果は変わりません。索引の設定はコレクションを削除しても残り、
        同じ名前のコレクションが再び作られたときに使われます。

        Parameters
        ----------
        collection : str
            The collection name. It does not have to exist.
        field : str
            The field name. Nested fields can be specified with "." (e.g. address.city).
        wait : bool
            If true, waits until the index of a large collection can be used.
            Other queries are not blocked.

        Raises
        ------
        ValueError
            If the index already exists.
        """
        if not isinstance(collection, str) or not isinstance(field, str) or not field:
            raise ValueError("collection and field must be a str.")

        def run(tx):
            if field in tx.indexes.get(collection, ()):
                raise ValueError(f"The index already exists: {collection}, {field}")
            tx.do("index", collection, field)
            return None, {"kind": "create_index"}

        self._e.write(run)
        c = self._e.snapshot([collection]).get(collection)
        if c is not None and field in c.pending:  # 大きな索引は、整理と同じ仕組みで作る
            if wait:
                self._e.compact()
            else:
                self._e.request_compaction(force=True)

    def drop_index(self, collection: str, field: str) -> None:
        """
        (en) Removes an index.

        (ja) 索引を削除します。

        Parameters
        ----------
        collection : str
            The collection name.
        field : str
            The field name.

        Raises
        ------
        ValueError
            If the index does not exist.
        """
        def run(tx):
            if field not in tx.indexes.get(collection, ()):
                raise ValueError(f"The index does not exist: {collection}, {field}")
            tx.do("noindex", collection, field)
            return None, {"kind": "drop_index"}

        self._e.write(run)

    def list_indexes(self) -> Dict[str, List[str]]:
        """
        (en) Returns the indexed fields of each collection.

        (ja) コレクションごとの、索引のある項目を返します。
        """
        return {k: list(v) for k, v in self._e.state.indexes.items() if v}

    # ------------------------------------------------------------ 取り込み、書き出し
    def collection_to_dict(self, name: str) -> Optional[Dict[str, Any]]:
        """
        (en) Returns a collection as a dictionary, in the same format as the in-memory version.
        None is returned if it does not exist. All items are loaded into memory.

        (ja) コレクションを、インメモリ版と同じ形式の辞書で返します。
        存在しない場合は None を返します。全ての要素をメモリに読み込みます。

        Parameters
        ----------
        name : str
            The collection name.
        """
        c = self._e.snapshot([name]).get(name)
        return None if c is None else qr.collection_dict(c)

    def collection_from_dict(self, name: str, src: Dict[str, Any]) -> None:
        """
        (en) Replaces a collection with a dictionary made with collection_to_dict.
        The listeners are kept.

        (ja) コレクションを、collection_to_dict で作った辞書の内容に置き換えます。
        リスナーは維持されます。

        Parameters
        ----------
        name : str
            The collection name.
        src : Dict[str, Any]
            A dictionary made with collection_to_dict.

        Raises
        ------
        ValueError
            If src is invalid.
        """
        self._import({name: src}, "collection_from_dict")

    def to_dict(self) -> Dict[str, Any]:
        """
        (en) Returns the whole database in the same format as the in-memory version.
        All items are loaded into memory. Use export_file for a large database.

        (ja) データベース全体を、インメモリ版と同じ形式の辞書で返します。
        全ての要素をメモリに読み込みます。大きなデータベースでは export_file を使ってください。
        """
        cols = self._e.snapshot()
        return {"className": DeltaTraceDatabase.class_name, "version": DeltaTraceDatabase.version,
                "collections": {n: qr.collection_dict(c) for n, c in cols.items()}}

    def import_dict(self, src: Dict[str, Any]) -> None:
        """
        (en) Imports the collections of the dictionary made with to_dict of the in-memory
        version (or this class) in one commit. Collections with the same names are replaced,
        and the others remain.

        (ja) インメモリ版（またはこのクラス）の to_dict で作った辞書のコレクションを、
        1回の確定で取り込みます。同じ名前のコレクションは置き換えられ、それ以外は残ります。

        Parameters
        ----------
        src : Dict[str, Any]
            A dictionary made with to_dict.

        Raises
        ------
        ValueError
            If src is invalid.
        """
        cols = src.get("collections")
        if not isinstance(cols, dict) or not all(isinstance(v, dict) for v in cols.values()):
            raise ValueError("Invalid format: 'collections' should be a dict of dicts")
        self._import(cols, "import_dict")

    def _import(self, cols: Dict[str, Dict[str, Any]], kind: str) -> None:
        def run(tx):
            for name, d in cols.items():
                qr.replace_collection(tx, name, d)
            return None, {"kind": kind}

        self._e.write(run)
        self._notify(list(cols))

    def to_memory(self) -> DeltaTraceDatabase:
        """
        (en) Returns an in-memory database with the same contents.

        (ja) 同じ内容のインメモリ版のデータベースを返します。
        """
        db = DeltaTraceDatabase()
        for n, d in self.to_dict()["collections"].items():
            db.collection_from_dict(n, d)
        return db

    def export_file(self, path: Union[str, os.PathLike]) -> None:
        """
        (en) Writes the whole database to a JSON file in the format of to_dict, without
        loading everything into memory. The in-memory version can read it with from_dict.

        (ja) データベース全体を、to_dict の形式の JSON ファイルに書き出します。
        全体をメモリに読み込みません。インメモリ版は from_dict で読み込めます。

        Parameters
        ----------
        path : str | os.PathLike
            The file to write. An existing file is replaced.
        """
        path = long_path(os.path.abspath(os.fspath(path)))
        tmp = path + ".tmp"
        cols = self._e.snapshot()
        with open(tmp, "wb") as f:
            f.write(b'{"className":%s,"version":%s,"collections":{' % (
                encode_json(DeltaTraceDatabase.class_name), encode_json(DeltaTraceDatabase.version)))
            for i, (n, c) in enumerate(cols.items()):
                f.write(b"%s%s:{\"className\":%s,\"version\":%s,\"data\":[" % (
                    b"," if i else b"", encode_json(n), encode_json(Collection.class_name), encode_json(Collection.version)))
                first = True
                for _, ds in scan(c):
                    if ds:
                        f.write((b"" if first else b",") + encode_value(ds).encode()[1:-1])
                        first = False
                f.write(b'],"serialNum":%d}' % c.serial)
            f.write(b"}}")
            f.flush()
            sync_fd(f.fileno())
        replace_file(tmp, path)

    # ------------------------------------------------------------ 履歴と復元
    def history(self, start: Optional[int] = None, end: Optional[int] = None) -> Iterator[HistoryEntry]:
        """
        (en) Returns the remaining history from the oldest commit.
        The queries can be executed again on the in-memory version.
        If query_version is lower than Query.version, the result may differ from that time.
        A query saved by an earlier version cannot be restored if it has a value that the
        current delta_trace_db refuses. For such a commit, query is None and error says why,
        so check error before executing the queries again.

        (ja) 残っている履歴を、古い順に返します。
        クエリは、インメモリ版でそのまま再実行できます。
        query_version が今の Query.version より小さい場合、結果が当時と異なることがあります。
        以前の版が保存した、今の delta_trace_db では使えない値を含むクエリは復元できません。
        その確定では query が None になり、error に理由が入るので、再実行する前に確かめてください。

        Parameters
        ----------
        start : Optional[int]
            The first commit_id to return.
        end : Optional[int]
            The last commit_id to return.
        """
        for meta, parts in self._e.commits():
            if end is not None and meta["id"] > end:
                return
            if start is not None and meta["id"] < start:
                continue
            q = meta.get("q")
            query: Union[Query, TransactionQuery, None] = None
            restored: Optional[Cause] = None
            error = None
            version = None
            if q is not None:
                multi = q["className"] == TransactionQuery.className
                version = (q["queries"][0] if multi else q)["version"]
                rows: Dict[int, List[Dict[str, Any]]] = {}
                k = 0
                for op, f, at in parts:
                    if op[0] == "q":
                        k = op[1]
                    elif op[0] == "put" and type(op[2]) is int:
                        qs = q["queries"][k] if multi else q
                        if qs.get("addData") == "$rows":
                            data = f.read(at, sum(op[3]))
                            i = 0
                            for n in op[3]:
                                rows.setdefault(k, []).append(decode_item(data[i:i + n]))
                                i += n
                try:
                    query = (TransactionQuery([self._full(d, rows.get(k, [])) for k, d in enumerate(q["queries"])])
                             if multi else self._full(q, rows.get(0, [])))
                except Exception as e:  # 以前の版が保存した、今の delta_trace_db が断る値
                    error = f"{type(e).__name__}: {e}"
            cause = meta.get("cause") or next(
                (i["cause"] for i in (q or {}).get("queries", [q or {}]) if i.get("cause")), None)
            try:
                restored = Cause.from_dict(cause) if cause else None
            except Exception as e:
                error = error or f"{type(e).__name__}: {e}"
            yield HistoryEntry(meta["id"], datetime.fromisoformat(meta["at"]), query, meta.get("kind", "query"),
                               version, meta.get("undo"), restored, error)

    @staticmethod
    def _full(d: Dict[str, Any], rows: List[Dict[str, Any]]) -> Query:
        """ログに残した形のクエリを、実行できる形に戻す。CSV の追加は、変換済みのデータの追加にする。"""
        d = {"returnData": False, "mustAffectAtLeastOne": True, "resetSerial": False, "addMissingFields": True, **d}
        if d.get("addData") == "$rows":
            d["addData"] = rows
            d["type"] = {"addCsv": "add", "clearAddCsv": "clearAdd"}.get(d["type"], d["type"])
        return Query.from_dict(d)

    def search_history(self, q: HistoryQuery, collection_permissions: Optional[Dict[str, Permission]] = None,
                       allow_history: bool = False) -> HistoryResult:
        """
        (en) Searches the history for who changed what, when and why.
        The history contains values that have been deleted or masked. So, if
        collection_permissions is specified, it is refused unless allow_history is true,
        target is specified, and the search (or searchOne) permission on it is given.
        If deny_regex of the permission is true, item_node must not contain FieldMatchesRegex.

        (ja) 誰が、いつ、何を、なぜ変えたかを、履歴から探します。
        履歴には、削除や mask をした値も残っています。そのため、collection_permissions を指定した場合は、
        allow_history が真で、target の指定と、その search（または searchOne）の権限がなければ断ります。
        権限の deny_regex が真なら、item_node に FieldMatchesRegex を含むものも断ります。

        Parameters
        ----------
        q : HistoryQuery
            The conditions.
        collection_permissions : Optional[Dict[str, Permission]]
            Collection level operation permissions for the executing user.
        allow_history : bool
            Whether the user may read the history. Ignored if collection_permissions is None.
        """
        if collection_permissions is not None and not (
                allow_history and q.target is not None and _may_search(collection_permissions, q.target, q.item_node)):
            return HistoryResult(False, [], error_message="Operation not permitted.")
        r = _history.search(self._e, q, q.target if collection_permissions is not None else None)
        if collection_permissions is not None:  # 1回の確定が、他のコレクションも変えていることがある
            can = lambda n: _may_search(collection_permissions, n, None)
            for d in r.commits:
                ops = [o for o in d["operations"] if o["target"] == q.target]
                for o in ops:
                    if "copyOf" in o and not can(o["copyOf"]):
                        del o["copyOf"]
                d["operations"] = ops
                qd = d.get("query")
                if qd is not None:
                    if qd.get("className") == "TransactionQuery":
                        qd["queries"] = [i for i in qd["queries"] if i.get("target") == q.target and all(can(n) for n in _query_refs(i))]
                    elif not all(can(n) for n in _query_refs(qd)):
                        del d["query"]
        return r

    def last_change(self, target: str, node: QueryNode) -> Optional[Dict[str, Any]]:
        """
        (en) Returns the last commit that changed the only item that matches the condition,
        in the form of HistoryResult.commits. None if there is no such item, two or more items
        match, or the commit is no longer in the history.

        (ja) 条件に合うただ1つの要素を、最後に変えた確定を、HistoryResult.commits の要素の形で返します。
        合う要素が無いか2つ以上のとき、または履歴に残っていないときは None です。

        Parameters
        ----------
        target : str
            The collection.
        node : QueryNode
            The condition.
        """
        return _history.last_change(self._e, target, node)

    def undo(self, q: UndoQuery, collection_permissions: Optional[Dict[str, Permission]] = None,
             allow_history: bool = False) -> UndoResult:
        """
        (en) Undoes the changes made by one commit, and keeps all other changes.
        If collection_permissions is specified, it is refused unless allow_history is true and the
        permissions for the changes it makes are given: add to put deleted items back,
        update to change items back, delete to delete added items, and removeCollection to make a whole
        collection again, or if the commit created the collection and the undo removes it.

        (ja) 1回の確定による変更だけを元に戻し、他の変更はそのまま残します。
        collection_permissions を指定した場合は、allow_history が真で、行う変更に応じた権限がなければ
        断ります。消えた要素を戻すには add、変えた要素を戻すには update、追加した要素を消すには delete、
        コレクションごと作り直すには removeCollection です。コレクションを新しく作った確定を取り消して、
        コレクションごと消えるときにも、removeCollection が必要です。

        Parameters
        ----------
        q : UndoQuery
            The commit to undo.
        collection_permissions : Optional[Dict[str, Permission]]
            Collection level operation permissions for the executing user.
        allow_history : bool
            Whether the user may use the history. Ignored if collection_permissions is None.
        """
        if collection_permissions is not None and not allow_history:
            return UndoResult(False, error_message="Operation not permitted.")
        changed: List[str] = []
        r = _history.undo(self._e, q, lambda name, what: collection_permissions is None or _may(
            collection_permissions, name, "search") and _may(collection_permissions, name, what), changed)
        if r.is_success:
            self._notify(changed)
        return r

    def restore_to(self, dest: Union[str, os.PathLike], *, commit_id: Optional[int] = None,
                   time: Optional[datetime] = None) -> int:
        """
        (en) Creates a database with the contents at a past point in another directory.
        This database is not changed, and can be used while restoring.

        (ja) 過去のある時点の内容を持つデータベースを、別のフォルダに作成します。
        このデータベースは変更されず、復元の間も使用できます。

        Parameters
        ----------
        dest : str | os.PathLike
            The new directory. It must not exist, or must be empty.
        commit_id : Optional[int]
            Restores the contents just after this commit.
        time : Optional[datetime]
            Restores the contents after the last commit at or before this time.
            It must be timezone-aware.

        Returns
        -------
        int
            The commit_id of the restored contents.

        Raises
        ------
        ValueError
            If the history of that point does not remain.
        """
        if (commit_id is None) == (time is None):
            raise ValueError("Specify either commit_id or time.")
        at = None
        if time is not None:
            if time.tzinfo is None:
                raise ValueError("time must be timezone-aware.")
            try:
                at = time.astimezone(timezone.utc).isoformat(timespec="microseconds")
            except OverflowError:
                raise ValueError("time is out of range.") from None
        return self._e.copy_to(os.fspath(dest), commit_id, at)

    def backup(self, dest: Union[str, os.PathLike], *, history: bool = True) -> int:
        """
        (en) Copies the database to another directory. It can be used while copying.
        The copy can be opened as a database.

        (ja) データベースを別のフォルダに複製します。複製の間も使用できます。
        複製は、そのままデータベースとして開けます。

        Parameters
        ----------
        dest : str | os.PathLike
            The new directory. It must not exist, or must be empty.
        history : bool
            If false, only the current contents are copied.

        Returns
        -------
        int
            The commit_id of the copied contents.
        """
        return self._e.copy_to(os.fspath(dest), history=history)

    def create_savepoint(self) -> int:
        """
        (en) Makes a starting point of restoration, and returns its commit_id.
        Restoring a point after a savepoint is fast, and the history can be purged
        up to a savepoint. The data files of the savepoint are kept until then.

        (ja) 復元の起点を作り、その commit_id を返します。
        起点より後の時点への復元は速くなり、起点までの履歴を削除できるようになります。
        それまでの間、起点のデータファイルは残ります。
        """
        return self._e.create_savepoint()

    def list_savepoints(self) -> Dict[int, datetime]:
        """
        (en) Returns the starting points of restoration: the commit_id and its time.
        A restorable point is at or after the first one.

        (ja) 復元の起点（commit_id と、その時刻）を返します。
        最初の起点以降の時点に復元できます。
        """
        return {c: datetime.fromisoformat(m["at"]) for c, m in self._e.savepoints().items()}

    def purge_history(self, keep_from: Optional[int] = None) -> int:
        """
        (en) Deletes the history. If keep_from is None, all history is deleted and the data
        files are rewritten, so that deleted or overwritten values do not remain in the files
        of the database.

        (ja) 履歴を削除します。keep_from が None の場合、全ての履歴を削除してデータファイルも
        書き直すため、削除や上書きをした値はデータベースのファイルに残りません。

        Parameters
        ----------
        keep_from : Optional[int]
            If specified, the history before the last savepoint at or before
            this commit_id is deleted.

        Returns
        -------
        int
            The oldest restorable commit_id.

        Raises
        ------
        ValueError
            If there is no such savepoint.
        DiskDatabaseError
            Only on Windows: some old files could not be deleted, because another program is using them.
        """
        return self._e.purge_history(keep_from)

    # ------------------------------------------------------------ 保守
    def compact(self, full: bool = False) -> None:
        """
        (en) Compacts the log now and waits for it. Other queries are not blocked.
        Normally you do not need to call this.

        (ja) ログの整理を今すぐ行い、終わるまで待ちます。他のクエリは止まりません。
        通常は呼び出す必要はありません。

        Parameters
        ----------
        full : bool
            If true, all data files are rewritten.
        """
        self._e.compact(full)

    def verify(self) -> List[str]:
        """
        (en) Reads all files and checks them. Returns a list of problems, which is empty if
        there are none.

        (ja) 全てのファイルを読んで検査します。問題の一覧を返し、問題が無ければ空です。
        """
        return self._e.verify()

    def stats(self) -> Dict[str, Any]:
        """
        (en) Returns the file sizes and the state of the compaction.

        (ja) ファイルの大きさと、整理の状況を返します。
        """
        return self._e.stats()
