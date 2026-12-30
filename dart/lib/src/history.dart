// ignore_for_file: library_private_types_in_public_api
/// 履歴を調べることと、1回の確定だけを元に戻すこと。
///
/// 履歴は、ログに残っている確定の情報（クエリと Cause）と、変更した要素の番号から読み取る。
/// どの確定がどの要素を変えたかは、ログの目次（log_index.dart）で調べ、関係のある確定だけを読む。
/// コレクション全体を変えた確定の取り消しのように、ある時点の全ての要素が要るときだけ、近い起点から
/// ログを適用し直す。
library;

import 'dart:convert';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:collection/collection.dart' hide lowerBound;
import 'package:delta_trace_db/delta_trace_db.dart';

import 'engine.dart';
import 'errors.dart';
import 'files.dart';
import 'format.dart';
import 'log_index.dart';
import 'queries.dart';
import 'query_run.dart';
import 'sizes.dart';
import 'state.dart';
import 'text.dart';
import 'update.dart';

const int _maxConflicts = 10; // 結果に入れる、重なった変更の数

/// コレクション全体の形や中身を変えるもの。後に他の変更があると、要素ごとには元に戻せない
const Set<String> _whole = {
  "clear",
  "clearAdd",
  "clearAddCsv",
  "removeCollection",
  "renameField",
  "conformToTemplate",
  "merge",
  "copyCollection",
  "import_dict",
  "collection_from_dict",
};

/// 要素を置き換えるもの。0.3.0 までは、連続する要素の置き換えを、追加と同じ形で書くことがあった
const Set<String> _replace = {"renameField", "conformToTemplate", "mask"};

/// 前の中身が、まだ分からない
const Item _unknown = {"": null};

/// 確定の中の、1つのフレーム。最後が DTCM
class _Part {
  final Frame fr;
  final ReadFile f;

  _Part(this.fr, this.f);
}

final Uint8List _idKey = ascii.encode('{"id":');
final Uint8List _atKey = ascii.encode('"at":"');

/// JSON の全体を読まずに、確定の番号を得る。
int _idOf(Frame fr) {
  final b = fr.raw;
  if (b.length >= 6 && indexOf(Uint8List.sublistView(b, 0, 6), _idKey) == 0) {
    int n = 0, i = 6;
    for (; i < b.length && b[i] >= 0x30 && b[i] <= 0x39; i++) {
      n = n * 10 + b[i] - 0x30;
    }
    if (i > 6 && i < b.length && b[i] == 0x2C) return n;
  }
  return fr.meta["id"];
}

String _atOf(Frame fr) {
  final int at = indexOf(fr.raw, _atKey);
  if (at >= 0) {
    final int i = at + _atKey.length;
    final int end = fr.raw.indexOf(0x22, i);
    if (end >= 0) return ascii.decode(Uint8List.sublistView(fr.raw, i, end));
  }
  return fr.meta["at"];
}

/// 1本のログの中の、[done] より後の確定を順に返す。
Iterable<(int, List<_Part>)> _commits(ReadFile f, int size, int done) sync* {
  final r = LogReader(f, size);
  List<_Part> parts = [];
  while (r.pos < size) {
    final Frame? fr = r.next();
    if (fr == null) {
      throw CorruptedException("${f.path} is damaged at ${r.pos}.");
    }
    final int n = _idOf(fr);
    if (n <= done) continue;
    parts.add(_Part(fr, f));
    if (fr.isCommit) {
      yield (n, parts);
      parts = [];
    }
  }
}

/// 1つの操作と、その要素の位置。
class OpAt {
  final int query; // 何番目のクエリか
  final List<dynamic> op;
  final ReadFile f;
  final int at;

  OpAt(this.query, this.op, this.f, this.at);
}

/// 1回の確定の情報を、読みやすい形にしたもの。
class Info {
  final int id;
  final Map<String, dynamic> meta;
  final List<_Part> _parts;
  late final List<Map<String, dynamic>> queries = _queries();

  Info(this.id, this._parts) : meta = _parts.last.fr.meta;

  List<Map<String, dynamic>> _queries() {
    final q = meta["q"];
    if (q == null) return const [];
    return q["queries"] == null ? [q] : (q["queries"] as List).cast();
  }

  String get at => meta["at"];
  String get kind => meta["kind"] ?? "query";
  int? get undoOf => meta["undo"];

  late final List<OpAt> ops = () {
    final List<OpAt> out = [];
    int k = 0;
    for (final p in _parts) {
      int at = p.fr.at;
      for (final List<dynamic> op in p.fr.ops) {
        if (op[0] == "q") k = op[1];
        out.add(OpAt(k, op, p.f, at));
        if (rowOps.contains(op[0])) at += sum(op[3]);
      }
    }
    return out;
  }();

  late final List<String> names = {for (final o in ops) ?opName(o.op)}.toList();

  String _type(int k) => k < queries.length ? queries[k]["type"] : kind;

  /// 要素を書く操作が、追加かどうか。
  bool adds(OpAt o) =>
      o.op[0] == "back" ||
      o.op[0] == "put" &&
          o.op[2] is int &&
          !(o.query < queries.length && _replace.contains(_type(o.query)));

  List<Map<String, dynamic>> causes([String? target]) {
    if (target != null && meta["q"] is Map && meta["q"]["queries"] != null) {
      return [
        for (final q in queries)
          if (q["target"] == target && q["cause"] != null) q["cause"],
      ];
    }
    return [?meta["cause"], for (final q in queries) ?q["cause"]];
  }

  /// コレクションを丸ごと変えたか。
  bool whole(String name) => ops.any(
    (o) =>
        opName(o.op) == name &&
        (_whole.contains(_type(o.query)) ||
            o.op[0] == "drop" ||
            o.op[0] == "new" && kind == "undo"),
  );

  /// 確定が書いた、または消した要素の番号。
  Set<int> seqs(String name) => {
    for (final o in ops)
      if (opName(o.op) == name &&
          (rowOps.contains(o.op[0]) || o.op[0] == "del"))
        ...opSeqs(o.op),
  };

  List<Map<String, dynamic>> operations() {
    final Map<(int, String), Map<String, dynamic>> out = {};
    for (final o in ops) {
      final String? name = opName(o.op);
      if (name == null) continue;
      final d = out[(o.query, name)] ??= {
        "type": _type(o.query),
        "target": name,
        "added": 0,
        "updated": 0,
        "deleted": 0,
      };
      final String t = o.op[0];
      if (rowOps.contains(t)) {
        d[adds(o) ? "added" : "updated"] += (o.op[3] as List).length;
      } else if (t == "del" && d["deleted"] != null) {
        d["deleted"] += (o.op[2] as List).length;
      } else if (t == "clear" || t == "drop") {
        d["deleted"] = null; // 件数はログに無い
      } else if (t == "copy") {
        d["copyOf"] = o.op[1];
      }
    }
    return out.values.toList();
  }

