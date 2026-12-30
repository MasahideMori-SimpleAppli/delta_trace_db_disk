/// 整理。MANIFEST より後のログの変更を、新しい塊にまとめる。
///
/// 既存のファイルは変更しない。結果は、新しいデータファイルと、新しい MANIFEST の候補になる。
/// 本体は候補の名前を変えるだけで切り替えられるので、別の isolate で時間をかけて実行できる。
library;

import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'coded.dart';
import 'crc32.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'log_index.dart';
import 'sizes.dart';
import 'state.dart';

const int _rewriteRatio = 4; // パッチの変更が、塊の件数の 1/4 を超えたら塊を作り直す
const int _oldLogs = 256 << 20; // 1回の整理で目次を作る、古いログの大きさ

/// 整理に渡す値。
class CompactArgs {
  final String path;
  final int lastLog;
  final String token;
  final bool full;

  final Io io;

  CompactArgs(this.path, this.lastLog, this.token, this.full, this.io);
}

/// 整理の結果。
class CompactResult {
  final String manifest;
  final int written;
  final double seconds;

  CompactResult(this.manifest, this.written, this.seconds);
}

/// 新しいデータファイル。
class _Writer {
  final int id;
  final String path;
  final RandomAccessFile _f;
  final BytesBuilder _buf = BytesBuilder(copy: false);
  final Packer? _packer;
  int pos = 0;

  _Writer(this.id, this.path, Io io)
    : _packer = io.packer(),
      _f = retry(() => File(path).openSync(mode: FileMode.write));

  /// [ファイル, 位置, 大きさ, CRC]
  List<dynamic> add(Uint8List b) {
    _buf.add(b);
    pos += b.length;
    if (_buf.length > 1 << 20) flush();
    return [id, pos - b.length, b.length, crc32(b)];
  }

  /// たまったものを書く。[last] でなければ、区切りに満たない分は残ることがある。
  void flush({bool last = false}) {
    final b = _buf.takeBytes();
    _f.writeFromSync(_packer == null ? b : _packer.add(b, last: last));
  }

  void sync() {
    flush(last: true);
    flushFile(_f);
  }

  void close() => _f.closeSync();
}

/// 要素を受け取り、件数と大きさの上限で区切って塊にする。
class _BlockBuilder {
  final _Writer out;
  final List<List<dynamic>> blocks;
  List<Row> rows = [];
  int size = 0;

  _BlockBuilder(this.out, this.blocks);

  void add(int seq, Item item, int n) {
    if (rows.isNotEmpty && size + n > blockBytes) flush();
    rows.add(Row(seq, item));
    size += n;
    if (rows.length >= blockRows) flush();
  }

  void flush() {
    if (rows.isEmpty) return;
    blocks.add([
      ...out.add(encodeBlock(rows)),
      rows.first.seq,
      rows.last.seq,
      rows.length,
      <dynamic>[],
    ]);
    rows = [];
    size = 0;
  }
}

/// 整理を1回行う。[run] は少しずつ進むので、途中でやめられる。やめても終わっても [close] を呼ぶ。
class Compactor {
  final CompactArgs args;
  late final _Writer _out;
  _Writer? _tmp;
  final Map<int, ReadFile> _open = {};
  final List<ReadFile> _others = []; // 途中でやめたときにも閉じる
  late final Files _files = Files(_open, Cache(64), Cache(64));
  late final Set<int> _sparse;
  CompactResult? result;

  Compactor(this.args);

  String _p(String name) => join(args.path, name);

