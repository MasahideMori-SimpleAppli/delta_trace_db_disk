# coding: utf-8
"""
要素の一部だけの更新（patch）。

ディスクに関係しない純粋な処理だけを置く。delta_trace_db に同じ機能が入ったら、このファイルは不要になる。
"""
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, override

from delta_trace_db.db.util_non_finite import UtilNonFinite
from delta_trace_db.query.util_compare import UtilCompare
from file_state_manager.cloneable_file import CloneableFile

_NEEDS_VALUES = ("append_", "appendUnique_", "removeValues_")


class EnumFieldUpdateType(Enum):
    """
    (en) The types of FieldUpdate.

    (ja) FieldUpdate の種類です。
    """
    set_ = "set_"  # 値を書く
    remove_ = "remove_"  # 項目を消す
    increment_ = "increment_"  # 数を足す
    append_ = "append_"  # リストの末尾に加える
    appendUnique_ = "appendUnique_"  # リストに無い値だけを加える
    removeValues_ = "removeValues_"  # リストから、等しい値を全て除く


class FieldUpdate(CloneableFile):
    """
    (en) A change of one field, used by the patch and patchOne queries.
    Other fields, and other values in the same list or map, are not touched.

    (ja) patch と patchOne のクエリで使う、1つの項目の変更です。
    他の項目や、同じリストやマップの中の他の値には触れません。
    """
    class_name = "FieldUpdate"
    version = "1"

    def __init__(self, type_: EnumFieldUpdateType, field: str, value: Any = None, values: Optional[List[Any]] = None):
        """
        Parameters
        ----------
        type_ : EnumFieldUpdateType
            set_, remove_, increment_, append_, appendUnique_ or removeValues_.
        field : str
            The field name. Nested fields can be specified with "." (e.g. address.city).
            Maps on the way are created if they are missing or None (set_, increment_, append_, appendUnique_).
        value : Any
            For set_ and increment_ (a number).
        values : Optional[List[Any]]
            For append_, appendUnique_ and removeValues_. Always a list, even for one value.

        Raises
        ------
        ValueError
            If the arguments are invalid.
        """
        super().__init__()
        name = type_.name
        if not isinstance(field, str) or not all(field.split(".")):
            raise ValueError(f"FieldUpdate({name}): field must be a field name.")
        if name in _NEEDS_VALUES:
            if not isinstance(values, list):
                raise ValueError(f'FieldUpdate({name}): "values" (a list) is required for "{field}".')
            if value is not None:
                raise ValueError(f'FieldUpdate({name}): use "values" (a list), not "value", for "{field}".')
        elif values is not None:
            raise ValueError(f'FieldUpdate({name}): use "value", not "values", for "{field}".')
        if name == "increment_" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ValueError(f'FieldUpdate({name}): "value" (a number) is required for "{field}".')
        self.type = type_
        self.field = field
        self.value = value
        self.values = values

    @classmethod
    def from_dict(cls, src: Dict[str, Any]) -> "FieldUpdate":
        name = src.get("type")
        if not isinstance(name, str) or name not in EnumFieldUpdateType.__members__:
            raise ValueError("FieldUpdate.type must be one of " + ", ".join(EnumFieldUpdateType.__members__) + ".")
        if name == "set_" and "value" not in src:  # 書き忘れで null が入るのを防ぐ
            raise ValueError(f'FieldUpdate(set_): "value" is required for "{src.get("field")}".')
        return cls(EnumFieldUpdateType[name], src.get("field"), UtilNonFinite.decode(src.get("value")),
                   UtilNonFinite.decode(src.get("values")))

    @override
    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"className": self.class_name, "version": self.version, "type": self.type.name,
                             "field": self.field}
        if self.type.name in _NEEDS_VALUES:
            d["values"] = UtilNonFinite.encode(self.values)
        elif self.type is not EnumFieldUpdateType.remove_:
            d["value"] = UtilNonFinite.encode(self.value)
        return d

    @override
    def clone(self) -> "FieldUpdate":
        return FieldUpdate.from_dict(self.to_dict())


def kind(v: Any) -> str:
    """エラー文で使う型の名前。"""
    return ("null" if v is None else "bool" if isinstance(v, bool) else "a number" if isinstance(v, (int, float))
            else "a string" if isinstance(v, str) else "a list" if isinstance(v, list) else "a map")


def apply_updates(item: Dict[str, Any], updates: List[FieldUpdate], copy) -> Tuple[Dict[str, Any], List[list]]:
    """
    要素を順番に書き換えた (新しい要素, 実際に起きた変更) を返す。元の要素と、その中のマップやリストは変えない。
    変更は [[項目, ...], 種類, 値] の形で、apply_edits がもう一度行える。
    できない変更があれば ValueError（呼び出し側が全体を取り消す）。
    copy(値, 深さ) は、値を検査して複製する関数。
    """
    top = dict(item)
    mine = {id(top): top}  # もう複製したマップ。途中で解放されて id が使い回されないよう、持っておく
    edits: List[list] = []
    for u in updates:
        t = u.type.name
        path = u.field.split(".")
        d = top
        for i, k in enumerate(path[:-1]):
            v = d.get(k)
            if v is None:
                if t in ("remove_", "removeValues_"):
                    d = None
                    break
                v = {}
            elif not isinstance(v, dict):
                raise ValueError(f'{t}: "{".".join(path[:i + 1])}" is {kind(v)}, not a map.')
            if id(v) not in mine:
                v = dict(v)
                mine[id(v)] = v
                d[k] = v
            d = v
        if d is None:
            continue
        k, depth = path[-1], len(path)
        v = d.get(k)
        if t == "remove_":
            if k in d:
                del d[k]
                edits.append([path, "remove"])
            continue
        if t == "set_":
            v = copy(u.value, depth)
        elif t == "increment_":
            if v is None:
                v = 0
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f'increment_: "{u.field}" is {kind(v)}, not a number.')
            v += u.value
            if isinstance(v, int) and not -(1 << 63) <= v < 1 << 63:
                raise ValueError(f'increment_: "{u.field}" does not fit in 64 bits.')
        else:
            old = v
            if v is None:
                if t == "removeValues_":
                    continue
                v = []
            if not isinstance(v, list):
                raise ValueError(f'{t}: "{u.field}" is {kind(v)}, not a list.')
            if t == "removeValues_":
                v = [x for x in v if not UtilCompare.contains(u.values, x)]
                if len(v) == len(old):
                    continue
            else:
                more: List[Any] = []
                if t == "append_":
                    more = copy(u.values, depth)
                else:
                    now = list(v)
                    for x in u.values:
                        if not UtilCompare.contains(now, x):
                            more.append(copy(x, depth + 1))
                            now.append(more[-1])
                v = v + more
                if old is not None:
                    d[k] = v
                    if more:
                        edits.append([path, "append", more])
                    continue
        d[k] = v
        edits.append([path, "set", v])
    return top, edits


def apply_edits(item: Dict[str, Any], edits: List[list]) -> Dict[str, Any]:
    """ログに残した変更を、もう一度行う。item を書き換え、edits の値も使い回す。途中のマップが無いか null なら、空のマップを作る。"""
    for path, how, *v in edits:
        d = item
        for k in path[:-1]:
            if d.get(k) is None:
                d[k] = {}
            d = d[k]
        if how == "append":
            d[path[-1]].extend(v[0])
        elif how == "set":
            d[path[-1]] = v[0]
        elif how == "remove":
            del d[path[-1]]
        else:
            raise ValueError(f"Unknown change: {how}")
    return item
