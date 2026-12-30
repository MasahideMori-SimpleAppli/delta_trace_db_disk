# coding: utf-8
"""
整理。MANIFEST より後のログの変更を、新しい塊にまとめる。

既存のファイルは変更しない。結果は、新しいデータファイルと、新しい MANIFEST の候補になる。
本体は候補の名前を変えるだけで切り替えられるので、別のプロセスで時間をかけて実行できる。
"""
import functools
import heapq
import json
import os
import sys
import threading
import time
import zlib
from typing import Any, Dict, Iterable, List, Set, Tuple

from delta_trace_db_disk import _format as fmt
from delta_trace_db_disk._coded import PLAIN, Plain
from delta_trace_db_disk._files import WINDOWS, point, remove, sync_dir, sync_fd
from delta_trace_db_disk._format import IndexRun, encode_block, encode_index_block, index_head, index_key
from delta_trace_db_disk._logindex import LogIndex, index_name, make_index
from delta_trace_db_disk._state import Cache, Col, Files, State, load_row, merged_rows, nested, overlay, patched, \
    row_size, scan
from delta_trace_db_disk.errors import CorruptedError

REWRITE_RATIO = 4  # パッチの変更が、塊の件数の 1/4 を超えたら塊を作り直す
MAX_PATCHES = 8
SORT_ROWS = 100_000  # 索引を作るときに、一度にメモリで並べ替える項目の数
MAX_RUNS = 6
OLD_LOGS = 256 << 20  # 1回の整理で目次を作る、古いログの大きさ


def log_name(n: int) -> str:
    return f"log-{n:08d}.dtl"


class Writer:
    """新しいデータファイル。"""

    def __init__(self, path: str, fid: int, name: str, io: Plain):
        self.io = io
        self._packer = io.packer()
        self.path = os.path.join(path, name)
        self.fid = fid
        self.name = name
        self.pos = 0
        self._f = open(self.path, "wb", buffering=1 << 20)

    def add(self, b: bytes) -> list:
        """[ファイル, 位置, 大きさ, CRC]"""
        self._f.write(b if self._packer is None else self._packer.add(b))
        self.pos += len(b)
        return [self.fid, self.pos - len(b), len(b), zlib.crc32(b)]

    def flush(self) -> None:
        if self._packer is not None:
            self._f.write(self._packer.flush())
        self._f.flush()

    def close(self, sync: bool = True) -> None:
        self.flush()
        if sync:
            sync_fd(self._f.fileno())
        self._f.close()


class BlockBuilder:
    """要素を受け取り、件数と大きさの上限で区切って塊にする。"""

    def __init__(self, out: Writer, blocks: List[list]):
        self.out = out
        self.blocks = blocks
        self.rows: List[Tuple[int, Dict[str, Any]]] = []
        self.size = 0

    def add(self, seq: int, item: Dict[str, Any], size: int) -> None:
        if self.rows and self.size + size > fmt.BLOCK_BYTES:
            self.flush()
        self.rows.append((seq, item))
        self.size += size
        if len(self.rows) >= fmt.BLOCK_ROWS:
            self.flush()

    def flush(self) -> None:
        if self.rows:
            ref = self.out.add(encode_block(self.rows))
            self.blocks.append(ref + [self.rows[0][0], self.rows[-1][0], len(self.rows), []])
            self.rows, self.size = [], 0


def _compact_rows(c: Col, out: Writer, full: bool, move) -> List[list]:
    rows = merged_rows(c.layers) if c.layers else {}
    keys = sorted(rows)
    if not keys and not full:
        return [move(ref) for ref in c.base.blocks]
    blocks: List[list] = []
    build = BlockBuilder(out, blocks)
    files = c.base.files
    k = 0
    last = len(c.base.blocks) - 1
    for i, ref in enumerate(c.base.blocks):
        e = k
        while e < len(keys) and keys[e] <= ref[5]:
            e += 1
        changes = e - k
        # 小さな末尾の塊は、続きの要素と合わせて作り直す
        tail = i == last and e < len(keys) and ref[6] < fmt.BLOCK_ROWS // 2 and ref[2] < fmt.BLOCK_BYTES // 2
        # 削除で小さくなった塊が並んでいたら、1つにまとめる
        tail = tail or _small(ref) and (bool(build.rows) or i < last and _small(c.base.blocks[i + 1]))
        total = changes + sum(p[4] for p in ref[7])
        # 塊から消えた要素が戻るときは、パッチでは表せないので作り直す
        again = bool(c.back) and not c.back.isdisjoint(keys[k:e])
        if full or tail or again or total * REWRITE_RATIO > ref[6]:
            seqs, ds = patched(files, ref)
            size = ref[2] // max(ref[6], 1)
            hit = {s: rows[s] for s in keys[k:e]}
            for s, d in overlay(seqs, ds, hit):
                v = hit.get(s)
                build.add(s, d, size if v is None else row_size(v))
        else:
            build.flush()
            if changes:
                ref = ref[:7] + [_add_patch(files, out, ref[7], [(s, rows[s]) for s in keys[k:e]])]
            blocks.append(move(ref))
        k = e
    for s in keys[k:]:
        v = rows[s]
        if v is not None:
            build.add(s, load_row(v), row_size(v))
    build.flush()
    return blocks


