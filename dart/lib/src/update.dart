/// 要素の一部だけの更新（patch）。
///
/// 結果は delta_trace_db の FieldUpdate.apply と同じ。元の要素を変えないことと、実際に起きた変更を
/// 返してログに書けるようにすることだけが違う。
library;

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/query/util_compare.dart';

/// エラー文で使う型の名前。
String _kind(dynamic v) => switch (v) {
  null => "null",
  bool() => "bool",
  num() => "a number",
  String() => "a string",
  List() => "a list",
  _ => "a map",
};

/// 要素を順番に書き換えた (新しい要素, 実際に起きた変更) を返す。元の要素と、その中のマップやリストは変えない。
/// 変更は `[[項目, ...], 種類, 値]` の形で、[applyEdits] がもう一度行える。
/// できない変更があれば ArgumentError（呼び出し側が全体を取り消す）。
(Map<String, dynamic>, List<List<dynamic>>) applyUpdates(
  Map<String, dynamic> item,
  List<FieldUpdate> updates,
) {
  final Map<String, dynamic> top = {...item};
  final Set<Object> mine = Set.identity()..add(top); // もう複製したマップ
  final List<List<dynamic>> edits = [];
  next:
  for (final u in updates) {
    final EnumFieldUpdateType t = u.type;
    final List<String> path = u.field.split(".");
    // コレクションのリスト(0)と要素(1)の2階層も含めて深さを数える。
    final int depth = path.length + 1;
    if (t != EnumFieldUpdateType.remove_ &&
        t != EnumFieldUpdateType.removeValues_ &&
        depth > 100) {
      throw ArgumentError('Exceeded max allowed nesting depth');
    }
    Map<String, dynamic> d = top;
    for (int i = 0; i < path.length - 1; i++) {
      final String k = path[i];
      dynamic v = d[k];
      if (v == null) {
        if (t == EnumFieldUpdateType.remove_ ||
            t == EnumFieldUpdateType.removeValues_) {
          continue next;
        }
        v = <String, dynamic>{};
      } else if (v is! Map<String, dynamic>) {
        throw ArgumentError(
          '${t.name}: "${path.take(i + 1).join(".")}" is ${_kind(v)}, not a map.',
        );
      }
      if (!mine.contains(v)) {
        v = <String, dynamic>{...v};
        mine.add(v);
        d[k] = v;
      }
      d = v;
    }
    final String k = path.last;
    final dynamic old = d[k];
    final dynamic v;
    switch (t) {
      case EnumFieldUpdateType.remove_:
        if (d.containsKey(k)) {
          d.remove(k);
          edits.add([path, "remove"]);
        }
        continue;
      case EnumFieldUpdateType.set_:
        v = UtilCopy.jsonableDeepCopy(u.value, depth: depth);
      case EnumFieldUpdateType.increment_:
        if (old != null && old is! num) {
          throw ArgumentError(
            '${t.name}: "${u.field}" is ${_kind(old)}, not a number.',
          );
        }
        v = _add(u, old ?? 0, u.value);
      case EnumFieldUpdateType.append_:
      case EnumFieldUpdateType.appendUnique_:
      case EnumFieldUpdateType.removeValues_:
        if (old == null && t == EnumFieldUpdateType.removeValues_) continue;
        if (old != null && old is! List) {
          throw ArgumentError(
            '${t.name}: "${u.field}" is ${_kind(old)}, not a list.',
          );
        }
        final List<dynamic> list = old ?? const [];
        if (t == EnumFieldUpdateType.removeValues_) {
          v = [
            for (final x in list)
              if (!UtilCompare.contains(u.values!, x)) x,
          ];
          if (v.length == list.length) continue;
        } else {
          final List<dynamic> more = [];
          final List<dynamic> now = [...list];
          for (final x in u.values!) {
            if (t == EnumFieldUpdateType.append_ ||
                !UtilCompare.contains(now, x)) {
              more.add(UtilCopy.jsonableDeepCopy(x, depth: depth + 1));
              now.add(more.last);
            }
          }
          if (old != null) {
            d[k] = now;
            if (more.isNotEmpty) edits.add([path, "append", more]);
            continue;
          }
          v = now;
        }
    }
    d[k] = v;
    edits.add([path, "set", v]);
  }
  return (top, edits);
}

num _add(FieldUpdate u, num a, num b) {
  final num r = a + b;
  // 64ビットからあふれると、符号が反対になる
  if (a is int && b is int && r is int && ((a ^ r) & (b ^ r)) < 0) {
    throw ArgumentError('increment_: "${u.field}" does not fit in 64 bits.');
  }
  return r;
}

/// ログに残した変更を、もう一度行う。[item] を書き換え、[edits] の値も使い回す。
/// 途中のマップが無いか null なら、空のマップを作る。
void applyEdits(Map<String, dynamic> item, List<dynamic> edits) {
  for (final e in edits) {
    final List<dynamic> path = e[0];
    Map<String, dynamic> d = item;
    for (int i = 0; i < path.length - 1; i++) {
      d = d[path[i]] ??= <String, dynamic>{};
    }
    final String k = path.last;
    switch (e[1]) {
      case "append":
        (d[k] as List).addAll(e[2]);
      case "set":
        d[k] = e[2];
      case "remove":
        d.remove(k);
      default:
        throw ArgumentError("Unknown change: ${e[1]}");
    }
  }
}
