# coding: utf-8
"""
docs/FORMAT.md だけを元にした、読み取り専用の実装例。delta_trace_db_disk には依存しない。

    python format_data/read.py <フォルダ>      今の中身を expected.json と同じ形で出力する
"""
import copy
import json
import os
import struct
import sys
import zlib


def check(ok, message):
    if not ok:
        raise ValueError(message)


FLOATS = {"NaN": float("nan"), "Infinity": float("inf"), "-Infinity": float("-inf")}


def number(v):
    """{"$float":"NaN"} などを数値に戻す。"""
    if isinstance(v, dict):
        if list(v) == ["$float"] and isinstance(v["$float"], str) and v["$float"] in FLOATS:
            return FLOATS[v["$float"]]
        return item(v)
    return [number(x) for x in v] if isinstance(v, list) else v


def item(v):
    return {k: number(x) for k, x in v.items()}


def saved(v):
    """expected.json と同じ形（to_dict の形）にする。"""
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return {"$float": "NaN" if v != v else "Infinity" if v > 0 else "-Infinity"}
    if isinstance(v, dict):
        return {k: saved(x) for k, x in v.items()}
    return [saved(x) for x in v] if isinstance(v, list) else v


def read_manifest(path):
    with open(path, "rb") as f:
        b = f.read()
    check(b[:9] == b"DTDBMAN1 " and int(b[9:17], 16) == zlib.crc32(b[18:]), "MANIFEST")
    m = json.loads(b[18:])
    check(m["format"] in (1, 2, 3, 4), "format")
    return m