  Map<String, dynamic> entry([String? target]) {
    final List<Map<String, dynamic>> qs = [
      for (final q in queries)
        {...q}
          ..remove("addData")
          ..removeWhere((k, _) => k == "cause" && queries.length == 1),
    ];
    return {
      "commitId": id,
      "time": at,
      "kind": kind,
      "operations": operations(),
      "cause": causes(target).firstOrNull,
      if (undoOf != null) "undoOf": undoOf,
      if (qs.isNotEmpty)
        "query": qs.length == 1 && meta["q"]["queries"] == null
            ? qs[0]
            : {"className": TransactionQuery.className, "queries": qs},
    };
  }
}

/// {取り消された確定: それを取り消した確定}。[marks] は (取り消しの確定, 対象, 一部だけか)。
/// 取り消しが取り消されていれば、元の確定は生きている。
Map<int, int> _undone(List<List<dynamic>> marks) {
  final Map<int, int> out = {};
  final sorted = [...marks]
    ..sort((a, b) => (b[0] as int).compareTo(a[0] as int));
  for (final m in sorted) {
    if (!out.containsKey(m[0]) && m[2] != true) out[m[1]] = m[0];
  }
  return out;
}

/// 目次だけでは、過去の中身が分からない。
class _Slow implements Exception {}

/// copyCollection の元のコレクションも調べる必要がある。
class _More implements Exception {
  final String name;

  _More(this.name);
}

class _Log {
  final int first; // 最初の確定
  final int n; // ログの番号
  final ReadFile f;
  final int size;

  _Log(this.first, this.n, this.f, this.size);
}

/// 残っている履歴。使い終えたら [close] を呼ぶ（Windows では、開いている間はファイルを消せない）。
class Past {
  final Engine engine;
  final List<ReadFile> _opened = [];
  final List<(Map<String, dynamic>, Files)> bases = [];
  final List<_Log> logs = []; // 確定の無いログは除く
  late final int latest;

  Past(this.engine) {
    final Position p = engine.position;
    latest = p.commit;
    try {
      final List<Map<String, dynamic>> ms = [...engine.savepoints().values];
      if (ms.isEmpty) throw CorruptedException("Savepoint is missing.");
      if ((ms.last["commit"] as int) < (p.manifest["commit"] as int)) {
        ms.add(p.manifest);
      }
      final Map<String, ReadFile> files = {};
      ReadFile open(String name, ReadFile? now) =>
          files[name] ??= now ?? _own(engine.io.open(join(engine.path, name)));
      for (final m in ms) {
        bases.add((
          m,
          Files(
            {
              for (final e in (m["files"] as Map<String, dynamic>).entries)
                int.parse(e.key): open(e.value, engine.openData(e.value)),
            },
            Cache(2000),
            Cache(1),
          ),
        ));
      }
      for (int n = ms.first["log"]; n <= p.log; n++) {
        final f = open(logName(n), engine.openLog(n));
        final int size = n == p.log ? p.size : f.length;
        if (size <= logHeader.length) continue;
        final int? first = _first(f, size);
        if (first != null) {
          logs.add(_Log(first, n, f, size));
        }
      }
    } catch (_) {
      close();
      rethrow;
    }
  }

  ReadFile _own(ReadFile f) {
    _opened.add(f);
    return f;
  }

  void close() {
    for (final f in _opened) {
      f.close();
    }
  }

  int get oldest => bases.first.$1["commit"];

  static int? _first(ReadFile f, int size) {
    final int start = logHeader.length + frameSize + 4;
    if (size <= start) return null;
    final b = f.read(start, math.min(40, size - start));
    if (b.isEmpty) return null;
    try {
      return _idOf(Frame(0, 0, b, 0));
    } catch (_) {
      throw CorruptedException("${f.path} is damaged.");
    }
  }

  LogIndex index(int i) => engine.logIndex(logs[i].n, logs[i].f, logs[i].size);

  /// 確定があるログが、何番目か。
  int at(int commit) =>
      math.max(lowerBound([for (final l in logs) l.first], commit + 1) - 1, 0);

  List<_Part> parts(int i, LogIndex x, int commit) {
    final _Log l = logs[i];
    final r = LogReader(l.f, l.size)..pos = x.frames[commit - x.first];
    final List<_Part> out = [];
    while (true) {
      final Frame? fr = r.next();
      if (fr == null) {
        throw CorruptedException("${l.f.path} is damaged at ${r.pos}.");
      }
      out.add(_Part(fr, l.f));
      if (fr.isCommit) return out;
    }
  }

  Info info(int commit) {
    final int i = at(commit);
    return Info(commit, parts(i, index(i), commit));
  }

  /// [before] より前の確定を、新しい順に返す。
  Iterable<(int, List<_Part>)> newestFirst(int before) sync* {
    for (int i = at(before - 1); i >= 0; i--) {
      final x = index(i);
      final int end = math.max(x.first - 1, oldest);
      for (int c = math.min(before - 1, x.last); c > end; c--) {
        yield (c, parts(i, x, c));
      }
    }
  }

  /// [after] より後にあった取り消しの [確定, 対象, 一部だけか]
  List<List<dynamic>> undos(int after) => [
    for (int i = at(after + 1); i < logs.length; i++)
      for (final u in index(i).undos)
        if ((u[0] as int) > after) u,
  ];

  /// [before] より前で、一番近い起点。
  (Map<String, dynamic>, Files) base(int before) =>
      bases.lastWhere((b) => (b.$1["commit"] as int) < before);

  /// [after] より後の、コレクションを変えた確定を、新しい順に返す。
  Iterable<int> changedBy(String name, int after) sync* {
    for (int i = logs.length - 1; i >= at(after + 1); i--) {
      final x = index(i);
      final t = x.touches(name);
      if (t == null) continue;
      final ops = <int>{
        ...t.op,
        for (final m in t.many) m[0],
        for (final s in t.special)
          if (s[1][0] != "index" && s[1][0] != "noindex") s[0],
      }.toList()..sort();
      int last = 0;
      for (final op in ops.reversed) {
        final int c = x.commitOf(op);
        if (c <= after) return;
        if (c != last) yield c;
        last = c;
      }
    }
  }

  /// [after] より後の、コレクションを作り直したか消した確定を、新しい順に返す。
  Iterable<int> remade(String name, int after) sync* {
    for (int i = logs.length - 1; i >= at(after + 1); i--) {
      final x = index(i);
      for (final s in (x.touches(name)?.special ?? const []).reversed) {
        if (!const {"new", "drop", "copy"}.contains(s[1][0])) continue;
        final int c = x.commitOf(s[0]);
        if (c > after) yield c;
      }
    }
  }