def _small(ref: list) -> bool:
    return ref[6] < fmt.BLOCK_ROWS // 4 and ref[2] < fmt.BLOCK_BYTES // 4


def _add_patch(files: Files, out: Writer, patches: List[list], changes: List[Tuple[int, Any]]) -> List[list]:
    """変更だけの小さな塊を重ねる。大きさの近いものはまとめ、読むときの枚数を抑える。"""
    patches = list(patches)
    put = {s: load_row(v) for s, v in changes if v is not None}
    gone = {s for s, v in changes if v is None}
    n = len(changes)
    while patches and (patches[-1][4] <= 2 * n or len(patches) >= MAX_PATCHES):
        b = files.block(patches.pop())
        for s, d in zip(b.seqs, b.dicts()):
            if s not in put and s not in gone:
                put[s] = d
        gone.update(s for s in b.deleted if s not in put)
        n = len(put) + len(gone)
    return patches + [out.add(encode_block(sorted(put.items()), sorted(gone))) + [n]]


# ---------------------------------------------------------------- 索引
def _write_run(out: Writer, entries: Iterable[Tuple[Tuple[int, Any], int]]) -> Dict[str, Any]:
    ref: Dict[str, Any] = {"n": 0, "heads": [], "blocks": []}
    buf: list = []
    prev = None

    def flush():
        ref["heads"].append(index_head(buf[0][0]))
        ref["blocks"].append(out.add(encode_index_block(buf)))
        ref["n"] += len(buf)
        buf.clear()

    for e in entries:
        if e == prev:
            continue
        prev = e
        buf.append(e)
        if len(buf) >= fmt.INDEX_ROWS:
            flush()
    if buf:
        flush()
    return ref


def _rebuild_index(c: Col, field: str, out: Writer, files: Files) -> List[Dict[str, Any]]:
    """今の中身から索引を作り直す。大きなコレクションでも、並べ替えは区切って行う。"""
    runs, buf = [], []
    tmp = None

    def flush():
        nonlocal tmp
        buf.sort()
        if tmp is None:
            tmp = Writer(os.path.dirname(out.path), -1, out.name + ".tmp", out.io)
        runs.append(_write_run(tmp, iter(buf)))
        buf.clear()

    for seqs, ds in scan(c, {field.split(".")[0]}):
        for s, d in zip(seqs, ds):
            k = index_key(nested(d, field))
            if k is not None:
                buf.append((k, s))
        if len(buf) >= SORT_ROWS:
            flush()
    if tmp is None:  # 1度に並べ替えられる大きさ
        buf.sort()
        return [_write_run(out, iter(buf))] if buf else []
    if buf:
        flush()
    tmp.close(sync=False)
    files.open[-1] = out.io.open(tmp.path)
    remove(tmp.path)
    runs = _merge_runs(files, out, runs)
    del files.open[-1]
    return runs


