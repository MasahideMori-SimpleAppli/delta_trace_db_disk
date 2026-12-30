# coding: utf-8
"""
履歴を扱うクエリ。

HistoryQuery と UndoQuery は、delta_trace_db には無い、ディスク保存版だけのクエリ。
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union, override

from delta_trace_db import Cause, QueryExecutionResult, QueryFormatError
from delta_trace_db.db.util_non_finite import UtilNonFinite
from delta_trace_db.query.nodes.query_node import QueryNode
from file_state_manager.cloneable_file import CloneableFile


# ---------------------------------------------------------------- 履歴
def _time(name: str, v: Union[str, datetime, None]) -> Optional[datetime]:
    if v is None:
        return None
    try:
        t = datetime.fromisoformat(v) if isinstance(v, str) else v
        if t.tzinfo is None:
            raise ValueError
        return t.astimezone(timezone.utc)
    except (ValueError, AttributeError, OverflowError):
        raise ValueError(f"{name} must be a time with a time zone, such as 2026-01-31T09:00:00+09:00.") from None


def _bool(src: Dict[str, Any], key: str, where: str) -> bool:
    """JSON の真偽値。"false" のような文字列を、真とみなさない。"""
    v = src.get(key)
    if v is not None and not isinstance(v, bool):
        raise QueryFormatError(f"{where}.{key}", None, [], f"{where}.{key}: must be true or false.")
    return v is True


def _str(src: Dict[str, Any], key: str, where: str) -> Optional[str]:
    v = src.get(key)
    if v is not None:
        QueryFormatError.check_kind(v, "a string", f"{where}.{key}")
    return v


def _map(src: Dict[str, Any], key: str, where: str) -> Optional[Dict[str, Any]]:
    v = src.get(key)
    if v:
        QueryFormatError.check_kind(v, "a map", f"{where}.{key}")
    return v or None


def _count(name: str, v: Any, least: int) -> None:
    if v is not None and (type(v) is not int or v < least):
        raise ValueError(f"{name} must be an integer of {least} or greater.")


class HistoryQuery(CloneableFile):
    """
    (en) Searches the history: who changed what, when and why. The conditions are combined with AND.
    The result is a HistoryResult.
    With permissions, the cause of copyCollection and merge is also shown to users who are not permitted to read the
    source collections. Do not write confidential information of a collection in it.

    (ja) 誰が、いつ、何を、なぜ変えたかを、履歴から探します。条件は全て満たすものを探します。
    結果は HistoryResult です。
    権限を指定しても、copyCollection と merge の cause は、元のコレクションの権限が無い人にも見えます。
    特定のコレクションの機密は書かないでください。
    """
    class_name = "HistoryQuery"
    version = "1"

    def __init__(self, target: Optional[str] = None, item_node: Optional[QueryNode] = None,
                 text: Optional[str] = None, who: Optional[str] = None,
                 since: Union[str, datetime, None] = None, until: Union[str, datetime, None] = None,
                 serial: Optional[str] = None, commit_id: Optional[int] = None, before_commit: Optional[int] = None,
                 oldest_first: bool = False, with_changes: bool = False, max_changes: int = 20,
                 limit: Optional[int] = None):
        """
        Parameters
        ----------
        target : Optional[str]
            Only the commits that changed this collection.
        item_node : Optional[QueryNode]
            Only the commits that changed the items that matched this condition at some time in the
            history, including items that have been deleted. Use a field that does not change, such as
            an ID. target is required.
        text : Optional[str]
            Words to look for in the Cause (what, why, from and context), up to 1000 characters. All of the words are
            required. Upper and lower case, full and half width, and hiragana and katakana are not
            distinguished.
        who : Optional[str]
            The id of the Actor in the Cause.
        since : str | datetime | None
            Only the commits at or after this time.
        until : str | datetime | None
            Only the commits before this time.
        serial : Optional[str]
            Only the commit whose Cause has this serial, and those that have it as chainParentSerial.
        commit_id : Optional[int]
            Only this commit.
        before_commit : Optional[int]
            Only the commits before this one (after it, if oldest_first). Used to get the next page.
        oldest_first : bool
            If false, the newest commit is returned first.
        with_changes : bool
            If true, the items before and after each commit are also returned. This takes longer.
        max_changes : int
            The maximum number of items returned for each commit by with_changes.
        limit : Optional[int]
            The maximum number of commits to return.
        """
        super().__init__()
        for name, v in (("target", target), ("text", text), ("who", who), ("serial", serial)):
            if v is not None and not isinstance(v, str):
                raise ValueError(f"{name} must be a str.")
        if item_node is not None and target is None:
            raise ValueError("target is required when itemNode is specified.")
        _count("commitId", commit_id, 1)
        _count("beforeCommit", before_commit, 0)
        if type(max_changes) is not int or max_changes < 0:
            raise ValueError("maxChanges must be an integer of 0 or greater.")
        _count("limit", limit, 1)
        self.target = target
        self.item_node = item_node
        self.text = text
        self.who = who
        self.since = _time("since", since)
        self.until = _time("until", until)
        self.serial = serial
        self.commit_id = commit_id
        self.before_commit = before_commit
        self.oldest_first = oldest_first
        self.with_changes = with_changes
        self.max_changes = max_changes
        self.limit = limit

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "HistoryQuery":
        node, most = _map(src, "itemNode", "HistoryQuery"), src.get("maxChanges")
        return cls(_str(src, "target", "HistoryQuery"), QueryNode.from_dict(node) if node else None,
                   _str(src, "text", "HistoryQuery"), _str(src, "who", "HistoryQuery"), src.get("since"),
                   src.get("until"), _str(src, "serial", "HistoryQuery"),
                   src.get("commitId"), src.get("beforeCommit"), _bool(src, "oldestFirst", "HistoryQuery"),
                   _bool(src, "withChanges", "HistoryQuery"), 20 if most is None else most, src.get("limit"))

    @override
    def to_dict(self) -> Dict[str, Any]:
        return {"className": self.class_name, "version": self.version, "target": self.target,
                "itemNode": self.item_node.to_dict() if self.item_node else None, "text": self.text, "who": self.who,
                "since": self.since.isoformat() if self.since else None,
                "until": self.until.isoformat() if self.until else None, "serial": self.serial,
                "commitId": self.commit_id, "beforeCommit": self.before_commit, "oldestFirst": self.oldest_first,
                "withChanges": self.with_changes, "maxChanges": self.max_changes, "limit": self.limit}

    @override
    def clone(self) -> "HistoryQuery":
        return HistoryQuery.from_dict(self.to_dict())


class HistoryResult(QueryExecutionResult):
    """
    (en) The result of a HistoryQuery. Each entry of commits is a dict:
    commitId, time, kind ("query", "undo", "import_dict" and so on), operations (a list of type,
    target, added, updated and deleted), cause, and, only if there is one, undoOf (the commit that this
    commit undid), undoneBy (the commit that undid this commit), query (without the added data) and
    changes (a list of target, before, after). has_more is true if there may be more commits.

    (ja) HistoryQuery の結果です。commits の1件は、commitId、time、kind（"query"、"undo" など）、
    operations（type、target、added、updated、deleted のリスト）、cause と、ある場合だけ undoOf（この確定が
    取り消した確定）、undoneBy（この確定を取り消した確定）、query（追加したデータは除く）、
    changes（target、before、after のリスト）を持つ辞書です。続きがあるかもしれなければ、has_more が真です。
    """
    class_name = "HistoryResult"
    version = "1"

    def __init__(self, is_success: bool, commits: List[Dict[str, Any]], has_more: bool = False,
                 error_message: Optional[str] = None):
        super().__init__(is_success)
        self.commits = commits
        self.has_more = has_more
        self.error_message = error_message

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "HistoryResult":
        return cls(src["isSuccess"], UtilNonFinite.decode_items(src["commits"]), src.get("hasMore", False),
                   src.get("errorMessage"))

    @override
    def to_dict(self) -> Dict[str, Any]:
        return {"className": self.class_name, "version": self.version, "isSuccess": self.is_success,
                "commits": UtilNonFinite.encode(self.commits, strict=False), "hasMore": self.has_more,
                "errorMessage": self.error_message}

    @override
    def clone(self) -> "HistoryResult":
        return HistoryResult.from_dict(self.to_dict())


class UndoQuery(CloneableFile):
    """
    (en) Undoes the changes made by one commit, and keeps all other changes. This is a new commit, so it
    can be undone, too. If the same field of an item (or an added or deleted item) was changed again by a
    later commit, the query fails, nothing is changed, and the result has the conflicts. The result is an
    UndoResult.
    If the commit changed two or more collections, the cause of the undo is shown in the history of each of them,
    also to users who are only permitted to read one. Do not write confidential information of a collection in it.

    (ja) 1回の確定による変更だけを元に戻します。他の変更はそのまま残ります。これも新しい確定になるので、
    取り消しの取り消しもできます。後の確定が、同じ要素の同じ項目（追加や削除をした要素なら、その要素）を
    変えていた場合は失敗し、何も変えずに、重なった変更を結果に入れます。結果は UndoResult です。
    複数のコレクションを変えた確定を取り消すと、取り消しの cause は、その全てのコレクションの履歴に出ます。
    一部のコレクションの権限しかない人にも見えるので、特定のコレクションの機密は書かないでください。
    """
    class_name = "UndoQuery"
    version = "1"

    def __init__(self, commit_id: int, skip_conflicts: bool = False, cause: Optional[Cause] = None):
        """
        Parameters
        ----------
        commit_id : int
            The commit to undo.
        skip_conflicts : bool
            If true, what was changed by later commits is left as it is, and the rest is undone.
            Changes of a whole collection (clear, renameField and so on) cannot be undone partially.
        cause : Optional[Cause]
            Who undoes it and why.
        """
        super().__init__()
        if type(commit_id) is not int or commit_id < 1:
            raise ValueError("commitId must be an integer of 1 or greater.")
        self.commit_id = commit_id
        self.skip_conflicts = skip_conflicts
        self.cause = cause

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "UndoQuery":
        cause = _map(src, "cause", "UndoQuery")
        return cls(src.get("commitId"), _bool(src, "skipConflicts", "UndoQuery"),
                   Cause.from_dict(cause) if cause else None)

    @override
    def to_dict(self) -> Dict[str, Any]:
        return {"className": self.class_name, "version": self.version, "commitId": self.commit_id,
                "skipConflicts": self.skip_conflicts, "cause": self.cause.to_dict() if self.cause else None}

    @override
    def clone(self) -> "UndoQuery":
        return UndoQuery.from_dict(self.to_dict())


class UndoResult(QueryExecutionResult):
    """
    (en) The result of an UndoQuery. commit_id is the new commit. changes has, for each collection,
    target, added (deleted items that were put back), updated and deleted. conflicts has target,
    commitId, time, cause (the last later commit that changed the item), item (its current contents, or
    None if it does not exist) and fields (the fields that could not be undone, if only some of them). At most 10 conflicts are included, and conflict_count is their number.

    (ja) UndoQuery の結果です。commit_id は新しい確定です。changes は、コレクションごとの target、
    added（元に戻した、消えていた要素の数）、updated、deleted です。conflicts は、target、commitId、time、
    cause（最後にその要素を変えた、後の確定）と、item（今の中身。無ければ None）、fields（一部の項目だけなら、
    戻せなかった項目）です。最大10件で、全体の数は conflict_count です。
    """
    class_name = "UndoResult"
    version = "1"

    def __init__(self, is_success: bool, commit_id: Optional[int] = None,
                 changes: Optional[List[Dict[str, Any]]] = None, conflicts: Optional[List[Dict[str, Any]]] = None,
                 conflict_count: int = 0, error_message: Optional[str] = None):
        super().__init__(is_success)
        self.commit_id = commit_id
        self.changes = changes or []
        self.conflicts = conflicts or []
        self.conflict_count = conflict_count
        self.error_message = error_message

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "UndoResult":
        return cls(src["isSuccess"], src.get("commitId"), src.get("changes"),
                   UtilNonFinite.decode_items(src.get("conflicts")), src.get("conflictCount", 0),
                   src.get("errorMessage"))

    @override
    def to_dict(self) -> Dict[str, Any]:
        return {"className": self.class_name, "version": self.version, "isSuccess": self.is_success,
                "commitId": self.commit_id, "changes": self.changes,
                "conflicts": UtilNonFinite.encode(self.conflicts, strict=False), "conflictCount": self.conflict_count,
                "errorMessage": self.error_message}

    @override
    def clone(self) -> "UndoResult":
        return UndoResult.from_dict(self.to_dict())