  /// [after] より後で、最後に要素を変えた確定。[skip] の確定は数えない。
  int? lastTouch(String name, int seq, int after, Set<int> skip) {
    for (int i = logs.length - 1; i >= at(after + 1); i--) {
      final x = index(i);
      final t = x.touches(name);
      if (t == null) continue;
      final List<int> ops = [
        for (final e in x.events(logs[i].f, name, [seq])) e.op,
        for (final s in t.special)
          if (!const {"serial", "index", "noindex"}.contains(s[1][0])) s[0],
      ]..sort();
      for (final op in ops.reversed) {
        final int c = x.commitOf(op);
        if (c <= after) return null;
        if (!skip.contains(c)) return c;
      }
    }
    return null;
  }

  /// 確定の直前と直後の、コレクションの状態。中身が正しいのは [wanted] の要素だけ。
  /// ログの目次から、要素ごとに最後の変更を探すので、履歴の長さにほとんど影響されない。
  (Col?, Col?) around(String name, Set<int> wanted, int commit) {
    final (m, files) = base(commit);
    final int from = m["commit"];
    final state = DbState()..load(m, files, names: {name});
    final int first = at(from + 1), last = at(commit);
    if (wanted.length * (last - first + 1) * replayCost >
        commit - from + 20000) {
      throw _Slow(); // 始めから適用し直すほうが速い
    }
    final List<(int, int, List<dynamic>)> whole = [];
    for (int i = first; i <= last; i++) {
      final x = index(i);
      for (final s in x.touches(name)?.special ?? const <List<dynamic>>[]) {
        if (x.commitOf(s[0]) > from) whole.add((i, s[0], s[1]));
      }
    }
    final (lo, hi) = index(last).opsOf(commit);
    bool before(int i, int op, int j, int end) => i < j || i == j && op < end;
    Col? now = state.cols[name];
    (int, int) since = (-1, 0); // 今のコレクションが始まった所
    final List<(Col?, (int, int))> limits = [];
    for (final (i, op, what) in whole) {
      if (!before(i, op, last, hi)) break;
      if (!before(i, op, last, lo) && limits.isEmpty) limits.add((now, since));
      switch (what[0]) {
        case "copy":
          throw _Slow();
        case "drop":
          now = null;
          since = (i, op);
        case "new":
          now = Col(what[1], name);
          since = (i, op);
        case "clear":
          now = now!.copy()..base = Base.empty;
          since = (i, op);
      }
    }
    if (limits.isEmpty) limits.add((now, since));
    limits.add((now, since));
    final List<Map<int, Object?>> rows = [{}, {}];
    for (int i = first; i <= last; i++) {
      final x = index(i);
      for (final e in x.events(logs[i].f, name, wanted)) {
        if (x.commitOf(e.op) <= from) continue;
        for (final (j, end) in [(0, lo), (1, hi)]) {
          final (c, start) = limits[j];
          if (c == null ||
              before(i, e.op, start.$1, start.$2) ||
              !before(i, e.op, last, end)) {
            continue;
          }
          Object? v = Located(logs[i].f, e.off, e.size);
          if (e.kind == kEdit) {
            v = Grown(rows[j][e.seq] ?? Below(c.base, e.seq), v);
          }
          rows[j][e.seq] = e.kind == kDel ? null : v;
        }
      }
    }
    Col? result(int j) =>
        limits[j].$1?.copy()?..layers = [Layer()..rows.addAll(rows[j])];
    return (result(0), result(1));
  }

  /// 確定の直前と直後の状態。コレクションを丸ごと変えていなければ、変えた要素だけが正しい。
  (Map<String, Col>, Map<String, Col>) statesOf(Info info, Set<String> names) {
    final Map<String, Col> a = {}, b = {};
    try {
      for (final n in names) {
        if (info.whole(n)) throw _Slow();
        final (x, y) = around(n, info.seqs(n), info.id);
        if (x != null) a[n] = x;
        if (y != null) b[n] = y;
      }
      return (a, b);
    } on _Slow {
      late (Map<String, Col>, Map<String, Col>) out;
      statesAround({info.id}, names, (_, x, y) => out = (x, y));
      return out;
    }
  }

  /// [wanted] の確定ごとに、each(情報, 直前の状態, 直後の状態) を呼ぶ。近い起点から、全てのログを適用する。
  void statesAround(
    Set<int> wanted,
    Set<String> names,
    void Function(Info info, Map<String, Col> a, Map<String, Col> b) each,
  ) {
    final int last = wanted.max;
    names = {...names};
    while (true) {
      final (m, files) = base(wanted.min);
      final state = DbState()..load(m, files, names: names);
      try {
        for (final l in logs) {
          if (l.n < (m["log"] as int)) continue;
          for (final (c, parts) in _commits(l.f, l.size, m["commit"])) {
            final info = Info(c, parts);
            final before = wanted.contains(c) ? _fixed(state) : null;
            _replay(state, info, names);
            if (before != null) each(info, before, _fixed(state));
            if (c >= last) return;
          }
        }
        throw CorruptedException("Commit $last is missing.");
      } on _More catch (e) {
        names.add(e.name);
      }
    }
  }
}

/// 対象のコレクションの変更だけを適用する。
void _replay(DbState state, Info info, Set<String> names) {
  final Tx tx = state.begin();
  for (final o in info.ops) {
    if (const {"q", "index", "noindex", "format"}.contains(o.op[0]) ||
        !names.contains(opName(o.op))) {
      continue;
    }
    if (o.op[0] == "copy" && !names.contains(o.op[1])) throw _More(o.op[1]);
    DbState.replay(tx, [o.op], o.f, o.at);
  }
  state.publish(tx);
  state.commitId = info.id;
}

/// 後の変更の影響を受けない写し。
Map<String, Col> _fixed(DbState state) => {
  for (final e in state.cols.entries)
    e.key: () {
      if (e.value.layers.isNotEmpty) e.value.layers.last.shared = true;
      return e.value.copy();
    }(),
};

// ---------------------------------------------------------------- 検索
/// 条件に合う要素の JSON が、必ず含むバイト列（項目名と値）。分からなければ null
Uint8List? _mustHave(QueryNode? node) {
  if (node is AndNode) {
    Uint8List? best;
    for (final c in node.conditions) {
      final b = _mustHave(c);
      if (b != null && b.length > (best?.length ?? 0)) best = b;
    }
    return best;
  }
  if (node is! FieldEquals || node.vType != EnumValueType.auto_) return null;
  final dynamic v = node.value;
  final w = JsonWriter()
    ..string(node.field.split(".").last)
    ..byte(0x3A);
  if (v is String && v.isNotEmpty) return (w..string(v)).take();
  if (v is int && v >= 0 && v < 1 << 50) {
    return v == 0 ? w.take() : (w..value(v)).take(); // 5.0 とも、0 は -0.0 とも等しい
  }
  return null;
}

