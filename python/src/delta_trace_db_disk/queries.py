# coding: utf-8
"""
delta_trace_db 0.10.1 に無いクエリ。

patch、patchOne、upsert、searchText は、Query の新しい種類（type）。
HistoryQuery と UndoQuery は、履歴を扱う別のクラス。当面はディスク保存版だけの機能で、delta_trace_db には入れない
（2026-12-28 に決定）。delta_trace_db の新しい版に合わせるときも、消さずに残す。
delta_trace_db に同じ種類が入ったら、ExtraQuery は不要になる。JSON の形は変わらない。
"""
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Union, override

from delta_trace_db import Cause, Query, QueryExecutionResult, QueryResult
from delta_trace_db.db.util_non_finite import UtilNonFinite
from delta_trace_db.query.nodes.query_node import QueryNode
from delta_trace_db.query.sort.abstract_sort import AbstractSort
from file_state_manager.cloneable_file import CloneableFile

from delta_trace_db_disk._update import FieldUpdate


class EnumExtraQueryType(Enum):
    """
    (en) The query types that delta_trace_db 0.10.1 does not have.

    (ja) delta_trace_db 0.10.1 に無い、クエリの種類です。
    """
    patch = "patch"
    patchOne = "patchOne"
    upsert = "upsert"
    searchText = "searchText"


def _strings(name: str, v: Any, empty: bool = False) -> None:
    if not isinstance(v, list) or not all(isinstance(i, str) and i for i in v) or not (v or empty):
        raise ValueError(f"{name} must be a list of field names.")


class ExtraQuery(Query):
    """
    (en) A Query of the types in EnumExtraQueryType. Usually made with patch(), patch_one(),
    upsert() or search_text(). It can also be put in a TransactionQuery.

    (ja) EnumExtraQueryType の種類の Query です。通常は patch()、patch_one()、upsert()、
    search_text() で作ります。TransactionQuery にも入れられます。
    """

    def __init__(self, target: str, type_: EnumExtraQueryType, updates: Optional[List[FieldUpdate]] = None,
                 match_keys: Optional[List[str]] = None, text: Optional[str] = None,
                 text_fields: Optional[List[str]] = None, **query_args):
        super().__init__(target, type_, **query_args)
        t = type_.name
        if t in ("patch", "patchOne"):
            if not updates or not all(isinstance(u, FieldUpdate) for u in updates):
                raise ValueError(f"updates (a list of FieldUpdate) is required for {t}.")
            if self.query_node is None:
                raise ValueError(f"queryNode is required for {t}.")
        elif t == "upsert":
            _strings("matchKeys", match_keys)
            if not self.add_data:
                raise ValueError("addData is required for upsert.")
            if self.serial_key in match_keys:
                raise ValueError("matchKeys must not contain the serialKey.")
        else:
            if not isinstance(text, str) or not text.strip():
                raise ValueError("text is required for searchText.")
            if text_fields is not None:
                _strings("textFields", text_fields)
        self.updates = updates
        self.match_keys = match_keys
        self.text = text
        self.text_fields = text_fields

    @classmethod
    def patch(cls, target: str, query_node: QueryNode, updates: List[FieldUpdate], return_data: bool = False,
              must_affect_at_least_one: bool = True, cause: Optional[Cause] = None) -> "ExtraQuery":
        """
        (en) Changes parts of all items that match the condition. If one of the updates cannot be
        applied to one of the items, the query fails and nothing is changed.

        (ja) 条件に合う全ての要素の、一部だけを変更します。1件でも変更できないものがあれば、
        クエリは失敗し、何も変わりません。
        """
        return cls(target, EnumExtraQueryType.patch, updates=updates, query_node=query_node, return_data=return_data,
                   must_affect_at_least_one=must_affect_at_least_one, cause=cause)

    @classmethod
    def patch_one(cls, target: str, query_node: QueryNode, updates: List[FieldUpdate], return_data: bool = False,
                  must_affect_at_least_one: bool = True, cause: Optional[Cause] = None) -> "ExtraQuery":
        """
        (en) The same as patch, but only the first item that matches is changed.

        (ja) patch と同じですが、条件に合う最初の1件だけを変更します。
        """
        return cls(target, EnumExtraQueryType.patchOne, updates=updates, query_node=query_node,
                   return_data=return_data, must_affect_at_least_one=must_affect_at_least_one, cause=cause)

    @classmethod
    def upsert(cls, target: str, add_data: List[Dict[str, Any]], match_keys: List[str],
               serial_key: Optional[str] = None, return_data: bool = False,
               cause: Optional[Cause] = None) -> "ExtraQuery":
        """
        (en) For each item, if there is an item whose values of all match_keys are equal, its fields
        are overwritten with those of the given item (the serial_key is kept). Otherwise, the item is
        added. In the result, hit_count is the number of the overwritten items, and
        update_count - hit_count is that of the added items.
        The query fails if a match key is missing or None, or if two or more items already match.

        (ja) 要素ごとに、match_keys の値が全て等しい要素があれば、渡した項目で上書きします（serial_key は
        変えません）。無ければ追加します。結果の hit_count は上書きした数、update_count - hit_count は
        追加した数です。match_keys の項目が無いか None の場合と、合う要素が既に2件以上ある場合は失敗します。
        """
        return cls(target, EnumExtraQueryType.upsert, match_keys=match_keys, add_data=add_data,
                   serial_key=serial_key, return_data=return_data, cause=cause)

    @classmethod
    def search_text(cls, target: str, text: str, text_fields: Optional[List[str]] = None,
                    query_node: Optional[QueryNode] = None, sort_obj: Optional[AbstractSort] = None,
                    offset: Optional[int] = None, limit: Optional[int] = None,
                    cause: Optional[Cause] = None) -> "ExtraQuery":
        """
        (en) Searches by words, and returns the items from the closest one. Upper and lower case,
        full and half width, and hiragana and katakana are not distinguished. The words do not all
        have to be found. The result has scores (1.0 if everything is found).
        text_fields limits the fields to look in, and sort_obj is used for items with the same score.

        (ja) 言葉で探し、近い順に返します。大文字と小文字、全角と半角、ひらがなとカタカナは区別しません。
        全ての言葉が無くても見つかります。結果には scores（全て見つかれば 1.0）が付きます。
        text_fields は探す項目を絞り、sort_obj は点が同じ要素の並べ替えに使います。
        """
        return cls(target, EnumExtraQueryType.searchText, text=text, text_fields=text_fields, query_node=query_node,
                   sort_obj=sort_obj, offset=offset, limit=limit, cause=cause)

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "ExtraQuery":
        q = Query.from_dict({**src, "type": "search"})
        updates = src.get("updates")
        if updates is not None and not (isinstance(updates, list) and all(isinstance(u, dict) for u in updates)):
            raise ValueError("updates must be a list of FieldUpdate.")
        return cls(q.target, EnumExtraQueryType[src["type"]],
                   updates=None if updates is None else [FieldUpdate.from_dict(u) for u in updates],
                   match_keys=src.get("matchKeys"), text=src.get("text"), text_fields=src.get("textFields"),
                   add_data=q.add_data, query_node=q.query_node, sort_obj=q.sort_obj, offset=q.offset, limit=q.limit,
                   return_data=q.return_data, must_affect_at_least_one=q.must_affect_at_least_one,
                   serial_key=q.serial_key, cause=q.cause)

    @override
    def to_dict(self) -> Dict[str, Any]:
        d = super().to_dict()
        d["updates"] = None if self.updates is None else [u.to_dict() for u in self.updates]
        d["matchKeys"] = self.match_keys
        d["text"] = self.text
        d["textFields"] = self.text_fields
        return d

    @override
    def clone(self) -> "ExtraQuery":
        return ExtraQuery.from_dict(self.to_dict())