  Iterable<void> run() sync* {
    final Stopwatch time = Stopwatch()..start();
    final Map<String, dynamic> m = decodeManifest(args.io.read(_p("MANIFEST")));
    final Map<int, String> names = {
      for (final e in (m["files"] as Map<String, dynamic>).entries)
        int.parse(e.key): e.value,
    };
    final int id = m["next_file"];
    names.forEach((i, n) => _open[i] = args.io.open(_p(n)));
    names[id] = "data-${id.toString().padLeft(8, "0")}-${args.token}.dtc";
    _out = _Writer(id, _p(names[id]!), args.io);
    final state = DbState()..load(m, _files);
    for (int n = m["log"]; n <= args.lastLog; n++) {
      final f = args.io.open(_p(logName(n)));
      _others.add(f);
      final int size = f.length;
      final index = LogIndex();
      final (_, complete) = state.replayLog(f, size, each: index.add);
      if (!complete) throw CorruptedException("${logName(n)} is damaged.");
      makeIndex(args.path, n, index, size, args.io);
      yield null;
    }
    yield* _indexOldLogs(m["log"]);
    // 半分以上が使われていないファイルからは、残りを新しいファイルへ移す
    _sparse = {
      for (final e in liveBytes(m).entries)
        if (e.value * 2 < _open[e.key]!.length) e.key,
    };
    final List<dynamic> cols = [];
    for (final c in state.cols.values) {
      final List<List<dynamic>> blocks = [];
      yield* _compactRows(c, blocks);
      final Map<String, dynamic> runs = {};
      for (final f in c.indexes) {
        final List<dynamic> refs = runs[f] = <dynamic>[];
        yield* _compactIndex(c, f, refs);
      }
      cols.add({
        "id": c.id,
        "name": c.name,
        "serial": c.serial,
        "next": c.next,
        "length": c.length,
        "indexes": c.indexes,
        "blocks": blocks,
        "runs": runs,
      });
      point("compact_mid");
    }
    _out
      ..sync()
      ..close();
    _closed = true;
    point("compact_data");
    final Map<String, dynamic> now = {
      "format": state.format,
      "id": m["id"],
      "commit": state.commitId,
      "at": state.at,
      "log": args.lastLog + 1,
      "next_cid": state.nextCid,
      "next_file": id + 1,
      "indexes": state.indexes,
      "files": <String, dynamic>{},
      "cols": cols,
    };
    final List<int> used = liveBytes(now).keys.toList()..sort();
    now["files"] = <String, dynamic>{for (final i in used) "$i": names[i]};
    if (!used.contains(id)) remove(_out.path);
    final String name = "MANIFEST.${args.token}.tmp";
    args.io.write(_p(name), encodeManifest(now));
    syncDir(args.path);
    point("compact_manifest");
    result = CompactResult(name, _out.pos, time.elapsedMicroseconds / 1e6);
  }

  bool _closed = false;

  /// 開いたファイルを閉じる。途中でやめたときは、書きかけのファイルも消す。
  void close() {
    for (final f in [..._open.values, ..._others]) {
      f.close();
    }
    try {
      if (!_closed) _out.close();
    } on Error {
      // まだ開いていない
    } on FileSystemException {
      // 失敗した書き込みの後始末
    }
    final tmp = _tmp;
    if (tmp != null) {
      try {
        tmp.close();
      } on FileSystemException {
        // もう閉じている
      }
    }
    if (result != null) return;
    for (final n in namesIn(args.path)) {
      if (n.contains(args.token)) remove(_p(n));
    }
  }

  /// 0.4.0 までの版が残したログの目次を作る。1回の整理が長くならないよう、新しいものから少しずつ。
  Iterable<void> _indexOldLogs(int first) sync* {
    int left = _oldLogs;
    final Set<String> names = {...namesIn(args.path)};
    final logs = [
      for (final n in names)
        if (n.length == 16 &&
            n.startsWith("log-") &&
            n.endsWith(".dtl") &&
            int.tryParse(n.substring(4, 12)) != null)
          int.parse(n.substring(4, 12)),
    ]..sort((a, b) => b.compareTo(a));
    for (final n in logs) {
      if (n >= first || names.contains(indexName(n))) continue;
      final f = args.io.open(_p(logName(n)));
      _others.add(f);
      try {
        final int size = f.length;
        left -= size;
        if (left < 0 && left + size < _oldLogs) return;
        makeIndex(args.path, n, LogIndex()..extend(f, size), size, args.io);
      } finally {
        f.close();
      }
      yield null;
    }
  }

  List<dynamic> _move(List<dynamic> b) {
    if (b.length == 8 && (b[7] as List).isNotEmpty) {
      b = [
        ...b.take(7),
        [for (final p in b[7]) _move(p)],
      ];
    }
    if (!_sparse.contains(b[0])) return b;
    return [..._out.add(_open[b[0]]!.read(b[1], b[2])), ...b.skip(4)];
  }