class _Change {
  final Item? before, after;
  final int seq;

  _Change(this.before, this.after, this.seq);
}

/// 条件に一度でも合った要素を、番号で追いかける。
class _ItemTracker {
  final HistoryQuery q;
  final Set<String> names;
  final Past past;
  final QueryNode node;
  final Uint8List? must;
  final Set<String>? tops;

  /// 番号 -> 今の中身。消えていれば null
  final Map<String, Map<int, Item?>> alive;

  _ItemTracker(this.q, this.names, this.past)
    : node = q.itemNode!,
      must = _mustHave(q.itemNode),
      tops = topsOf(nodeFields(q.itemNode)),
      alive = {for (final n in names) n: {}} {
    final (m, files) = past.bases.first;
    final state = DbState()..load(m, files, names: names);
    state.cols.forEach((name, c) {
      final seqs = match(c, node, keep: false).seqs;
      for (int i = 0; i < seqs.length; i += batchRows) {
        alive[name]!.addAll(
          readRows(c, seqs.sublist(i, math.min(i + batchRows, seqs.length))),
        );
      }
    });
  }

  /// 対象のコレクションの、追いかけている要素の変更。この確定で初めて条件に合った要素の前は [_unknown]
  List<_Change> feed(Info info) {
    final Map<(int, int), Item?> before = {};
    int gen = 0; // コレクションが作り直されると、番号の意味が変わる
    final List<_Change> done = [];
    void touch(String name, int s, [Item? old]) {
      if (name != q.target) return;
      final rows = alive[name]!;
      before.putIfAbsent((gen, s), () => rows.containsKey(s) ? rows[s] : old);
    }

    for (int idx = 0; idx < info.ops.length; idx++) {
      final o = info.ops[idx];
      final List<dynamic> op = o.op;
      final String t = op[0];
      final String? name = opName(op);
      if (name == null || !names.contains(name)) continue;
      final Map<int, Item?> rows = alive[name]!;
      int at = o.at;
      switch (t) {
        case "put":
        case "back":
          final List<int> seqs = opSeqs(op);
          final data = o.f.read(at, sum(op[3]));
          if (must != null &&
              (t == "put" && info.adds(o) || rows.isEmpty) &&
              indexOf(data, must!) < 0) {
            continue;
          }
          int i = 0;
          for (int k = 0; k < seqs.length; k++) {
            final int s = seqs[k];
            final b = Uint8List.sublistView(data, i, i += op[3][k] as int);
            if (rows.containsKey(s)) {
              touch(name, s);
              rows[s] = decodeItem(b);
            } else if (must == null || indexOf(b, must!) >= 0) {
              final Item d = decodeItem(b);
              if (!node.evaluate(d)) continue;
              touch(name, s, info.adds(o) ? null : _unknown);
              rows[s] = d;
            }
          }
        case "edit":
          final List<int> seqs = opSeqs(op);
          for (int k = 0; k < seqs.length; k++) {
            final int s = seqs[k], n = op[3][k];
            final List<dynamic> e = decodeValues(o.f.read(at, n));
            at += n;
            if (rows.containsKey(s)) {
              touch(name, s);
              final Item? d = rows[s];
              if (d != null) {
                final Item copy = decodeItem(encodeRow(d));
                applyEdits(copy, e);
                rows[s] = copy;
              }
            } else if (tops == null || e.any((x) => tops!.contains(x[0][0]))) {
              final Item? d = _after(
                info,
                name,
                s,
                idx,
              ); // 変わった所だけでは、条件に合うかどうかが分からない
              if (d != null && node.evaluate(d)) {
                touch(name, s, _unknown);
                rows[s] = d;
              }
            }
          }
        case "del":
          for (final int s in op[2]) {
            if (!rows.containsKey(s)) continue;
            touch(name, s);
            rows[s] = null;
          }
        case "clear":
        case "drop":
        case "new":
        case "copy":
          for (final s in rows.keys.toList()) {
            if (rows[s] == null) continue;
            touch(name, s);
            rows[s] = null;
          }
          if (t != "clear") {
            if (name == q.target) {
              before.forEach((k, b) => done.add(_Change(b, null, k.$2)));
              before.clear();
              gen++;
            }
            rows.clear();
          }
          if (t == "copy") {
            if (!names.contains(op[1])) throw _More(op[1]);
            alive[op[1]]!.forEach((s, d) {
              touch(name, s);
              rows[s] = d;
            });
          }
      }
    }
    final Map<int, Item?> now = alive[q.target] ?? const {};
    before.forEach((k, b) => done.add(_Change(b, now[k.$2], k.$2)));
    return [
      for (final c in done)
        if (c.before != null || c.after != null) c,
    ];
  }

  Item? _after(Info info, String name, int seq, int stop) {
    Col? a;
    try {
      (a, _) = past.around(name, {seq}, info.id);
    } on _Slow {
      a = past.statesOf(info, {name}).$1[name];
    }
    Item? d = a == null ? null : readRows(a, [seq])[seq];
    for (int idx = 0; idx <= stop; idx++) {
      final o = info.ops[idx];
      final List<dynamic> op = o.op;
      if (opName(op) != name) continue;
      final String t = op[0];
      if (t == "put" || t == "back") {
        final List<int> seqs = opSeqs(op);
        final int j = seqs is SeqRange
            ? (seq >= seqs.first && seq < seqs.first + seqs.length
                  ? seq - seqs.first
                  : -1)
            : seqs.indexOf(seq);
        if (j >= 0) {
          final List<dynamic> lens = op[3];
          int off = o.at;
          for (int i = 0; i < j; i++) {
            off += lens[i] as int;
          }
          d = decodeItem(o.f.read(off, lens[j]));
        }
      } else if (t == "edit") {
        final int j = (op[2] as List).indexOf(seq);
        if (j >= 0 && d != null) {
          final List<dynamic> lens = op[3];
          int off = o.at;
          for (int i = 0; i < j; i++) {
            off += lens[i] as int;
          }
          final Item copy = decodeItem(encodeRow(d));
          applyEdits(copy, decodeValues(o.f.read(off, lens[j])));
          d = copy;
        }
      } else if (t == "del") {
        if ((op[2] as List).contains(seq)) d = null;
      } else if (t == "clear" || t == "drop" || t == "new") {
        d = null;
      }
    }
    return d;
  }

  /// [i] 番目のログで、[feed] する必要がある確定。全てなら null
  Iterable<int>? commits(int i) =>
      must == null || must!.length > (1 << 20) || names.length > 1
      ? null
      : _some(i, past.index(i), must!);

