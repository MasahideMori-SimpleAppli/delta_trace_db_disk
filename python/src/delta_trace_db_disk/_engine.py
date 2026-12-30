# coding: utf-8
"""
保存層。確定、復旧、整理、履歴、バックアップ。クエリの意味は知らない。

ロックの順番: _clock（整理は1つずつ）> _admin（ファイルの切り替えと削除）> _wlock（書き込みは1つずつ）> _lock（状態の差し替え）
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from delta_trace_db_disk import _format as fmt
from delta_trace_db_disk._coded import Plain
from delta_trace_db_disk._compact import compact, live_bytes, log_name
from delta_trace_db_disk._files import WINDOWS, DirectoryLock, ReadFile, give_way, long_path, open_to_write, point, remove, \
    replace_file, sync_dir, sync_fd
from delta_trace_db_disk._format import IndexRun
from delta_trace_db_disk._logindex import LogIndex, index_name
from delta_trace_db_disk._signs import Signs
from delta_trace_db_disk._state import Base, Cache, Col, Files, Layer, Located, State, Tx
from delta_trace_db_disk.errors import CorruptedError, DecodeError, DiskDatabaseError, WriteFailedError

logger = logging.getLogger("delta_trace_db_disk")
PART_BYTES = 32 << 20
COMPACT_ROWS = 10_000  # ログの中の要素は塊より走査が遅いので、小さくても数が多ければ整理する
LOG_INDEXES = 200  # メモリに持つ、ログの目次の数
UNSYNCED_SECONDS = 1.0  # sync=False でも、これより長くは書き切りを先延ばしにしない
_NAMES = re.compile(r"(MANIFEST|LOCK|log-\d{8}\.dt[lx]|data-\d{8}-[0-9a-f]+\.dt[ct]|savepoint-\d+\.dts)$")
_TEMP = re.compile(r"(MANIFEST\.[0-9a-f]+\.tmp|.*\.dtc\.tmp|.*\.dts\.tmp|.*\.dtx\.tmp)$")
_WORKER = ("import sys,json;a=json.loads(sys.stdin.readline());sys.path[:]=a.pop('sys_path');"
           "from delta_trace_db_disk._compact import main;main(a)")


def savepoint_name(commit: int) -> str:
    return f"savepoint-{commit}.dts"


def _refuse_links(path: str) -> None:
    """中にシンボリックリンクがあれば、名前によらずエラーにする。細工されたリンクから、フォルダの外のファイルに書かないため。"""
    for n in os.listdir(path):
        if os.path.islink(os.path.join(path, n)):
            raise DiskDatabaseError(f"{n} must not be a symbolic link.")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Engine:
    def __init__(self, path: str, create: bool, sync: bool, compact_bytes: int, compaction: str, cache_blocks: int,
                 io: Plain):
        self.path = os.path.abspath(path)
        self._dir = long_path(self.path)  # ファイルの操作に使う形
        self.sync = sync
        self.compact_bytes = compact_bytes
        self.compaction = compaction
        self._io = io
        self._blocks = Cache(cache_blocks)
        self._indexes = Cache(max(cache_blocks // 50, 64))
        self._clock = threading.RLock()
        self._admin = threading.RLock()
        self._wlock = threading.RLock()
        self._lock = threading.Lock()
        self._idle = threading.Condition()
        self._running = False
        self._proc: Optional[subprocess.Popen] = None
        self._broken: Optional[str] = None
        self._signs = Signs(io)
        self._ilock = threading.Lock()
        self._logs = Cache(LOG_INDEXES)
        self._tail: Tuple[int, LogIndex] = (0, LogIndex())  # 書いている途中のログの目次。履歴を使うときに続きを加える
        self._retry_at = 0
        self.closed = False
        self.dropped_bytes = 0  # 開いたときに捨てた、書きかけの末尾の大きさ
        self.pauses: deque = deque(maxlen=1000)  # 整理のために書き込みを止めた時間（秒）
        self.last_compaction: Dict[str, Any] = {}
        if create:
            os.makedirs(self._dir, exist_ok=True)
        elif not os.path.isdir(self._dir):
            raise FileNotFoundError(f"The database does not exist: {self.path}")
        _refuse_links(self._dir)  # LOCK もリンクの先に作られるので、ロックより前に確かめる
        self._fd: Optional[int] = None
        self._dirlock = DirectoryLock(self._dir)
        try:
            self._open(create)
        except BaseException:
            if self._fd is not None:
                os.close(self._fd)
            self._dirlock.release()
            raise
        self.request_compaction()

    def _p(self, name: str) -> str:
        return os.path.join(self._dir, name)

    # ------------------------------------------------------------ 開く、閉じる
    def _open(self, create: bool) -> None:
        names = os.listdir(self._dir)
        if "MANIFEST" not in names:
            if any(n.startswith("data-") for n in names) or any(
                    n.startswith("log-") and self._io.open(self._p(n)).used() > len(fmt.LOG_HEADER) for n in names):
                raise CorruptedError("MANIFEST is missing.")
            if not create:
                raise FileNotFoundError(f"The database does not exist: {self.path}")
            if any(not _NAMES.match(n) and not _TEMP.match(n) for n in names):
                raise DiskDatabaseError(f"The directory is not empty: {self.path}")
            m = {"format": fmt.FIRST_FORMAT, "id": uuid.uuid4().hex, "commit": 0, "at": now(), "log": 1,
                 "next_cid": 1, "next_file": 1, "indexes": {}, "files": {}, "cols": []}
            self._new_log(1)
            self._io.write_file(self._p(savepoint_name(0)), fmt.encode_manifest(m))
            self._io.write_file(self._p("MANIFEST.0.tmp"), fmt.encode_manifest(m))
            replace_file(self._p("MANIFEST.0.tmp"), self._p("MANIFEST"))
        self._io.check(self._p("MANIFEST"))
        self.manifest = m = fmt.decode_manifest(self._io.read_file(self._p("MANIFEST")))
        self.state = State()
        self.state.load(m, self._files(m))
        n = m["log"]
        self._frozen_bytes = 0  # まだ整理していない、書き終えたログの大きさ
        self._set_row_limit()
        while True:
            path = self._p(log_name(n))
            if not os.path.exists(path):
                raise CorruptedError(f"{log_name(n)} is missing.")
            last = not os.path.exists(self._p(log_name(n + 1)))
            f = self._io.open(path)
            size = f.length()
            if not fmt.LogReader(f, size).header_ok():
                if not last or f.used() > len(fmt.LOG_HEADER):
                    raise CorruptedError(f"{log_name(n)} is damaged.")
                self._new_log(n)
                size, f = len(fmt.LOG_HEADER), self._io.open(path)
            good, _, complete = self.state.replay_log(f, size)
            if last:
                break
            if not complete:
                raise CorruptedError(f"{log_name(n)} is damaged.")
            self._frozen_bytes += size
            n += 1
        self._rows = sum(len(x.rows) for c in self.state.cols.values() for x in c.layers)  # 整理していない要素の数
        self._log = n
        if good < size:
            # 書きかけの末尾は捨てる。一度は書き切られていた部分なら、書きかけではなく破損
            fmt.LogReader(f, size).check_decoded(good)
            if fmt.LogReader(f, size).was_durable(good):
                raise CorruptedError(f"{log_name(n)} is damaged at {good}.")
        self._fd = open_to_write(path)
        self._size = good
        self._read = f
        if good < size:
            self.dropped_bytes = size - good
            logger.warning("Dropped %d bytes of an unfinished commit at the end of %s.", size - good, path)
            self._io.truncate(self._fd, f, good)
        # 前回のプロセスが書き切りを待たずに落ちていても、ここから先は確実に残るようにする
        sync_fd(self._fd, whole=True)
        sync_dir(self._dir)
        self._durable, self._synced_at = good, time.monotonic()
        self._collect()

    def _files(self, m: Dict[str, Any]) -> Files:
        old = self.state_files() if hasattr(self, "state") else {}
        opened = {}
        for k, name in m["files"].items():
            path = self._p(name)
            try:
                opened[int(k)] = old.get(path) or self._io.open(path)
            except FileNotFoundError:
                raise CorruptedError(f"{name} is missing.") from None
        self._open_files = {f.path: f for f in opened.values()}
        return Files(opened, self._blocks, self._indexes, self._signs)

    def _set_row_limit(self) -> None:
        self._row_limit = max(COMPACT_ROWS, sum(c.length for c in self.state.cols.values()) // 20)

    def state_files(self) -> Dict[str, ReadFile]:
        return getattr(self, "_open_files", {})

    def _new_log(self, n: int) -> None:
        self._io.write_file(self._p(log_name(n)), fmt.LOG_HEADER)
        sync_dir(self._dir)

    def close(self) -> None:
        with self._wlock:
            if self.closed:
                return
            self.closed = True
        with self._idle:
            if self._proc is not None:
                self._proc.kill()  # 整理は、次に開いたときにやり直せる
            while self._running:
                self._idle.wait()
        with self._clock, self._admin, self._wlock:
            if not self.sync and self._broken is None:
                sync_fd(self._fd)
            os.close(self._fd)
            # ファイルを手放す。Windows では、開いたままだとフォルダを移動できない
            self.state.cols, self._read, self._open_files = {}, None, {}
            self._blocks, self._indexes = Cache(1), Cache(1)
            self._dirlock.release()

    def check_open(self) -> None:
        if self.closed:
            raise DiskDatabaseError("The database is closed.")

    # ------------------------------------------------------------ 読み取り
    def snapshot(self, names: Optional[Iterable[str]] = None) -> Dict[str, Col]:
        """今の状態を固定して返す。後の書き込みや整理の影響を受けない。"""
        self.check_open()
        with self._lock:
            cols = self.state.cols
            out = {n: cols[n].copy() for n in (cols if names is None else names) if n in cols}
            for c in out.values():
                if c.layers:
                    c.layers[-1].shared = True
        return out

    def fork(self) -> State:
        """今の状態の写し。変えても、データベースには影響しない。"""
        self.check_open()
        s = State()
        with self._lock:
            now = self.state
            s.cols = {n: c.copy() for n, c in now.cols.items()}
            for c in s.cols.values():
                if c.layers:
                    c.layers[-1].shared = True
            s.indexes, s.next_cid, s.commit_id, s.at, s.format = now.indexes, now.next_cid, now.commit_id, now.at, now.format
        return s

    # ------------------------------------------------------------ 書き込み
    def write(self, run: Callable[[Tx], Tuple[Any, Optional[Dict[str, Any]]]]):
        """
        run を実行し、変更を1回で確定する。run は (戻り値, ログに残す情報) を返す。
        情報が None、または例外のときは、何も変わらない。
        """
        self._wait_compaction()
        with self._wlock:
            self.check_open()
            if self._broken is not None:
                raise WriteFailedError(self._broken)
            start = self._size
            tx = self.state.begin(self._spill)
            try:
                value, meta = run(tx)
            except BaseException:
                self._abort(start)
                raise
            if meta is None or not (tx.ops or self._size > start):
                self._abort(start)
                return value
            try:
                self._commit(tx, meta, start)
            except (OSError, DiskDatabaseError):
                raise
            except BaseException as e:
                if self._size > start and self._broken is None:
                    # 割り込みなどで、ログと手元の状態がずれたかもしれない。開き直せば正しい状態に戻る
                    self._broken = f"Writing was interrupted. Open the database again: {e!r}"
                raise
        self.request_compaction()
        give_way()  # 書き込みを続けるスレッドが、他のスレッドの書き込みを待たせ続けないようにする
        return value

    def _abort(self, start: int) -> None:
        if self._size > start:  # 途中まで流した大きな変更を取り消す
            self._size = start
            try:
                self._io.truncate(self._fd, self._read, start)
                sync_fd(self._fd, whole=True)
                self._durable = start
            except OSError as e:
                self._broken = f"Writing to the log failed: {e}"

    def _append(self, frame: bytes, start: int) -> int:
        """ログの末尾に書く。書けなければ、確定前の位置まで戻す。"""
        pos = self._size
        try:
            data = self._io.encode(frame, pos)
        except WriteFailedError:
            self._abort(start)
            raise
        try:
            point("log_write")
            self._io.write(self._fd, self._read, data, pos)
        except OSError as e:
            self._size = pos + 1
            self._abort(start)
            raise WriteFailedError(f"The change was not saved: {e}") from e
        except BaseException as e:
            self._broken = f"Writing was interrupted. Open the database again: {e!r}"
            raise
        self._size = pos + len(frame)
        return pos

    def _spill(self, tx: Tx) -> None:
        if tx.bytes < PART_BYTES:
            return
        start = self._size if not hasattr(tx, "start") else tx.start
        tx.start = start
        meta = {"id": self.state.commit_id + 1, "d": self._durable, "ops": tx.ops}
        frame, at = fmt.make_frame(fmt.PART, meta, tx.rows)
        pos = self._append(frame, start) + at
        rows = iter(tx.rows)
        for op in tx.ops:  # 書いた要素は、メモリに持たずログの位置だけを覚える
            if op[0] not in fmt.ROW_OPS:
                continue
            c = tx.cols.get(op[1])
            mine = c.layers[-1].rows if c is not None else {}
            seqs = range(op[2], op[2] + len(op[3])) if type(op[2]) is int else op[2]
            for s, n, b in zip(seqs, op[3], rows):
                if mine.get(s) is b:
                    mine[s] = Located(self._read, pos, n)
                pos += n
        self._rows += len(tx.rows)
        tx.ops, tx.rows, tx.bytes = [], [], 0

    def _commit(self, tx: Tx, meta: Dict[str, Any], start: int) -> None:
        at = max(now(), self.state.at)  # 時計が戻っても、時刻は後戻りさせない
        try:
            frame = self._frame(tx, at, meta)
        except BaseException:
            self._abort(start)
            raise
        self._append(frame, start)
        point("log_written")
        if self.sync or time.monotonic() - self._synced_at > UNSYNCED_SECONDS:
            try:
                sync_fd(self._fd)
                self._durable, self._synced_at = self._size, time.monotonic()
            except OSError as e:
                # 書き切れたかどうかが分からない。続けると壊れるおそれがあるので止める
                self._broken = f"Writing to the disk failed. Open the database again: {e}"
                raise WriteFailedError(self._broken) from e
        point("log_synced")
        with self._lock:
            self.state.publish(tx)
            self.state.commit_id += 1
            self.state.at = at
        self._rows += len(tx.rows) + sum(len(op[2]) for op in tx.ops if op[0] == "del")

    def _frame(self, tx: Tx, at: str, meta: Dict[str, Any]) -> bytes:
        head = {"id": self.state.commit_id + 1, "d": self._durable, "at": at, **meta, "ops": tx.ops}
        return fmt.make_frame(fmt.COMMIT, head, tx.rows)[0]

    # ------------------------------------------------------------ 整理
    def pending_bytes(self) -> int:
        return self._frozen_bytes + self._size - len(fmt.LOG_HEADER)

    def _wait_compaction(self) -> None:
        """整理が追いつかないときは、メモリとログが膨らみ続けないよう書き込みを待たせる。"""
        if self._running and self._size > 8 * self.compact_bytes:
            with self._idle:
                while self._running:
                    self._idle.wait()

    def request_compaction(self, force: bool = False) -> None:
        """必要なら、裏で整理を始める。"""
        if not force:
            size = self.pending_bytes()
            large = size >= self.compact_bytes or self._rows >= self._row_limit
            if self.compaction == "manual" or not large or size < self._retry_at:
                return
        with self._idle:
            if self._running or self.closed or self._broken is not None:
                return
            self._running = True
        threading.Thread(target=self._background, name="delta_trace_db_disk", daemon=True).start()

    def _background(self) -> None:
        try:
            with self._clock:
                if not self.closed:
                    self.compact()
        except Exception as e:
            if not self.closed:
                self.last_compaction = {"error": repr(e)}
                self._retry_at = self.pending_bytes() + self.compact_bytes  # ログが増えてから、もう一度試す
                logger.warning("Compaction failed. The data is safe in the log: %r", e)
        finally:
            with self._idle:
                self._running = False
                self._idle.notify_all()

    def compact(self, full: bool = False) -> None:
        """整理を1回行い、終わるまで待つ。書き込みを止めるのは、ログの切り替えと状態の差し替えの間だけ。"""
        with self._clock:
            self.check_open()
            t0 = time.perf_counter()
            with self._wlock:
                t = time.perf_counter()
                last, marks = self._freeze()
                rows = self._rows
                self.pauses.append(time.perf_counter() - t)
            point("frozen")
            token = uuid.uuid4().hex[:12]
            try:
                info = self._run_worker({"path": self._dir, "last_log": last, "token": token, "full": full})
            except BaseException:
                self._discard(token)
                raise
            tmp = self._p(info["manifest"])
            m = fmt.decode_manifest(self._io.read_file(tmp))
            with self._admin:
                self.check_open()
                bases = self._load_bases(m)
                point("before_install")
                try:
                    replace_file(tmp, self._p("MANIFEST"))
                    point("installed")
                    with self._wlock:
                        t = time.perf_counter()
                        old = self._install(m, bases, marks)
                        self._rows -= rows
                        self._set_row_limit()
                        self.pauses.append(time.perf_counter() - t)
                except BaseException as e:
                    if os.path.exists(tmp):  # 切り替わっていない。前のまま続けられる
                        self._discard(token)
                    elif self.manifest is not m:  # 切り替えの途中。ファイルは消さずに止める
                        self._broken = f"Compaction was interrupted. Open the database again: {e!r}"
                    raise
                del old  # 大きな層の解放は、書き込みを止めずに行う
                self._collect()
            self._retry_at = 0
            self.last_compaction = {"written_bytes": info["written"], "worker_seconds": info["seconds"],
                                    "total_seconds": time.perf_counter() - t0}

    def _discard(self, token: str) -> None:
        """使わないことになった整理の結果を消す。"""
        for n in os.listdir(self._dir):
            if token in n:
                remove(self._p(n))

    def _freeze(self) -> Tuple[int, Dict[int, tuple]]:
        """ここまでのログを閉じ、新しいログへ切り替える。整理の対象になる層に印を付ける。"""
        if self._broken is not None:
            raise WriteFailedError(self._broken)
        if self._size > len(fmt.LOG_HEADER):
            n = self._log + 1
            if not self.sync:
                sync_fd(self._fd)
            self._new_log(n)
            point("new_log")
            fd = open_to_write(self._p(log_name(n)))
            os.close(self._fd)
            self._frozen_bytes += self._size
            self._fd, self._log, self._size = fd, n, len(fmt.LOG_HEADER)
            self._durable = self._size
            self._read = self._io.open(self._p(log_name(n)))
        with self._lock:
            marks = {}
            for c in self.state.cols.values():
                if c.layers:
                    # 以後の変更は新しい層に入り、ここまでの層は変わらない
                    if len(c.layers[-1].rows) or c.layers[-1].ix:
                        c.layers[-1].shared = True
                        c.layers = c.layers + (Layer(),)
                    k = len(c.layers) - 1
                else:
                    k = 0
                marks[c.id] = (c.token, k, dict(c.pending))
        return self._log - 1, marks

    def _run_worker(self, args: Dict[str, Any]) -> Dict[str, Any]:
        # 1つの実行ファイルにまとめたアプリでは、sys.executable はアプリ自身なので使えない
        if self.compaction != "thread" and not self._io.coded and sys.executable and not getattr(sys, "frozen", False):
            exe, flags = sys.executable, 0
            if WINDOWS:
                # venv の python.exe は、本物を起動するだけの別のプログラムなので、本物を直接起動する
                exe = getattr(sys, "_base_executable", None) or exe
                flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            try:
                proc = subprocess.Popen([exe, "-I", "-c", _WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                        creationflags=flags)
            except OSError as e:
                logger.warning("A separate process could not start, so a thread is used: %r", e)
            else:
                with self._idle:
                    self._proc = proc
                    if self.closed:
                        proc.kill()
                try:
                    proc.stdin.write(json.dumps({**args, "sys_path": sys.path}) + "\n")
                    proc.stdin.flush()
                    out = proc.stdout.read()  # 標準入力は、本体が生きている印として開いたままにする
                    err = proc.stderr.read()
                    if proc.wait() == 0 and out:
                        return json.loads(out)
                except OSError:  # 途中で止められた
                    err = "broken pipe"
                finally:
                    with self._idle:
                        self._proc = None
                    proc.kill()
                    for p in (proc.stdin, proc.stdout, proc.stderr):
                        try:
                            p.close()
                        except OSError:
                            pass
                    proc.wait()
                if proc.returncode < 0 or self.closed:  # 閉じるとき、またはメモリ不足などで止められた
                    raise DiskDatabaseError(f"The compaction process was stopped ({proc.returncode}).")
                # sys.executable が Python ではない環境など。このプロセスの中でやり直す
                logger.warning("The compaction process ended with %d, so a thread is used: %s",
                               proc.returncode, err[-2000:])
        return compact(**args, io=self._io)

    def _load_bases(self, m: Dict[str, Any]) -> Dict[int, Base]:
        files = self._files(m)
        return {d["id"]: Base(files, d["blocks"], {f: [IndexRun(files, r) for r in rs] for f, rs in d["runs"].items()})
                for d in m["cols"]}

    def _install(self, m: Dict[str, Any], bases: Dict[int, Base], marks: Dict[int, tuple]) -> Dict[str, Col]:
        with self._lock:
            cols = dict(self.state.cols)
            for name, c in cols.items():
                token, k, pending = marks.get(c.id, (None, 0, {}))
                if token is not c.token:  # 整理の間に作られた、または空にされた
                    continue
                c = c.copy()
                c.base = bases[c.id]
                c.layers = c.layers[k:]
                c.pending = {f: t for f, t in c.pending.items() if pending.get(f) is not t}
                c.back = frozenset()  # 整理で使うだけなので、持ち続けない
                cols[name] = c
            old, self.state.cols = self.state.cols, cols
            self.manifest = m
            self._frozen_bytes = 0
        return old

    # ------------------------------------------------------------ 使わないファイルの削除
    def savepoints(self) -> Dict[int, Dict[str, Any]]:
        out = {}
        with self._admin:
            for n in os.listdir(self._dir):
                if n.startswith("savepoint-") and n.endswith(".dts"):
                    m = fmt.decode_manifest(self._io.read_file(self._p(n)))
                    out[m["commit"]] = m
        return dict(sorted(out.items()))

    def _collect(self, limit: float = 0.05) -> List[str]:
        """使わないファイルを消し、消せなかったものを返す（Windows で、他のプログラムが開いているとき）。次の機会に消す。"""
        left: List[str] = []
        if self._broken is not None:
            return left
        sps = list(self.savepoints().values()) + [self.manifest]
        keep = {n for m in sps for n in m["files"].values()}
        first = min(m["log"] for m in sps)
        for n in os.listdir(self._dir):
            old_log = n.startswith("log-") and _NAMES.match(n) and int(n[4:12]) < first
            if n.startswith("data-") and n.replace(".dtt", ".dtc") not in keep or old_log or _TEMP.match(n):
                if not remove(self._p(n), limit):
                    left.append(n)
                self._signs.forget(self._p(n))
        point("collected")
        return left

    def create_savepoint(self) -> int:
        with self._clock:
            self.compact()
            with self._admin:
                return self._pin()

    def _pin(self) -> int:
        """今の MANIFEST を、履歴をたどる起点として残す。"""
        name = savepoint_name(self.manifest["commit"])
        self._io.write_file(self._p(name + ".tmp"), fmt.encode_manifest(self.manifest))
        replace_file(self._p(name + ".tmp"), self._p(name))
        return self.manifest["commit"]

    def purge_history(self, keep_from: Optional[int] = None) -> int:
        """履歴を消し、残っている最も古い確定の番号を返す。"""
        with self._clock:
            if keep_from is None:
                self.compact(full=True)
            with self._admin:
                self.check_open()
                first = self._pin() if keep_from is None else max(
                    (c for c in self.savepoints() if c <= keep_from), default=None)
                if first is None:
                    raise ValueError(f"There is no savepoint at or before {keep_from}.")
                point("purge_pinned")
                for c in self.savepoints():
                    if c < first:
                        if not remove(self._p(savepoint_name(c)), 2.0):
                            raise DiskDatabaseError(f"The history was not purged, because {savepoint_name(c)} is used by "
                                                    "another program.")
                        point("purge_mid")
                sync_dir(self._dir)
                left = self._collect(5.0)
                sync_dir(self._dir)
                if left:
                    raise DiskDatabaseError("The history was purged, but these files are used by another program and still "
                                            f"remain: {', '.join(left)}. They will be deleted by the next compaction, or "
                                            "when the database is opened again.")
                return first

    # ------------------------------------------------------------ 履歴
    def _position(self) -> Tuple[int, int, int]:
        with self._wlock:
            self.check_open()
            return self._log, self._size, self.state.commit_id

    def _log_files(self, first: int, last: int, size: int) -> List[Tuple[ReadFile, int]]:
        out = []
        for n in range(first, last + 1):
            f = self._io.open(self._p(log_name(n)), size if n == last else None)
            out.append((f, size if n == last else f.length()))
        return out

    def commits(self) -> Iterator[Tuple[Dict[str, Any], List[Tuple[list, ReadFile, int]]]]:
        """残っている確定を古い順に返す。[(操作, ファイル, 要素の位置)] は、要素の中身を読むために使う。"""
        with self._admin:
            last, size, _ = self._position()
            sps = self.savepoints()
            if not sps:
                raise CorruptedError("Savepoint is missing.")
            m = next(iter(sps.values()))
            logs = self._log_files(m["log"], last, size)
        return self._commits(m["commit"], logs)

    def history_files(self) -> Tuple[List[Tuple[Dict[str, Any], Files]], List[Tuple[int, ReadFile, int]], int]:
        """
        履歴を調べるための、([(復元の起点か今の MANIFEST, そのファイル)], [(ログの番号, ファイル, 大きさ)], 最後の確定)。
        全て開いてあるので、後で履歴が削除されても最後まで読める。
        """
        with self._admin:
            last, size, latest = self._position()
            ms = [*self.savepoints().values()]
            if not ms:
                raise CorruptedError("Savepoint is missing.")
            if ms[-1]["commit"] < self.manifest["commit"]:
                ms.append(self.manifest)
            opened: Dict[str, ReadFile] = dict(self.state_files())
            bases = []
            for m in ms:
                files = {}
                for k, name in m["files"].items():
                    p = self._p(name)
                    if p not in opened:
                        opened[p] = self._io.open(p)
                    files[int(k)] = opened[p]
                bases.append((m, Files(files, Cache(2000), Cache(1))))
            first = ms[0]["log"]
            logs = [(first + i, f, n) for i, (f, n) in enumerate(self._log_files(first, last, size))]
        return bases, logs, latest

    def log_index(self, n: int, f: ReadFile, size: int) -> LogIndex:
        """ログの目次。書き終えたログのものはファイルから読み、無ければログから作る。"""
        def make():
            p = self._p(index_name(n))
            x = LogIndex.load(p, size, self._io)
            if x is None:
                x = LogIndex().extend(f, size).snapshot()
            return x

        if n < self._log:
            return self._logs.get((n, size), make)
        with self._ilock:
            if self._tail[0] != n or self._tail[1].pos > size:
                self._tail = (n, LogIndex())
            return self._tail[1].extend(f, size).snapshot()

    @staticmethod
    def _commits(done: int, logs):
        parts: list = []
        for f, size in logs:
            r = fmt.LogReader(f, size)
            while r.pos < size:
                fr = r.frame_at(r.pos)
                if fr is None:
                    raise CorruptedError(f"{os.path.basename(f.path)} is damaged at {r.pos}.")
                r.pos, kind, meta, at = fr
                if meta["id"] <= done:
                    continue
                if meta["id"] != done + 1:
                    raise CorruptedError(f"Commit {done + 1} is missing.")
                for op in meta["ops"]:
                    parts.append((op, f, at))
                    if op[0] in fmt.ROW_OPS:
                        at += sum(op[3])
                if kind == fmt.COMMIT:
                    yield meta, parts
                    done, parts = done + 1, []

    # ------------------------------------------------------------ 複製
    def copy_to(self, dest: str, commit: Optional[int] = None, time_: Optional[str] = None, history: bool = True) -> int:
        """
        別のフォルダに、開ける状態の複製を作る。書き込みは止めない。
        commit か time_ を指定すると、その時点の内容になる。
        """
        dest = long_path(os.path.abspath(dest))
        if os.path.exists(dest) and os.listdir(dest):
            raise FileExistsError(f"The directory is not empty: {dest}")
        with self._admin:  # コピーの間、ファイルの切り替えと削除を待たせる
            last, size, latest = self._position()
            try:
                sps = self.savepoints()
            except (CorruptedError, DecodeError, OSError) as e:
                bad.append(str(e))
                return bad
            if not sps:
                bad.append("Savepoint is missing.")
                return bad
            if commit is None and time_ is None:
                commit, stop = latest, None
            else:
                commit, last, stop = self._find(commit, time_, sps, last, size, latest)
            start = self.manifest if self.manifest["commit"] <= commit else sps[max(c for c in sps if c <= commit)]
            keep = {c: m for c, m in sps.items() if c <= commit} if history else {start["commit"]: start}
            os.makedirs(dest, exist_ok=True)
            for name in sorted({n for m in [start, *keep.values()] for n in m["files"].values()}):
                self._copy(name, dest)
            first = min(m["log"] for m in [start, *keep.values()])
            for n in range(first, max(last, start["log"]) + 1):
                if n > last:  # 起点の後に確定が無い
                    self._io.write_file(os.path.join(dest, log_name(n)), fmt.LOG_HEADER)
                else:
                    self._copy(log_name(n), dest, (size if stop is None else stop) if n == last else None)
                    if n < last and os.path.exists(self._p(index_name(n))):
                        self._copy(index_name(n), dest)
            for c, m in keep.items():
                self._io.write_file(os.path.join(dest, savepoint_name(c)), fmt.encode_manifest(m))
            self._io.write_file(os.path.join(dest, "MANIFEST.0.tmp"), fmt.encode_manifest(start))
            sync_dir(dest)
            replace_file(os.path.join(dest, "MANIFEST.0.tmp"), os.path.join(dest, "MANIFEST"))
            sync_dir(os.path.dirname(dest))
        return commit

    def _copy(self, name: str, dest: str, size: Optional[int] = None) -> None:
        if size is not None:
            size = self._io.open(self._p(name), size).physical(size)
        with open(self._p(name), "rb") as a, open(os.path.join(dest, name), "wb") as b:
            if size is None:
                shutil.copyfileobj(a, b, 1 << 20)
            else:
                while size:
                    data = a.read(min(size, 1 << 20))
                    b.write(data)
                    size -= len(data)
            b.flush()
            sync_fd(b.fileno(), whole=True)

    def _find(self, commit, time_, sps, last: int, size: int, latest: int) -> Tuple[int, int, int]:
        """指定された時点の (確定の番号, ログの番号, その確定が終わる位置) を探す。"""
        if not sps:
            raise CorruptedError("Savepoint is missing.")
        oldest = min(sps)
        if commit is not None and not oldest <= commit <= latest:
            raise ValueError(f"commit_id must be between {oldest} and {latest}.")
        if time_ is not None and time_ < sps[oldest]["at"]:
            raise ValueError(f"The history before {sps[oldest]['at']} is not available.")
        best = max((m for c, m in sps.items() if (c <= commit if commit is not None else m["at"] <= time_)),
                   key=lambda m: m["commit"])
        found = (best["commit"], best["log"], len(fmt.LOG_HEADER))
        for i, (f, n) in enumerate(self._log_files(best["log"], last, size)):
            r = fmt.LogReader(f, n)
            while r.pos < n:
                fr = r.frame_at(r.pos)
                if fr is None:
                    raise CorruptedError(f"{os.path.basename(f.path)} is damaged at {r.pos}.")
                r.pos, kind, meta, _ = fr
                if kind != fmt.COMMIT:
                    continue
                if meta["id"] > commit if commit is not None else meta["at"] > time_:
                    return found
                found = (meta["id"], best["log"] + i, r.pos)
        return found

    # ------------------------------------------------------------ 確認
    def verify(self) -> List[str]:
        """全てのファイルの CRC と、履歴の連続を確かめる。問題の一覧を返す（空なら正常）。"""
        bad: List[str] = []
        with self._admin:
            last, size, _ = self._position()
            try:
                sps = self.savepoints()
            except (CorruptedError, DecodeError, OSError) as e:
                bad.append(str(e))
                return bad
            if not sps:
                bad.append("Savepoint is missing.")
                return bad
            seen = set()
            for m in [*sps.values(), self.manifest]:
                for ref in _all_refs(m):
                    name = m["files"][str(ref[0])]
                    if (name, ref[1]) in seen:
                        continue
                    seen.add((name, ref[1]))
                    try:
                        f = self.state_files().get(self._p(name)) or self._io.open(self._p(name))
                        b = f.read(ref[1], ref[2])
                    except (CorruptedError, DecodeError, OSError) as e:
                        bad.append(f"{name}: {e}")
                        continue
                    if len(b) != ref[2] or fmt.zlib.crc32(b) != ref[3]:
                        bad.append(f"{name}: damaged at {ref[1]}")
            try:
                first = next(iter(sps.values()))["log"]
                for n, (f, length) in enumerate(self._log_files(first, last, size), first):
                    if not fmt.LogReader(f, length).header_ok():
                        bad.append(f"{log_name(n)} is damaged at 0.")
                for _ in self.commits():
                    pass
            except (CorruptedError, DecodeError, OSError) as e:
                bad.append(str(e))
        return bad

    def stats(self) -> Dict[str, Any]:
        with self._admin:
            sizes = {}
            for n in os.listdir(self._dir):
                try:
                    sizes[n] = os.path.getsize(self._p(n))
                except (FileNotFoundError, PermissionError):  # 整理用のプロセスの一時ファイルや、消している途中のファイル
                    pass
            m = self.manifest
            live = sum(live_bytes(m).values())
            current = set(m["files"].values())
            data = sum(v for n, v in sizes.items() if n in current)
            active = sum(v for n, v in sizes.items()
                         if len(n) == 16 and n.startswith("log-") and n.endswith(".dtl") and n[4:12].isdigit()
                         and int(n[4:12]) >= m["log"])
            total = sum(sizes.values())
            return {"commit_id": self.state.commit_id, "total_bytes": total, "data_bytes": data, "live_bytes": live,
                    "log_bytes": active, "history_bytes": total - data - active,
                    "compaction_running": self._running, "last_compaction": dict(self.last_compaction),
                    "max_pause_seconds": max(self.pauses, default=0.0), "dropped_bytes": self.dropped_bytes}


def _all_refs(m: Dict[str, Any]) -> Iterator[list]:
    for c in m["cols"]:
        for ref in c["blocks"]:
            yield ref
            yield from ref[7]
        for runs in c["runs"].values():
            for r in runs:
                yield from r["blocks"]
