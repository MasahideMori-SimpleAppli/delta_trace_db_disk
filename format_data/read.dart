// docs/FORMAT.md だけを元にした、読み取り専用の実装例。Dart の標準ライブラリだけを使う。
//
//     dart format_data/read.dart <フォルダ> <expected.json>
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

final _table = List<int>.generate(256, (n) {
  var c = n;
  for (var k = 0; k < 8; k++) {
    c = c & 1 == 1 ? 0xEDB88320 ^ (c >> 1) : c >> 1;
  }
  return c;
});

int crc32(Uint8List b) {
  var c = 0xFFFFFFFF;
  for (final x in b) {
    c = _table[(c ^ x) & 255] ^ (c >> 8);
  }
  return c ^ 0xFFFFFFFF;
}

dynamic json(Uint8List b) => jsonDecode(utf8.decode(b));

Uint8List cut(Uint8List b, int from, int length) =>
    Uint8List.sublistView(b, from, from + length);

int u32(Uint8List b, int at) =>
    ByteData.sublistView(b).getUint32(at, Endian.little);

int u64(Uint8List b, int at) =>
    ByteData.sublistView(b).getUint64(at, Endian.little);

void check(bool ok, String message) {
  if (!ok) throw StateError(message);
}

const _floats = {
  'NaN': double.nan,
  'Infinity': double.infinity,
  '-Infinity': double.negativeInfinity
};

/// {"$float":"NaN"} などを数値に戻す。
dynamic number(dynamic v) {
  if (v is Map<String, dynamic>) {
    return v.length == 1 && _floats.containsKey(v[r'$float'])
        ? _floats[v[r'$float']]
        : item(v);
  }
  return v is List ? [for (final x in v) number(x)] : v;
}

Map<String, dynamic> item(dynamic v) =>
    {for (final e in (v as Map<String, dynamic>).entries) e.key: number(e.value)};

/// expected.json と同じ形（toDict の形）にする。
dynamic saved(dynamic v) {
  if (v is double && !v.isFinite) return {r'$float': '$v'};
  if (v is Map) return {for (final e in v.entries) e.key: saved(e.value)};
  return v is List ? [for (final x in v) saved(x)] : v;
}

dynamic copyOf(dynamic v) {
  if (v is Map) {
    return <String, dynamic>{for (final e in v.entries) e.key: copyOf(e.value)};
  }
  return v is List ? [for (final x in v) copyOf(x)] : v;
}

void edit(Map d, List path, String how, dynamic value) {
  for (final k in path.take(path.length - 1)) {
    d = d[k] ??= <String, dynamic>{};
  }
  final k = path.last;
  if (how == 'set') {
    d[k] = value;
  } else if (how == 'append') {
    d[k] = [...d[k], ...value];
  } else {
    check(how == 'remove' && d.containsKey(k), 'edit');
    d.remove(k);
  }
}

class Col {
  final Map<int, dynamic> rows;
  int serial;

  Col(this.rows, this.serial);
}

class Reader {
  final String path;
  final Map<int, Uint8List> data = {};
  final Map<String, Col> cols = {};
  late final Map<String, dynamic> manifest;
  late final Map<String, dynamic> indexes;
  late int commit;

  Reader(this.path) {
    final b = File('$path/MANIFEST').readAsBytesSync();
    check(ascii.decode(cut(b, 0, 9)) == 'DTDBMAN1 ', 'MANIFEST');
    final body = cut(b, 18, b.length - 18);
    check(int.parse(ascii.decode(cut(b, 9, 8)), radix: 16) == crc32(body),
        'MANIFEST CRC');
    manifest = json(body);
    check(const [1, 2, 3, 4].contains(manifest['format']), 'format');
    commit = manifest['commit'];
    indexes = manifest['indexes'];
    (manifest['files'] as Map).forEach((k, name) {
      data[int.parse(k)] = File('$path/$name').readAsBytesSync();
    });
    for (final c in manifest['cols']) {
      final rows = <int, dynamic>{};
      for (final ref in c['blocks']) {
        final (items, _) = block(ref);
        for (final p in ref[7]) {
          final (put, gone) = block(p);
          items.addAll(put);
          gone.forEach(items.remove);
        }
        rows.addAll(items);
      }
      check(rows.length == c['length'], 'length');
      cols[c['name']] = Col(rows, c['serial']);
    }
    var n = manifest['log'] as int;
    File file() => File('$path/log-${'$n'.padLeft(8, '0')}.dtl');
    check(file().existsSync(), 'log');
    for (; file().existsSync(); n++) {
      log(file().readAsBytesSync());
    }
  }