  Iterable<int> _some(int i, LogIndex x, Uint8List must) sync* {
    final String name = q.target!;
    final Map<int, Item?> rows = alive[name]!;
    final t = x.touches(name);
    if (t == null) return;
    final _Log l = past.logs[i];
    final wait = HeapPriorityQueue<int>();
    final Set<int> known = {}; // 待っているか、もう返した確定
    void add(int c) {
      if (known.add(c)) wait.add(c);
    }

    for (final s in t.special) {
      add(x.commitOf(s[0]));
    }
    for (int k = 0; k < t.op.length; k++) {
      if (t.kind[k] == kEdit) add(x.commitOf(t.op[k]));
    }
    for (final m in t.many) {
      if (m[1] == kEdit) add(x.commitOf(m[0]));
    }
    // 値が書かれている所を探す
    const int step = 8 << 20;
    final int n = must.length;
    final bool number = must.last >= 0x30 && must.last <= 0x39;
    for (int pos = x.frames[0]; pos < l.size;) {
      final b = l.f.read(pos, math.min(step, l.size - pos));
      int j = indexOf(b, must);
      while (j >= 0) {
        // 5 を探すときの 57
        if (number &&
            j + n < b.length &&
            b[j + n] >= 0x30 &&
            b[j + n] <= 0x39) {
          j = indexOf(b, must, j + n);
          continue;
        }
        final int k = lowerBound(x.frames, pos + j + 1);
        add(x.first + k - 1);
        if (k == x.frames.length) break;
        j = indexOf(b, must, math.max(x.frames[k] - pos, j + 1));
      }
      pos += b.length == step ? math.max(b.length - n + 1, 1) : b.length;
      if (b.isEmpty) break;
    }
    Set<int> seen = {}; // 変更を調べ終えた要素
    // 追いかけている要素の、これより後の変更を加える
    void follow(int after) {
      final fresh = [
        for (final s in rows.keys)
          if (!seen.contains(s)) s,
      ];
      seen.addAll(fresh);
      for (final e in x.events(l.f, name, fresh)) {
        final int c = x.commitOf(e.op);
        if (c > after) add(c);
      }
    }

    follow(0);
    while (wait.isNotEmpty) {
      final int c = wait.removeFirst();
      if (c > past.oldest) yield c; // この間に feed される
      // コレクションが作り直されると、番号の意味が変わる
      seen = {
        for (final s in seen)
          if (rows.containsKey(s)) s,
      };
      if (seen.length != rows.length) follow(c);
    }
  }
}

HistoryResult search(Engine engine, HistoryQuery q, {String? onlyTarget}) {
  final Set<String> names = {?q.target};
  while (true) {
    final past = Past(engine);
    try {
      return _search(past, q, names, onlyTarget);
    } on _More catch (e) {
      names.add(e.name);
    } finally {
      past.close();
    }
  }
}

Uint8List _lower(Uint8List b) {
  final out = Uint8List.fromList(b);
  for (int i = 0; i < out.length; i++) {
    if (out[i] >= 0x41 && out[i] <= 0x5A) out[i] += 32;
  }
  return out;
}

final Uint8List _wide1 = Uint8List.fromList([0xEF, 0xBC]);
final Uint8List _wide2 = Uint8List.fromList([0xEF, 0xBD]);
final RegExp _shortKanji = RegExp("^[㐀-䶿一-鿿]{1,2}\$");

typedef _Filter = bool Function(Uint8List raw, Uint8List low);

/// Cause の JSON（そのままと、小文字にしたもの）を見て、その言葉が無いと言い切れるときに false を返す関数。
/// JSON を読む前に、ほとんどの確定を除くため。書き方が1通りに決まらない言葉なら null
_Filter? _wordFilter(Target w) {
  if (w is! Word) return null;
  bool has(Uint8List b, Uint8List part) => indexOf(b, part) >= 0;
  if (w.kanji.isNotEmpty) {
    // 取消と取り消し
    final need = [
      for (final r in w.kanji.runes) utf8.encode(String.fromCharCode(r)),
    ];
    return (raw, _) => need.every((k) => has(raw, k));
  }
  final String t = w.stem ?? w.text;
  final b = utf8.encode(t);
  if (b.length == t.length) {
    // 全角の英数字は、読んで確かめる
    return (raw, low) => has(low, b) || has(raw, _wide1) || has(raw, _wide2);
  }
  return _shortKanji.hasMatch(t) ? (raw, _) => has(raw, b) : null;
}

