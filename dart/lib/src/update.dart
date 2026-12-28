/// 要素の一部だけの更新（patch）。
///
/// ディスクに関係しない純粋な処理だけを置く。delta_trace_db に同じ機能が入ったら、このファイルは不要になる。
library;

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db/src/db/util_non_finite.dart';
import 'package:delta_trace_db/src/query/util_compare.dart';
import 'package:file_state_manager/file_state_manager.dart';

/// (en) The types of FieldUpdate.
///
/// (ja) FieldUpdate の種類です。
enum EnumFieldUpdateType {
  set_, // write the value.
  remove_, // remove the field.
  increment_, // add to the number.
  append_, // add values to the end of the list.
  appendUnique_, // add only the values that the list does not have.
  removeValues_, // remove all equal values from the list.
}

/// (en) A change of one field, used by the patch and patchOne queries.
/// Other fields, and other values in the same list or map, are not touched.
///
/// (ja) patch と patchOne のクエリで使う、1つの項目の変更です。
/// 他の項目や、同じリストやマップの中の他の値には触れません。
class FieldUpdate extends CloneableFile {
  static const String className = "FieldUpdate";
  static const String version = "1";

  final EnumFieldUpdateType type;
  final String field;
  final dynamic value;
  final List<dynamic>? values;

  /// * [type] : The type of the change.
  /// * [field] : The field name. Nested fields can be specified with "."
  /// (e.g. address.city). Maps on the way are created if they are missing or
  /// null (set_, increment_, append_, appendUnique_).
  /// * [value] : For set_ and increment_ (a number).
  /// * [values] : For append_, appendUnique_ and removeValues_.
  /// Always a list, even for one value.
  ///
  /// Throws on [ArgumentError] if the arguments are invalid.
  FieldUpdate(this.type, this.field, {this.value, this.values}) {
    final String name = "FieldUpdate(${type.name})";
    if (field.split(".").any((k) => k.isEmpty)) {
      throw ArgumentError("$name: field must be a field name.");
    }
    if (_needsValues(type)) {
      if (values == null) {
        throw ArgumentError(
          '$name: "values" (a list) is required for "$field".',
        );
      }
      if (value != null) {
        throw ArgumentError(
          '$name: use "values" (a list), not "value", for "$field".',
        );
      }
    } else if (values != null) {
      throw ArgumentError('$name: use "value", not "values", for "$field".');
    }
    if (type == EnumFieldUpdateType.increment_ && value is! num) {
      throw ArgumentError(
        '$name: "value" (a number) is required for "$field".',
      );
    }
  }

  static bool _needsValues(EnumFieldUpdateType type) =>
      type == EnumFieldUpdateType.append_ ||
      type == EnumFieldUpdateType.appendUnique_ ||
      type == EnumFieldUpdateType.removeValues_;

  /// (en) Restore this object from the dictionary.
  ///
  /// (ja) このオブジェクトを辞書から復元します。
  ///
  /// * [src] : A dictionary made with toDict of this class.
  factory FieldUpdate.fromDict(Map<String, dynamic> src) {
    final EnumFieldUpdateType? type = EnumFieldUpdateType.values
        .where((e) => e.name == src["type"])
        .firstOrNull;
    if (type == null) {
      throw ArgumentError(
        "FieldUpdate.type must be one of "
        "${EnumFieldUpdateType.values.map((e) => e.name).join(", ")}.",
      );
    }
    final dynamic field = src["field"], values = src["values"];
    if (type == EnumFieldUpdateType.set_ && !src.containsKey("value")) {
      // 書き忘れで null が入るのを防ぐ
      throw ArgumentError(
        'FieldUpdate(set_): "value" is required for "$field".',
      );
    }
    return FieldUpdate(
      type,
      field is String ? field : "",
      value: UtilNonFinite.decode(src["value"]),
      values: values is List ? UtilNonFinite.decode(values) : null,
    );
  }

  @override
  Map<String, dynamic> toDict() => {
    "className": className,
    "version": version,
    "type": type.name,
    "field": field,
    if (_needsValues(type))
      "values": UtilNonFinite.encode(values)
    else if (type != EnumFieldUpdateType.remove_)
      "value": UtilNonFinite.encode(value),
  };

  @override
  FieldUpdate clone() => FieldUpdate.fromDict(toDict());
}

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
    final int depth = path.length;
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