  (Map<int, dynamic>, List<int>) block(List ref) {
    final b = cut(data[ref[0]]!, ref[1], ref[2]);
    check(crc32(b) == ref[3], 'block CRC');
    final size = u32(b, 0);
    final h = json(cut(b, 4, size)) as Map<String, dynamic>;
    Uint8List part(List p) => cut(b, 4 + size + (p[0] as int), p[1]);
    List<int> numbers(List p) {
      final x = part(p);
      return [for (var i = 0; i < x.length; i += 8) u64(x, i)];
    }

    final n = h['n'] as int;
    final seqs = h.containsKey('seq')
        ? numbers(h['seq'])
        : [for (var i = 0; i < n; i++) (h['first'] as int) + i];
    final gone = h.containsKey('del') ? numbers(h['del']) : <int>[];
    if (h.containsKey('rows')) {
      final items = json(part(h['rows'][0])) as List;
      return (Map.fromIterables(seqs, items.map(item)), gone);
    }
    final columns = {
      for (final e in (h['cols'] as Map<String, dynamic>).entries)
        e.key: number(json(part(e.value[0]))) as List
    };
    final shape =
        h.containsKey('shape') ? part(h['shape']) : Uint8List(n);
    return (
      {
        for (var i = 0; i < n; i++)
          seqs[i]: <String, dynamic>{
            for (final k in h['shapes'][shape[i]]) k as String: columns[k]![i]
          }
      },
      gone
    );
  }

  void log(Uint8List b) {
    check(ascii.decode(cut(b, 0, 8)) == 'DTDBLOG1', 'log');
    var pos = 8;
    var waiting = <(List, Uint8List)>[];
    while (pos + 16 <= b.length) {
      final kind = latin1.decode(cut(b, pos, 4));
      final n = u64(b, pos + 8);
      if (kind != 'DTCM' && kind != 'DTPT' ||
          n < 4 ||
          n > b.length - pos - 16) {
        break; // 書きかけの末尾（破損との区別は省略）
      }
      final body = cut(b, pos + 16, n);
      if (crc32(body) != u32(b, pos + 4)) break;
      pos += 16 + n;
      final size = u32(body, 0);
      final info = json(cut(body, 4, size));
      if (info['id'] <= manifest['commit']) continue;
      check(info['id'] == commit + 1, 'commit id');
      waiting.add((info['ops'], cut(body, 4 + size, n - 4 - size)));
      if (kind == 'DTCM') {
        for (final (ops, rows) in waiting) {
          apply(ops, rows);
        }
        waiting = [];
        commit++;
      }
    }
  }

  void apply(List ops, Uint8List rows) {
    var pos = 0;
    for (final op in ops) {
      switch (op[0]) {
        case 'q':
          break;
        case 'format':
          check(op[1] <= 4, 'format');
        case 'new':
          cols[op[2]] = Col({}, 0);
        case 'drop':
          cols.remove(op[1]);
        case 'clear':
          cols[op[1]]!.rows.clear();
        case 'serial':
          cols[op[1]]!.serial = op[2];
        case 'next': // 書き込みをしない実装では、使わない
          break;
        case 'back':
          final c = cols[op[1]]!;
          final m = Map.of(c.rows);
          for (var i = 0; i < (op[3] as List).length; i++) {
            final int n = op[3][i];
            check(!m.containsKey(op[2][i]), 'back');
            m[op[2][i]] = item(json(cut(rows, pos, n)));
            pos += n;
          }
          c.rows.clear();
          for (final seq in m.keys.toList()..sort()) {
            c.rows[seq] = m[seq];
          }
        case 'put':
          for (var i = 0; i < (op[3] as List).length; i++) {
            final int seq = op[2] is int ? op[2] + i : op[2][i];
            final int n = op[3][i];
            cols[op[1]]!.rows[seq] = item(json(cut(rows, pos, n)));
            pos += n;
          }
        case 'edit':
          final m = cols[op[1]]!.rows;
          for (var i = 0; i < (op[3] as List).length; i++) {
            final int seq = op[2][i], n = op[3][i];
            m[seq] = copyOf(m[seq]); // copy で複製したコレクションと共有している
            for (final e in json(cut(rows, pos, n))) {
              edit(m[seq], e[0], e[1], e.length > 2 ? number(e[2]) : null);
            }
            pos += n;
          }
        case 'del':
          (op[2] as List).forEach(cols[op[1]]!.rows.remove);
        case 'copy':
          final a = cols[op[1]]!;
          cols[op[2]] = Col(Map.of(a.rows), a.serial);
        case 'index':
          (indexes[op[1]] ??= []).add(op[2]);
        case 'noindex':
          (indexes[op[1]] as List).remove(op[2]);
        default:
          throw StateError('Unknown operation: ${op[0]}');
      }
    }
    check(pos == rows.length, 'rows');
  }

  Map<String, dynamic> result() => {
        'commit': commit,
        'indexes': {
          for (final e in indexes.entries)
            if ((e.value as List).isNotEmpty) e.key: e.value
        },
        'collections': {
          for (final e in cols.entries)
            e.key: {
              'className': 'Collection',
              'version': '17',
              'data': [
                for (final s in e.value.rows.keys.toList()..sort())
                  saved(e.value.rows[s])
              ],
              'serialNum': e.value.serial
            }
        }
      };
}

void main(List<String> args) {
  final got = jsonEncode(Reader(args[0]).result());
  // 浮動小数点数の書き方は言語で異なるため、両方を同じ jsonEncode に通して比べる
  final want = jsonEncode(jsonDecode(File(args[1]).readAsStringSync()));
  if (got != want) {
    stdout.writeln('The contents are different.');
    exit(1);
  }
  stdout.writeln('OK');
}