HistoryResult _search(
  Past past,
  HistoryQuery q,
  Set<String> names, [
  String? onlyTarget,
]) {
  final String? error = tooLong(q.text ?? "");
  if (error != null) {
    return HistoryResult(isSuccess: false, commits: [], errorMessage: error);
  }
  final _ItemTracker? tracker = q.itemNode == null
      ? null
      : _ItemTracker(q, names, past);
  final int? want = q.limit == null
      ? null
      : math.min(q.limit!, past.latest) + 1;
  final bool byText = q.text != null && q.text!.isNotEmpty;
  final List<Target> words = [
    if (byText)
      for (final w in splitWords(q.text!))
        if (!w.isPhrase) w,
  ];
  if (byText && words.isEmpty) {
    return HistoryResult(
      isSuccess: false,
      commits: [],
      errorMessage: "text has no words to look for.",
    );
  }
  final String? since = q.since == null ? null : formatTime(q.since!);
  final String? until = q.until == null ? null : formatTime(q.until!);
  final List<Uint8List> need = [
    for (final v in [q.who, q.serial, if (tracker == null) q.target])
      if (v != null) encodeJson(v),
  ];
  final filters = [for (final w in words) ?_wordFilter(w)];

  /// JSON を読まずに分かる範囲で、合わないものを除く。
  bool quick(int n, List<_Part> parts) {
    if (q.commitId != null && n != q.commitId) return false;
    final int? limit = q.beforeCommit;
    if (limit != null && (q.oldestFirst ? n <= limit : n >= limit)) {
      return false;
    }
    final raw = parts.last.fr.raw;
    if (since != null || until != null) {
      final String at = _atOf(parts.last.fr);
      if (since != null && at.compareTo(since) < 0 ||
          until != null && at.compareTo(until) >= 0) {
        return false;
      }
    }
    if (filters.isNotEmpty) {
      final low = _lower(raw);
      if (!filters.every((f) => f(raw, low))) return false;
    }
    return need.every((b) => parts.any((p) => indexOf(p.fr.raw, b) >= 0));
  }

  bool matches(Info info) {
    if (q.target != null && tracker == null && !info.names.contains(q.target)) {
      return false;
    }
    if (q.who == null && q.serial == null && words.isEmpty) return true;
    for (final c in info.causes(onlyTarget)) {
      if (q.who != null && c["who"]["id"] != q.who) continue;
      if (q.serial != null &&
          q.serial != c["serial"] &&
          q.serial != c["chainParentSerial"]) {
        continue;
      }
      if (words.isNotEmpty) {
        final List<String> texts = [c["what"], c["why"], c["from"]];
        collectText(c["context"], texts);
        final String doc = normalize(texts.join("\n"));
        if (!words.every((w) => w.strict(doc))) continue;
      }
      return true;
    }
    return false;
  }

  /// [i] 番目のログの、合う確定を古い順に返す。
  Iterable<(Info, List<_Change>?)> visit(int i) sync* {
    final Iterable<int>? some = tracker?.commits(i);
    final _Log l = past.logs[i];
    final Iterable<(int, List<_Part>)> source;
    if (some == null) {
      source = _commits(l.f, l.size, past.oldest);
    } else {
      final x = past.index(i);
      source = some.map((c) => (c, past.parts(i, x, c)));
    }
    for (final (n, parts) in source) {
      Info? info;
      List<_Change>? changes;
      if (tracker != null) {
        changes = tracker.feed(info = Info(n, parts));
        if (changes.isEmpty) continue;
      }
      if (quick(n, parts) && matches(info ??= Info(n, parts))) {
        yield (info, changes);
      }
    }
  }

  List<(Info, List<_Change>?)> found = [];
  if (tracker != null || q.oldestFirst) {
    // 要素を追いかけるには、始めから順に調べる必要がある
    outer:
    for (int i = 0; i < past.logs.length; i++) {
      for (final x in visit(i)) {
        found.add(x);
        if (want == null) continue;
        if (q.oldestFirst && found.length == want) break outer;
        if (found.length > want * 2 + 100) {
          found = found.sublist(found.length - want);
        }
      }
    }
    if (!q.oldestFirst) {
      if (want != null && found.length > want) {
        found = found.sublist(found.length - want);
      }
      found = found.reversed.toList();
    }
  } else {
    int before = past.latest + 1;
    if (q.beforeCommit != null) before = math.min(before, q.beforeCommit!);
    if (q.commitId != null) before = math.min(before, q.commitId! + 1);
    if (before > past.oldest + 1) {
      for (final (n, parts) in past.newestFirst(before)) {
        // 時刻は後戻りしない
        if (since != null && _atOf(parts.last.fr).compareTo(since) < 0) break;
        if (quick(n, parts)) {
          final info = Info(n, parts);
          if (matches(info)) {
            found.add((info, null));
            if (found.length == want) break;
          }
        }
        if (q.commitId != null) break;
      }
    }
  }
  final bool more = want != null && found.length >= want;
  if (more) found = found.sublist(0, q.limit);
  final Map<int, int> undone = found.isEmpty
      ? const {}
      : _undone(past.undos(found.map((e) => e.$1.id).min));
  final Map<int, List<Map<String, dynamic>>> changed =
      q.withChanges && tracker == null
      ? _changes(past, [for (final (info, _) in found) info], q)
      : const {};
  final List<Map<String, dynamic>> out = [];
  for (final (info, items) in found) {
    final d = info.entry(onlyTarget);
    if (undone.containsKey(info.id)) d["undoneBy"] = undone[info.id];
    if (q.withChanges && items == null) {
      d["changes"] = changed[info.id] ?? [];
    } else if (q.withChanges) {
      final List<int> seqs = [
        for (final c in items!)
          if (identical(c.before, _unknown)) c.seq,
      ];
      final Col? col = seqs.isEmpty
          ? null
          : past.statesOf(info, {q.target!}).$1[q.target];
      final Map<int, Item> old = col == null ? const {} : readRows(col, seqs);
      d["changes"] = [
        for (final c in items.take(q.maxChanges))
          <String, dynamic>{
            "target": q.target,
            "before": identical(c.before, _unknown) ? old[c.seq] : c.before,
            "after": c.after,
          },
      ];
    }
    out.add(d);
  }
  return HistoryResult(isSuccess: true, commits: out, hasMore: more);
}

/// 条件に合う、ただ1つの要素を最後に変えた確定。履歴に無いか、1つに決まらなければ null
Map<String, dynamic>? lastChange(Engine engine, String name, QueryNode node) {
  final Col? c = engine.state.cols[name];
  final List<int> found = c == null
      ? const []
      : match(c, node, keep: false).seqs;
  if (found.length != 1) return null;
  final past = Past(engine);
  try {
    if (past.logs.isEmpty) return null;
    final int? n = past.lastTouch(name, found[0], past.oldest, const {});
    return n == null ? null : past.info(n).entry();
  } finally {
    past.close();
  }
}

/// 履歴の確定を、クエリの形に戻すための情報と、クエリごとの追加したデータ。[start] から古い順に返す。
List<(Info, Map<int, List<Item>>)> entries(
  Engine engine,
  int? start,
  int? end,
  int? limit,
) {
  final past = Past(engine);
  try {
    final List<(Info, Map<int, List<Item>>)> out = [];
    final int first = math.max(start ?? 0, past.oldest + 1);
    int last = math.min(end ?? past.latest, past.latest);
    if (limit != null) last = math.min(last, first + limit - 1);
    if (first > last) return out;
    for (int i = past.at(first); i < past.logs.length; i++) {
      final x = past.index(i);
      for (int c = math.max(first, x.first); c <= x.last; c++) {
        if (c > last) return out;
        final info = Info(c, past.parts(i, x, c));
        final Map<int, List<Item>> rows = {};
        for (final o in info.ops) {
          if (o.op[0] != "put" ||
              o.op[2] is! int ||
              o.query >= info.queries.length ||
              info.queries[o.query]["addData"] != r"$rows") {
            continue;
          }
          final data = o.f.read(o.at, sum(o.op[3]));
          int at = 0;
          final List<Item> to = rows[o.query] ??= [];
          for (final int n in o.op[3]) {
            to.add(decodeItem(Uint8List.sublistView(data, at, at += n)));
          }
        }
        out.add((info, rows));
      }
    }
    return out;
  } finally {
    past.close();
  }
}

// ---------------------------------------------------------------- 過去の中身
/// 1つのコレクションの変更を、まとまりごとに返す。
Iterable<List<_Change>> _itemChanges(
  Info info,
  String name,
  Col? a,
  Col? b,
) sync* {
  Iterable<List<_Change>> all(Col? c, bool gone) sync* {
    if (c == null) return;
    for (final chunk in scan(c)) {
      yield [
        for (int i = 0; i < chunk.length; i++)
          gone
              ? _Change(chunk.items[i], null, chunk.seqs[i])
              : _Change(null, chunk.items[i], chunk.seqs[i]),
      ];
    }
  }

  if (a == null ||
      b == null ||
      a.id != b.id ||
      info.ops.any((o) => o.op[0] == "clear" && o.op[1] == name)) {
    yield* all(a, true);
    yield* all(b, false);
    return;
  }
  final List<int> order = info.seqs(name).toList()..sort();
  for (int i = 0; i < order.length; i += batchRows) {
    final part = order.sublist(i, math.min(i + batchRows, order.length));
    final x = readRows(a, part), y = readRows(b, part);
    yield [
      for (final s in part)
        if (x[s] != null || y[s] != null) _Change(x[s], y[s], s),
    ];
  }
}