def _merge_runs(files: Files, out: Writer, refs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [_write_run(out, heapq.merge(*(IndexRun(files, r).entries() for r in refs)))]


def _compact_index(c: Col, field: str, out: Writer, files: Files, full: bool, move) -> List[Dict[str, Any]]:
    old = [r.ref for r in c.base.runs.get(field, ())]
    new: Dict[Tuple[int, Any], List[int]] = {}
    for layer in c.layers:
        for k, s in layer.ix.get(field, {}).items():
            new.setdefault(k, []).extend(s)
    count = sum(map(len, new.values()))
    total = count + sum(r["n"] for r in old)
    # 古い項目が増えすぎたら作り直す。履歴を消すときも、古い値を残さないよう作り直す
    if full or field in c.pending or total > 1.5 * c.length + 1000:
        return _rebuild_index(c, field, out, files)
    if not count:
        return [dict(r, blocks=[move(b) for b in r["blocks"]]) for r in old]
    # 大きさの近い索引はまとめ、検索で見る本数を抑える
    fresh = sorted((k, s) for k, ss in new.items() for s in ss)
    size, merge = count, []
    while old and (old[-1]["n"] <= 2 * size or len(old) >= MAX_RUNS):
        merge.append(IndexRun(files, old.pop()))
        size += merge[-1].ref["n"]
    run = _write_run(out, heapq.merge(fresh, *(m.entries() for m in merge)))
    return [dict(r, blocks=[move(b) for b in r["blocks"]]) for r in old] + [run]


# ---------------------------------------------------------------- 全体
def live_bytes(m: Dict[str, Any]) -> Dict[int, int]:
    """データファイルごとの、使われている大きさ。"""
    use: Dict[int, int] = {}

    def add(b):
        use[b[0]] = use.get(b[0], 0) + b[2]

    for c in m["cols"]:
        for ref in c["blocks"]:
            add(ref)
            for p in ref[7]:
                add(p)
        for runs in c["runs"].values():
            for r in runs:
                for b in r["blocks"]:
                    add(b)
    return use


def _index_old_logs(path: str, first: int, io: Plain) -> None:
    """0.4.0 までの版が残したログの目次を作る。1回の整理が長くならないよう、新しいものから少しずつ。"""
    left = OLD_LOGS
    names = set(os.listdir(path))
    logs = [int(x[4:12]) for x in names
            if len(x) == 16 and x.startswith("log-") and x.endswith(".dtl") and x[4:12].isascii() and x[4:12].isdigit()]
    for n in sorted(logs, reverse=True):
        if n < first and index_name(n) not in names:
            f = io.open(os.path.join(path, log_name(n)))
            size = f.length()
            left -= size
            if left < 0 and left + size < OLD_LOGS:
                return
            make_index(path, n, LogIndex().extend(f, size), size, io)


def _move(files: Files, sparse: Set[int], out: Writer, b: list) -> list:
    """塊が、消えるファイルの中にあれば、新しいファイルに移す。"""
    if len(b) == 8 and b[7]:
        b = b[:7] + [[_move(files, sparse, out, p) for p in b[7]]]
    if b[0] not in sparse:
        return b
    return out.add(files[b[0]].read(b[1], b[2])) + b[4:]


def compact(path: str, last_log: int, token: str, full: bool = False, io: Plain = PLAIN) -> Dict[str, Any]:
    """
    MANIFEST と、last_log までのログから、新しい MANIFEST の候補を作る。
    """
    t0 = time.perf_counter()
    m = fmt.decode_manifest(io.read_file(os.path.join(path, "MANIFEST")))
    names = {int(k): v for k, v in m["files"].items()}
    fid = m["next_file"]
    out = Writer(path, fid, f"data-{fid:08d}-{token}.dtc", io)
    names[fid] = out.name
    files = Files({i: io.open(os.path.join(path, n)) for i, n in names.items()}, Cache(64), Cache(64))
    state = State()
    state.load(m, files)
    for n in range(m["log"], last_log + 1):
        f = io.open(os.path.join(path, log_name(n)))
        size, index = f.length(), LogIndex()
        _, _, complete = state.replay_log(f, size, index)
        if not complete:
            raise CorruptedError(f"{log_name(n)} is damaged.")
        make_index(path, n, index, size, io)
    _index_old_logs(path, m["log"], io)
    # 半分以上が使われていないファイルからは、残りを新しいファイルへ移す
    use = live_bytes(m)
    sparse = {i for i, n in use.items() if n * 2 < files[i].length()}

    # 自分自身を呼ぶ内側の関数にすると、参照が循環し、終わった後もファイルが開いたまま残る
    move = functools.partial(_move, files, sparse, out)
    cols = []
    for c in state.cols.values():
        blocks = _compact_rows(c, out, full, move)
        runs = {f: _compact_index(c, f, out, files, full, move) for f in c.indexes}
        cols.append({"id": c.id, "name": c.name, "serial": c.serial, "next": c.next, "length": c.length,
                     "indexes": list(c.indexes), "blocks": blocks, "runs": runs})
        point("compact_mid")
    out.close()
    point("compact_data")
    new = {"format": state.format, "id": m["id"], "commit": state.commit_id, "at": state.at, "log": last_log + 1,
           "next_cid": state.next_cid, "next_file": fid + 1, "indexes": state.indexes, "files": {}, "cols": cols}
    used = live_bytes(new)
    new["files"] = {str(i): names[i] for i in sorted(used)}
    if fid not in used:
        remove(out.path)
    name = f"MANIFEST.{token}.tmp"
    io.write_file(os.path.join(path, name), fmt.encode_manifest(new))
    sync_dir(path)
    point("compact_manifest")
    return {"manifest": name, "written": out.pos, "seconds": time.perf_counter() - t0}


def main(args: Dict[str, Any]) -> None:
    """別プロセスとしての入口。標準入力が閉じたら（＝本体が落ちたら）すぐに終わる。"""

    def watch():
        sys.stdin.read()
        os._exit(3)

    threading.Thread(target=watch, daemon=True).start()
    if not WINDOWS:  # Windows では、起動するときに優先度を下げている
        try:
            os.nice(5)
        except OSError:
            pass
    result = compact(**args)
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    os._exit(0)