class Reader:
    def __init__(self, path):
        self.path = path
        self.m = m = read_manifest(os.path.join(path, "MANIFEST"))
        self.data = {}
        for k, name in m["files"].items():
            with open(os.path.join(path, name), "rb") as f:
                self.data[int(k)] = f.read()
        self.commit, self.indexes = m["commit"], m["indexes"]
        self.cols = {c["name"]: {"rows": self.rows(c), "serial": c["serial"], "next": c["next"]} for c in m["cols"]}
        for c in m["cols"]:
            check(len(self.cols[c["name"]]["rows"]) == c["length"], "length")
            self.check_index(c)
        n = m["log"]
        while os.path.exists(p := os.path.join(path, f"log-{n:08}.dtl")):
            self.log(p)
            n += 1
        check(n > m["log"], "log")

    def part(self, ref):
        b = self.data[ref[0]][ref[1]:ref[1] + ref[2]]
        check(zlib.crc32(b) == ref[3], "CRC")
        return b

    def block(self, ref):
        """({seq: 要素}, [消えた seq])"""
        b = self.part(ref)
        size = struct.unpack_from("<I", b)[0]
        h, body = json.loads(b[4:4 + size]), b[4 + size:]
        cut = lambda p: body[p[0]:p[0] + p[1]]
        u64 = lambda p: struct.unpack(f"<{p[1] // 8}Q", cut(p))
        n = h["n"]
        seqs = u64(h["seq"]) if "seq" in h else range(h.get("first", 0), h.get("first", 0) + n)

        def column(c, convert):
            text, table = cut(c[0]), struct.unpack(f"<{n + 1}I", cut(c[1]))
            values = json.loads(text)
            check([json.loads(text[table[i]:table[i + 1] - 1]) for i in range(n)] == values, "位置の表")
            return [convert(v) for v in values]

        if "rows" in h:
            items = column(h["rows"], item)
        else:
            cols = {k: column(c, number) for k, c in h["cols"].items()}
            shape = cut(h["shape"]) if "shape" in h else bytes(n)
            items = [{k: cols[k][i] for k in h["shapes"][shape[i]]} for i in range(n)]
        return dict(zip(seqs, items)), u64(h["del"]) if "del" in h else ()

    def rows(self, c):
        out = {}
        for ref in c["blocks"]:
            rows, _ = self.block(ref)
            check(len(rows) == ref[6] and min(rows) == ref[4] and max(rows) == ref[5], "blocks")
            for p in ref[7]:
                put, gone = self.block(p)
                check(len(put) + len(gone) == p[4] and set(put) <= set(rows), "パッチ")
                rows.update(put)
                for s in gone:
                    del rows[s]
            out.update(rows)
        check(list(out) == sorted(out), "seq の順")
        return out

    def check_index(self, c):
        """今の要素の項目が、必ず索引にあることを確かめる。"""
        for field, runs in c["runs"].items():
            found = set()
            for r in runs:
                before = None
                for head, ref in zip(r["heads"], r["blocks"]):
                    keys, seqs = number(json.loads(self.part(ref)))
                    e = [(key(k), s) for k, s in zip(keys, seqs)]
                    check(e == sorted(e) and (before is None or before <= e[0]) and key(number(head)) <= e[0][0], "索引の順")
                    before = e[-1]
                    found.update(e)
            for s, d in self.cols[c["name"]]["rows"].items() if c["name"] in self.cols else ():
                for k in field.split("."):
                    d = d.get(k) if isinstance(d, dict) else None
                check(isinstance(d, (list, dict)) or d != d or (key(d), s) in found, "索引に項目が無い")

    def log(self, path):
        with open(path, "rb") as f:
            b = f.read()
        check(b[:8] == b"DTDBLOG1", "log")
        pos, waiting = 8, []
        while pos + 16 <= len(b):
            kind, crc, n = struct.unpack_from("<4sIQ", b, pos)
            body = b[pos + 16:pos + 16 + n]
            if kind not in (b"DTCM", b"DTPT") or len(body) != n or zlib.crc32(body) != crc:
                break  # 書きかけの末尾（破損との区別は省略）
            pos += 16 + n
            size = struct.unpack_from("<I", body)[0]
            info = json.loads(body[4:4 + size])
            if info["id"] <= self.m["commit"]:
                continue
            check(info["id"] == self.commit + 1, "確定の番号")
            waiting.append((info["ops"], body[4 + size:]))
            if kind == b"DTCM":
                for ops, rows in waiting:
                    self.apply(ops, rows)
                waiting = []
                self.commit += 1

    def apply(self, ops, data):
        pos = 0
        for op in ops:
            t = op[0]
            if t == "new":
                self.cols[op[2]] = {"rows": {}, "serial": 0, "next": 1}
            elif t == "drop":
                del self.cols[op[1]]
            elif t == "clear":
                self.cols[op[1]]["rows"] = {}
            elif t == "serial":
                self.cols[op[1]]["serial"] = op[2]
            elif t == "next":
                self.cols[op[1]]["next"] = op[2]
            elif t == "back":
                c = self.cols[op[1]]
                for s, n in zip(op[2], op[3]):
                    check(s not in c["rows"], "back")
                    c["rows"][s] = item(json.loads(data[pos:pos + n]))
                    pos += n
                c["rows"] = dict(sorted(c["rows"].items()))
                c["next"] = max(c["next"], op[2][-1] + 1)
            elif t == "put":
                c = self.cols[op[1]]
                add = isinstance(op[2], int)
                for s, n in zip(range(op[2], op[2] + len(op[3])) if add else op[2], op[3]):
                    c["rows"][s] = item(json.loads(data[pos:pos + n]))
                    pos += n
                    if add:
                        c["next"] = max(c["next"], s + 1)
            elif t == "edit":
                rows = self.cols[op[1]]["rows"]
                for s, n in zip(op[2], op[3]):
                    rows[s] = copy.deepcopy(rows[s])  # copy で複製したコレクションと共有している
                    for path, how, *value in json.loads(data[pos:pos + n]):
                        edit(rows[s], path, how, *map(number, value))
                    pos += n
            elif t == "del":
                for s in op[2]:
                    del self.cols[op[1]]["rows"][s]
            elif t == "copy":
                a = self.cols[op[1]]
                self.cols[op[2]] = {**a, "rows": dict(a["rows"])}
            elif t == "index":
                self.indexes.setdefault(op[1], []).append(op[2])
            elif t == "noindex":
                self.indexes[op[1]].remove(op[2])
            elif t == "format":
                check(op[1] in (1, 2, 3, 4), "format")
            else:
                check(t == "q", f"ops: {t}")
        check(pos == len(data), "要素の長さ")

    def result(self):
        return {"commit": self.commit, "indexes": {k: v for k, v in self.indexes.items() if v}, "collections": {
            k: {"className": "Collection", "version": "17", "data": [saved(d) for d in c["rows"].values()], "serialNum": c["serial"]}
            for k, c in self.cols.items()}}


def edit(d, path, how, value=None):
    for k in path[:-1]:
        if d.get(k) is None:
            d[k] = {}
        d = d[k]
    if how == "set":
        d[path[-1]] = value
    elif how == "append":
        d[path[-1]] = d[path[-1]] + value
    else:
        check(how == "remove", "edit")
        del d[path[-1]]


def key(v):
    return (0, 0) if v is None else (2, v) if isinstance(v, str) else (1, v)


if __name__ == "__main__":
    print(json.dumps(Reader(sys.argv[1]).result(), ensure_ascii=False, separators=(",", ":")))