Map<int, List<Map<String, dynamic>>> _changes(
  Past past,
  List<Info> found,
  HistoryQuery q,
) {
  final Map<int, List<Map<String, dynamic>>> out = {};
  if (found.isEmpty || q.maxChanges == 0) return out;
  void each(Info info, Map<String, Col> before, Map<String, Col> after) {
    final got = out[info.id] = [];
    for (final name in info.names) {
      if (q.target != null && name != q.target) continue;
      for (final part in _itemChanges(info, name, before[name], after[name])) {
        for (final c in part) {
          if (got.length >= q.maxChanges) return;
          got.add({"target": name, "before": c.before, "after": c.after});
        }
      }
    }
  }

  Set<String> used(Info i) => q.target != null ? {q.target!} : i.names.toSet();
  final List<Info> slow = [];
  for (final i in found) {
    try {
      if (used(i).any(i.whole)) throw _Slow();
      final Map<String, Col> a = {}, b = {};
      for (final n in used(i)) {
        final (x, y) = past.around(n, i.seqs(n), i.id);
        if (x != null) a[n] = x;
        if (y != null) b[n] = y;
      }
      each(i, a, b);
    } on _Slow {
      slow.add(i);
    }
  }
  if (slow.isNotEmpty) {
    // 同じログを何度も適用し直さないよう、まとめて調べる
    past.statesAround(
      {for (final i in slow) i.id},
      {for (final i in slow) ...used(i)},
      each,
    );
  }
  return out;
}

// ---------------------------------------------------------------- 取り消し
class _Refused implements Exception {
  final String message;

  _Refused(this.message);
}

bool _same(Object? a, Object? b) {
  if (identical(a, b)) return true;
  if (a == null || b == null) return false;
  final x = encodeJson(a), y = encodeJson(b);
  if (x.length != y.length) return false;
  for (int i = 0; i < x.length; i++) {
    if (x[i] != y[i]) return false;
  }
  return true;
}

/// 同じ中身か。間に作り直されたとき（番号が 0 から付け直される）は、両方が空のときだけ同じとみなす。
bool _sameContents(Col? a, Col? b, bool again) {
  if (a == null || b == null) return a == null && b == null;
  if (a.length != b.length) return false;
  if (again) return a.length == 0;
  Iterable<Row> rows(Col c) sync* {
    for (final chunk in scan(c)) {
      for (int i = 0; i < chunk.length; i++) {
        yield Row(chunk.seqs[i], chunk.items[i]);
      }
    }
  }

  final Iterator<Row> y = rows(b).iterator;
  for (final x in rows(a)) {
    if (!y.moveNext() ||
        x.seq != y.current.seq ||
        !_same(x.item, y.current.item)) {
      return false;
    }
  }
  return !y.moveNext();
}

const Object _none = Object();

/// [b] が、[a] の末尾に加えただけのものか。
bool _extends(List<dynamic> a, List<dynamic> b) =>
    a.length <= b.length && _same(a, b.sublist(0, a.length));

/// [c]（今）から、[x]（前）→ [y]（後）の変更だけを元に戻したものを返す。
/// [y] の後に変わった項目は戻せないので、名前を [bad] に加える。マップは中の項目ごとに、それ以外は値ごとに比べる。
/// リストの末尾への追加だけは、後からさらに加わっていても戻せる。
Item _mergeBack(Item x, Item y, Item c, String path, List<String> bad) {
  Object? of(Item d, String k) => d.containsKey(k) ? d[k] : _none;
  bool same(Object? a, Object? b) => identical(a, _none) || identical(b, _none)
      ? identical(a, b)
      : _same(a, b);
  final Item out = {...c};
  for (final k in {...y.keys, ...x.keys}) {
    final Object? a = of(x, k), b = of(y, k), now = of(c, k);
    if (same(a, b) && !identical(a, _none)) continue;
    if (same(now, b)) {
      if (identical(a, _none)) {
        out.remove(k);
      } else {
        out[k] = a;
      }
    } else if (a is Item && b is Item && now is Item) {
      out[k] = _mergeBack(a, b, now, "$path$k.", bad);
    } else if ((identical(a, _none) || a == null || a is List) &&
        b is List &&
        now is List &&
        _extends(a is List ? a : const [], b) &&
        _extends(b, now)) {
      // リストの末尾に加えただけなら、その後に加わったものを残して、加えたものだけを除ける
      out[k] = [...now.take(a is List ? a.length : 0), ...now.skip(b.length)];
    } else if (!same(now, a)) {
      bad.add("$path$k");
    }
  }
  return out;
}

/// [allowed] は、コレクションごとの add、update、delete、removeCollection の権限があるか。
UndoResult undo(
  Engine engine,
  UndoQuery q,
  bool Function(String name, EnumQueryType what) allowed,
  List<String> changed,
) {
  final past = Past(engine);
  try {
    return _undo(engine, past, q, allowed, changed);
  } on _Refused catch (e) {
    return UndoResult(isSuccess: false, errorMessage: e.message);
  } finally {
    past.close();
  }
}