  // ------------------------------------------------------------ 要素
  Iterable<void> _compactRows(Col c, List<List<dynamic>> blocks) sync* {
    final Map<int, Object?> rows = mergedRows(c.layers);
    final List<int> keys = rows.keys.toList()..sort();
    final List<List<dynamic>> old = c.base.blocks;
    if (keys.isEmpty && !args.full) {
      for (final ref in old) {
        blocks.add(_move(ref));
      }
      return;
    }
    final build = _BlockBuilder(_out, blocks);
    int k = 0;
    for (int i = 0; i < old.length; i++) {
      List<dynamic> ref = old[i];
      final int count = ref[6], size = ref[2];
      final int e = lowerBound(keys, (ref[5] as int) + 1, k);
      final int changes = e - k;
      // 小さな末尾の塊は、続きの要素と合わせて作り直す
      final bool last = i == old.length - 1;
      final bool tail =
          last &&
              e < keys.length &&
              count < blockRows ~/ 2 &&
              size < blockBytes ~/ 2 ||
          // 削除で小さくなった塊が並んでいたら、1つにまとめる
          _small(ref) && (build.rows.isNotEmpty || !last && _small(old[i + 1]));
      final int total = changes + sum([for (final p in ref[7]) p[4]]);
      // 塊から消えた要素が戻るときは、パッチでは表せないので作り直す
      final bool again =
          c.back.isNotEmpty && keys.getRange(k, e).any(c.back.contains);
      if (args.full || tail || again || total * _rewriteRatio > count) {
        final int each = size ~/ math.max(count, 1);
        final Map<int, Object?> hit = {
          for (int j = k; j < e; j++) keys[j]: rows[keys[j]],
        };
        for (final r in overlay(patched(c.base.files!, ref), hit)) {
          final Object? v = hit[r.seq];
          build.add(r.seq, r.item, v == null ? each : rowSize(v));
        }
      } else {
        build.flush();
        if (changes > 0) {
          ref = [
            ...ref.take(7),
            _addPatch(c.base.files!, ref[7], {
              for (int j = k; j < e; j++) keys[j]: rows[keys[j]],
            }),
          ];
        }
        blocks.add(_move(ref));
      }
      k = e;
      yield null;
    }
    for (; k < keys.length; k++) {
      final Object? v = rows[keys[k]];
      if (v != null) build.add(keys[k], loadRow(v), rowSize(v));
      if (k % 1000 == 999) yield null;
    }
    build.flush();
  }

  static bool _small(List<dynamic> ref) =>
      (ref[6] as int) < blockRows ~/ 4 && (ref[2] as int) < blockBytes ~/ 4;

  /// 変更だけの小さな塊を重ねる。大きさの近いものはまとめ、読むときの枚数を抑える。
  List<dynamic> _addPatch(
    Files files,
    List<dynamic> old,
    Map<int, Object?> changes,
  ) {
    final List<dynamic> patches = [...old];
    final Map<int, Item> put = {};
    final Set<int> gone = {};
    changes.forEach((s, v) {
      if (v == null) {
        gone.add(s);
      } else {
        put[s] = loadRow(v);
      }
    });
    int n = changes.length;
    while (patches.isNotEmpty &&
        ((patches.last[4] as int) <= 2 * n || patches.length >= maxPatches)) {
      final Block b = files.block(patches.removeLast());
      final List<Item> ds = b.dicts();
      for (int i = 0; i < b.n; i++) {
        final int s = b.seqs[i];
        if (!gone.contains(s)) put.putIfAbsent(s, () => ds[i]);
      }
      gone.addAll(b.deleted.where((s) => !put.containsKey(s)));
      n = put.length + gone.length;
    }
    final rows = [for (final s in put.keys.toList()..sort()) Row(s, put[s]!)];
    return [
      ...patches,
      [..._out.add(encodeBlock(rows, gone.toList()..sort())), n],
    ];
  }

  // ------------------------------------------------------------ 索引
  Iterable<void> _compactIndex(Col c, String field, List<dynamic> refs) sync* {
    final List<IndexRun> old = [...?c.base.runs[field]];
    final List<IndexEntry> fresh = [];
    for (final l in c.layers) {
      l.ix[field]?.forEach((k, seqs) {
        for (final s in seqs) {
          fresh.add(IndexEntry(k, s));
        }
      });
    }
    final int total = fresh.length + sum([for (final r in old) r.n]);
    // 古い項目が増えすぎたら作り直す。履歴を消すときも、古い値を残さないよう作り直す
    if (args.full ||
        c.pending.containsKey(field) ||
        total > 1.5 * c.length + 1000) {
      yield* _rebuildIndex(c, field, refs);
      return;
    }
    if (fresh.isEmpty) {
      for (final r in old) {
        refs.add({
          ...r.ref,
          "blocks": [for (final b in r.blocks) _move(b)],
        });
      }
      return;
    }
    // 大きさの近い索引はまとめ、検索で見る本数を抑える
    int size = fresh.length;
    final List<Iterable<IndexEntry>> merge = [];
    while (old.isNotEmpty &&
        (old.last.n <= 2 * size || old.length >= maxRuns)) {
      final IndexRun r = old.removeLast();
      merge.add(r.entries());
      size += r.n;
    }
    fresh.sort(IndexEntry.compare);
    final Map<String, dynamic> run = {};
    yield* _writeRun(_out, _merge([fresh, ...merge]), run);
    for (final r in old) {
      refs.add({
        ...r.ref,
        "blocks": [for (final b in r.blocks) _move(b)],
      });
    }
    refs.add(run);
  }

