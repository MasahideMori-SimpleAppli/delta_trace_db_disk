# coding: utf-8
"""
要素の一部だけの更新（patch）。

FieldUpdate.apply と同じ結果になる処理に、「実際に起きた変更」を取り出すことを加えたもの。大きな要素で、
変わった所だけをログに書くために使う。
"""
from typing import Any, Dict, List, Tuple

from delta_trace_db import FieldUpdate
from delta_trace_db.query.util_compare import UtilCompare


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
        # コレクションのリスト(0)と要素(1)の2階層も含めて深さを数える。
        depth = len(path) + 1
        if t not in ("remove_", "removeValues_") and depth > 100:
            raise ValueError("Exceeded max allowed nesting depth")
        d = top
        for i, k in enumerate(path[:-1]):
            v = d.get(k)
            if v is None:
                if t in ("remove_", "removeValues_"):
                    d = None
                    break
                v = {}
            elif not isinstance(v, dict):
                raise ValueError(f'{t}: "{".".join(path[:i + 1])}" is {FieldUpdate._kind(v)}, not a map.')
            if id(v) not in mine:
                v = dict(v)
                mine[id(v)] = v
                d[k] = v
            d = v
        if d is None:
            continue
        k = path[-1]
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
                raise ValueError(f'increment_: "{u.field}" is {FieldUpdate._kind(v)}, not a number.')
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
                raise ValueError(f'{t}: "{u.field}" is {FieldUpdate._kind(v)}, not a list.')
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