UndoResult _undo(
  Engine engine,
  Past past,
  UndoQuery q,
  bool Function(String name, EnumQueryType what) allowed,
  List<String> changed,
) {
  final int n = q.commitId;
  if (n > past.latest) {
    throw _Refused(
      "Commit $n does not exist. The last commit is ${past.latest}.",
    );
  }
  if (n <= past.oldest) {
    throw _Refused(
      "Commit $n cannot be undone, because the history up to commit "
      "${past.oldest} has been purged.",
    );
  }
  final Info info = past.info(n);
  final List<String> names = info.names;
  void need(String name, EnumQueryType what) {
    if (!allowed(name, what)) throw _Refused("Operation not permitted.");
  }

  for (final name in names) {
    need(name, EnumQueryType.search);
  }
  final Map<int, int> undone = _undone(past.undos(n));
  if (undone.containsKey(n)) {
    throw _Refused("Commit $n has already been undone by commit ${undone[n]}.");
  }
  if (info.kind == "create_index" || info.kind == "drop_index") {
    throw _Refused(
      "Commit $n (${info.kind}) did not change any item. "
      "Use dropIndex or createIndex.",
    );
  }
  // 後の確定どうしで取り消し合ったものは、無かったのと同じ
  final Set<int> canceled = {
    for (final e in undone.entries)
      if (e.key > n) ...[e.key, e.value],
  };
  int? alive(Iterable<int> commits) =>
      commits.where((c) => !canceled.contains(c)).firstOrNull;
  int? lastChange(String name) => alive(past.changedBy(name, n));
  int? lastRemade(String name) => alive(past.remade(name, n));

  Map<String, dynamic> conflict(
    String name,
    int? by, [
    Item? item,
    List<String> fields = const [],
  ]) {
    final Info? i = by == null ? null : past.info(by);
    return {
      "target": name,
      "commitId": by,
      "time": i?.at,
      "cause": i?.causes(name).firstOrNull,
      "item": item,
      if (fields.isNotEmpty) "fields": fields,
    };
  }

  final Set<String> whole = names.where(info.whole).toSet();
  final (before, after) = past.statesOf(info, names.toSet());
  final List<Map<String, dynamic>> blocked = [];
  final List<(String, int, Item?, List<String>)> conflicts = [];
  final List<Map<String, dynamic>> report = [];

  (int?, Map<String, dynamic>?) run(Tx tx) {
    final Set<String> settled = {};
    for (final name in whole) {
      if (_sameContents(after[name], tx.col(name), lastRemade(name) != null)) {
        settled.add(name); // 後の変更があっても、結局は同じ中身
      } else {
        // 取り消し合った確定だけでも、入れ違いに取り消すと、変更が残ることがある
        blocked.add(
          conflict(
            name,
            lastChange(name) ?? past.changedBy(name, n).firstOrNull,
          ),
        );
      }
    }
    if (blocked.isNotEmpty) return (null, null);
    for (final name in names) {
      final Col? a = before[name], b = after[name], cur = tx.col(name);
      final bool unchanged = settled.contains(name) || lastChange(name) == null;
      int added = 0, updated = 0, deleted = 0;
      bool gone = false;
      if (whole.contains(name) && (a == null || b == null || a.id != b.id)) {
        if (cur != null) {
          need(name, EnumQueryType.removeCollection);
          deleted = cur.length;
          tx.run(["drop", name]);
        }
        if (a != null) {
          need(name, EnumQueryType.add);
          newCollection(tx, name);
          tx.needFormat(3);
          tx.run(["next", name, a.next]);
          for (final chunk in scan(a)) {
            tx.put(name, chunk.seqs, chunk.items, back: true);
            added += chunk.length;
          }
          final int serial = math.max(a.serial, cur?.serial ?? 0);
          if (serial != 0) tx.run(["serial", name, serial]);
        }
      } else {
        if (!settled.contains(name) &&
            (cur == null ||
                cur.id != (b ?? a)!.id && lastRemade(name) != null)) {
          conflicts.add((name, 0, null, const []));
          continue;
        }
        for (final part in _itemChanges(info, name, a, b)) {
          final now = readRows(tx.col(name)!, [for (final p in part) p.seq]);
          final List<int> dels = [];
          final Map<int, Item> puts = {}, backs = {};
          for (final p in part) {
            final int s = p.seq;
            final Item? x = p.before, y = p.after, c = now[s];
            if (_same(x, y) || _same(c, x)) continue;
            if (!_same(c, y)) {
              final List<String> bad = [];
              if (x != null && y != null && c != null) {
                // 他の項目の変更は残す
                final Item back = _mergeBack(x, y, c, "", bad);
                if (!_same(back, c) && (bad.isEmpty || q.skipConflicts)) {
                  puts[s] = back;
                }
                if (bad.isEmpty) continue;
              }
              conflicts.add((name, s, c, bad));
            } else if (x == null) {
              dels.add(s);
            } else {
              (c == null ? backs : puts)[s] = x;
            }
          }
          if (dels.isNotEmpty) {
            need(name, EnumQueryType.delete);
            tx.run(["del", name, dels]);
          }
          if (puts.isNotEmpty) {
            need(name, EnumQueryType.update);
            tx.put(name, puts.keys.toList(), puts.values.toList());
          }
          if (backs.isNotEmpty) {
            need(name, EnumQueryType.add);
            tx.put(
              name,
              backs.keys.toList(),
              backs.values.toList(),
              back: true,
            );
          }
          deleted += dels.length;
          updated += puts.length;
          added += backs.length;
        }
        final Col c = tx.col(name)!;
        // 連番は、clear で 0 に戻していたときだけ元に戻す
        if (whole.contains(name) && a!.serial > c.serial) {
          need(name, EnumQueryType.add);
          tx.run(["serial", name, a.serial]);
        }
        gone = a == null && unchanged && c.length == 0;
        if (gone) {
          need(name, EnumQueryType.removeCollection);
          tx.run(["drop", name]); // この確定が作り、他に使われていない
        }
      }
      if (added + updated + deleted > 0 || whole.contains(name) || gone) {
        report.add({
          "target": name,
          "added": added,
          "updated": updated,
          "deleted": deleted,
        });
        changed.add(name);
      }
    }
    if (conflicts.isNotEmpty && !q.skipConflicts || tx.cols.isEmpty) {
      return (null, null);
    }
    return (
      engine.state.commitId + 1,
      {
        "kind": "undo",
        "undo": n,
        if (conflicts.isNotEmpty) "partial": true,
        if (q.cause != null) "cause": slimCause(q.cause!.toDict()),
      },
    );
  }

  final int? commit = engine.write(run);
  if (blocked.isNotEmpty) {
    final kinds = {
      for (final o in info.operations())
        if (whole.contains(o["target"])) o["type"],
    };
    return UndoResult(
      isSuccess: false,
      conflicts: blocked,
      conflictCount: blocked.length,
      errorMessage:
          "Commit $n (${kinds.join(", ")}) changed a whole collection, and the "
          "collection was changed again later. Undo the later commits first.",
    );
  }
  final details = [
    for (final (name, s, item, fields) in conflicts.take(_maxConflicts))
      conflict(
        name,
        past.lastTouch(name, s, n, canceled) ?? lastChange(name),
        item,
        fields,
      ),
  ];
  if (commit == null) {
    changed.clear();
    return conflicts.isEmpty
        ? UndoResult(
            isSuccess: false,
            errorMessage:
                "The items changed by commit $n already have their previous "
                "contents.",
          )
        : UndoResult(
            isSuccess: false,
            conflicts: details,
            conflictCount: conflicts.length,
            errorMessage:
                "${conflicts.length} item(s) changed by commit $n were changed "
                "again later, so nothing was undone. Undo the later commits "
                "first, or set skipConflicts to undo only what was not changed "
                "later.",
          );
  }
  return UndoResult(
    isSuccess: true,
    commitId: commit,
    changes: report,
    conflicts: details,
    conflictCount: conflicts.length,
  );
}

/// ログに残す Cause。無いことを表す null は省く。
Map<String, dynamic> slimCause(Map<String, dynamic> d) => {
  for (final e in d.entries)
    if (e.value != null)
      e.key: e.key == "who"
          ? {
              for (final w in (e.value as Map<String, dynamic>).entries)
                if (w.value != null) w.key: w.value,
            }
          : e.value,
};