  /// 今の中身から索引を作り直す。大きなコレクションでも、並べ替えは区切って行う。
  Iterable<void> _rebuildIndex(Col c, String field, List<dynamic> refs) sync* {
    final List<Map<String, dynamic>> runs = [];
    List<IndexEntry> buf = [];
    Iterable<void> flush() sync* {
      buf.sort(IndexEntry.compare);
      final t = _tmp ??= _Writer(-1, "${_out.path}.tmp", args.io);
      final Map<String, dynamic> run = {};
      yield* _writeRun(t, buf, run);
      runs.add(run);
      buf = [];
    }

    for (final chunk in scan(c, fields: {topOf(field)})) {
      for (int i = 0; i < chunk.length; i++) {
        final Object? k = indexKey(nested(chunk.items[i], field));
        if (!identical(k, noKey)) buf.add(IndexEntry(k, chunk.seqs[i]));
      }
      if (buf.length >= sortRows) yield* flush();
      yield null;
    }
    if (runs.isEmpty) {
      // 1度に並べ替えられる大きさ
      if (buf.isEmpty) return;
      buf.sort(IndexEntry.compare);
      final Map<String, dynamic> run = {};
      yield* _writeRun(_out, buf, run);
      refs.add(run);
      return;
    }
    if (buf.isNotEmpty) yield* flush();
    final _Writer t = _tmp!
      ..flush(last: true)
      ..close();
    _tmp = null;
    final f = args.io.open(t.path);
    _others.add(f);
    try {
      final Map<String, dynamic> run = {};
      yield* _writeRun(
        _out,
        _merge([
          for (final r in runs) IndexRun({-1: f}, r).entries(),
        ]),
        run,
      );
      refs.add(run);
    } finally {
      f.close(); // Windows では、開いている間は消せない
    }
    remove(t.path);
  }

  Iterable<void> _writeRun(
    _Writer out,
    Iterable<IndexEntry> entries,
    Map<String, dynamic> ref,
  ) sync* {
    final List<dynamic> heads = [], blocks = [];
    int n = 0;
    List<IndexEntry> buf = [];
    void flush() {
      heads.add(indexHead(buf.first.key));
      blocks.add(out.add(encodeIndexBlock(buf)));
      n += buf.length;
      buf = [];
    }

    IndexEntry? last;
    for (final e in entries) {
      if (last != null && IndexEntry.compare(e, last) == 0) continue;
      buf.add(last = e);
      if (buf.length >= indexRows) {
        flush();
        yield null;
      }
    }
    if (buf.isNotEmpty) flush();
    ref["n"] = n;
    ref["heads"] = heads;
    ref["blocks"] = blocks;
  }

  /// 並べ替え済みの列を、1つにまとめる。列の数は少ない。
  static Iterable<IndexEntry> _merge(List<Iterable<IndexEntry>> runs) sync* {
    final List<Iterator<IndexEntry>> its = [
      for (final r in runs)
        if (r.iterator case final it when it.moveNext()) it,
    ];
    while (its.isNotEmpty) {
      int best = 0;
      for (int i = 1; i < its.length; i++) {
        if (IndexEntry.compare(its[i].current, its[best].current) < 0) best = i;
      }
      yield its[best].current;
      if (!its[best].moveNext()) its.removeAt(best);
    }
  }
}

/// MANIFEST が使っている、ファイルごとの大きさ。
Map<int, int> liveBytes(Map<String, dynamic> m) {
  final Map<int, int> use = {};
  for (final b in allRefs(m)) {
    use.update(b[0], (n) => n + (b[2] as int), ifAbsent: () => b[2]);
  }
  return use;
}

/// MANIFEST が指す、全ての塊。
Iterable<List<dynamic>> allRefs(Map<String, dynamic> m) sync* {
  for (final c in m["cols"]) {
    for (final List<dynamic> ref in c["blocks"]) {
      yield ref;
      yield* (ref[7] as List).cast();
    }
    for (final runs in (c["runs"] as Map<String, dynamic>).values) {
      for (final r in runs) {
        yield* (r["blocks"] as List).cast();
      }
    }
  }
}