def query_from_dict(src: Dict[str, Any]) -> Query:
    """Query を復元する。追加した種類なら ExtraQuery になる。"""
    return ExtraQuery.from_dict(src) if src.get("type") in EnumExtraQueryType.__members__ else Query.from_dict(src)


class ExtraQueryResult(QueryResult):
    """
    (en) The result of an ExtraQuery. scores is set only for searchText.

    (ja) ExtraQuery の結果です。scores は searchText のときだけ入ります。
    """

    def __init__(self, *args, scores: Optional[List[float]] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.scores = scores

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "ExtraQueryResult":
        r = QueryResult.from_dict({**src, "type": "search"})
        return cls(r.is_success, r.target, EnumExtraQueryType[src["type"]], r.result, r.db_length, r.update_count,
                   r.hit_count, r.error_message, scores=src.get("scores"))

    @override
    def to_dict(self) -> Dict[str, Any]:
        d = super().to_dict()
        if self.scores is not None:
            d["scores"] = list(self.scores)
        return d


# ---------------------------------------------------------------- 履歴
def _time(name: str, v: Union[str, datetime, None]) -> Optional[datetime]:
    if v is None:
        return None
    try:
        t = datetime.fromisoformat(v) if isinstance(v, str) else v
        if t.tzinfo is None:
            raise ValueError
        return t.astimezone(timezone.utc)
    except (ValueError, AttributeError):
        raise ValueError(f"{name} must be a time with a time zone, such as 2026-01-31T09:00:00+09:00.") from None


def _count(name: str, v: Any, least: int) -> None:
    if v is not None and (type(v) is not int or v < least):
        raise ValueError(f"{name} must be an integer of {least} or greater.")


class HistoryQuery(CloneableFile):
    """
    (en) Searches the history: who changed what, when and why. The conditions are combined with AND.
    The result is a HistoryResult.

    (ja) 誰が、いつ、何を、なぜ変えたかを、履歴から探します。条件は全て満たすものを探します。
    結果は HistoryResult です。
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
            Words to look for in the Cause (what, why, from and context). All of the words are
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
        _count("maxChanges", max_changes, 0)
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
        return cls(src.get("target"), QueryNode.from_dict(src["itemNode"]) if src.get("itemNode") else None,
                   src.get("text"), src.get("who"), src.get("since"), src.get("until"), src.get("serial"),
                   src.get("commitId"), src.get("beforeCommit"), src.get("oldestFirst", False),
                   src.get("withChanges", False), src.get("maxChanges", 20), src.get("limit"))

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

    (ja) 1回の確定による変更だけを元に戻します。他の変更はそのまま残ります。これも新しい確定になるので、
    取り消しの取り消しもできます。後の確定が、同じ要素の同じ項目（追加や削除をした要素なら、その要素）を
    変えていた場合は失敗し、何も変えずに、重なった変更を結果に入れます。結果は UndoResult です。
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
        return cls(src.get("commitId"), src.get("skipConflicts", False),
                   Cause.from_dict(src["cause"]) if src.get("cause") else None)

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

