/// ゆるい検索（searchText）の、言葉の分け方と点の付け方。Python 版と同じ点になる。
///
/// 結果は、delta_trace_db の util_text と同じ。ここにあるのは、言葉があり得ない塊を読まずに飛ばすこと、
/// 速く調べること、履歴を探すことのために、言葉ごとの情報を増やしたもの。
library;

import 'dart:math' as math;
import 'dart:typed_data';

import 'package:delta_trace_db/src/db/util_text.dart' show maxTextLength;

const String _half = "ｦｧｨｩｪｫｬｭｮｯｰｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜﾝ";
const String _full = "をぁぃぅぇぉゃゅょっーあいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわん";
const String _voicedHalf = "ｳｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾊﾋﾌﾍﾎ";
const String _voicedFull = "ゔがぎぐげござじずぜぞだぢづでどばびぶべぼ";
const String _semiHalf = "ﾊﾋﾌﾍﾎ";
const String _semiFull = "ぱぴぷぺぽ";
const String _kanji = "々〆㐀-䶿一-鿿豈-﫿";
const String _hira = "ぁ-ゟー";

/// 漢字の間に入る送り仮名（取り消し、問い合わせ、受け付け）。
const String _okuri = "いきぎしちびみりえけげせてねべめれ";

/// 1文字ずつの変換: 全角の英数字と記号、全角の空白、カタカナ、半角カナ。U+3000 から後ろだけにある。
final Uint16List _one = () {
  final t = Uint16List(0x10000);
  for (int i = 0; i < t.length; i++) {
    t[i] = i;
  }
  for (int i = 0xFF01; i < 0xFF5F; i++) {
    t[i] = i - 0xFEE0;
  }
  t[0x3000] = 0x20;
  for (int i = 0x30A1; i < 0x30F7; i++) {
    t[i] = i - 0x60;
  }
  for (int i = 0; i < _half.length; i++) {
    t[_half.codeUnitAt(i)] = _full.codeUnitAt(i);
  }
  return t;
}();

/// 濁点と半濁点の付いた半角カナの変換。
final Map<String, String> _two = {
  for (int i = 0; i < _voicedHalf.length; i++)
    "${_voicedHalf[i]}ﾞ": _voicedFull[i],
  for (int i = 0; i < _semiHalf.length; i++) "${_semiHalf[i]}ﾟ": _semiFull[i],
};

final RegExp _pairs = RegExp("[ｦ-ﾝ][ﾞﾟ]");

/// 英数字の並び。delta_trace_db や 0.10.1 のような並びを1語にする。
final RegExp _latin = RegExp(r"[0-9a-z]+(?:[_.\-][0-9a-z]+)*");
final RegExp _chunk = RegExp(
  "[^\\s、。・，．「」『』（）()\\[\\]{}<>【】〈〉《》,;:!?\"'`/\\\\|=+*&^%\$#@~…‥！？：；｜]+",
  unicode: true,
);
final RegExp _token = RegExp(
  "[0-9A-Za-z０-９Ａ-Ｚａ-ｚ_.\\-]+|[$_kanji]+[$_hira]?|[ァ-ヺーｦ-ﾟ]{2,}"
  "|[^\\x00-\\x7f$_hira$_kanjiァ-ヺーｦ-ﾟ０-９Ａ-Ｚａ-ｚ]+",
  unicode: true,
);
final RegExp _okurigana = RegExp("^[$_kanji]+[$_hira]\$", unicode: true);
final RegExp _space = RegExp(r"\s+");
final RegExp _bar = RegExp("[|｜]");

/// 漢字の並びの途中からは調べない。調べると、漢字だけの長い文章で、時間が長さの2乗になる。
final RegExp _compound = RegExp(
  "(?<![$_kanji])[$_kanji]+(?:[$_okuri][$_kanji]+)+[$_okuri]?",
  unicode: true,
);
final RegExp _joined = RegExp(
  "^(?:[$_kanji]+(?:[$_okuri][$_kanji]+)+[$_okuri]?|[$_kanji]{2,4})\$",
  unicode: true,
);
final RegExp _oneKanji = RegExp("[$_kanji]", unicode: true);

const double _word = 0.5; // 言葉の一部だけが見つかったとき、これより少なければ無関係とみなす
const double _loosePoint = 0.9; // 送り仮名か長音だけが違うとき

bool _isAscii(String s) {
  for (int i = 0; i < s.length; i++) {
    if (s.codeUnitAt(i) > 0x7F) return false;
  }
  return true;
}

/// 大文字と小文字、全角と半角、ひらがなとカタカナの違いを無くす。
String normalize(String s) {
  bool ascii = true, wide = false;
  for (int i = 0; i < s.length; i++) {
    final int c = s.codeUnitAt(i);
    if (c > 0x7F) ascii = false;
    if (c >= 0xFF00) {
      wide = true;
      break;
    }
  }
  if (ascii && !wide) return s.toLowerCase();
  if (wide) s = s.replaceAllMapped(_pairs, (m) => _two[m[0]] ?? m[0]!);
  final units = Uint16List(s.length);
  bool sigma = false;
  for (int i = 0; i < units.length; i++) {
    final int c = units[i] = _one[s.codeUnitAt(i)];
    if (c == 0x3A3 || c == 0x3C2) sigma = true;
  }
  s = String.fromCharCodes(units).toLowerCase();
  // 言語によって違う、語の終わりの Σ の小文字を揃える
  return sigma ? s.replaceAll("ς", "σ") : s;
}

/// 文字か、2文字の組が、ある文章の集まりに含まれるか。
typedef Has = bool Function(String part);

/// 文字列があるために、必ず必要な文字の組。
Iterable<String> _parts(String text) sync* {
  final List<int> r = text.runes.toList();
  if (r.length < 2) yield text;
  for (int i = 0; i + 1 < r.length; i++) {
    yield String.fromCharCodes(r, i, i + 2);
  }
}

/// 探すもの。1つの言葉か、同じ意味として扱う言葉の組。
abstract class Target {
  String get text;

  /// 0（無い）から 1（そのままある）。
  double match(String doc);

  /// 履歴を探すときの判定。英数字は名前や番号のことが多いので、似ているだけのものは含めない。
  bool strict(String doc);

  /// [has] が、ある文章の集まりに含まれるかを返すとき、[match] が 0 でない文章があり得るか。
  bool may(Has has);

  bool get isPhrase => false;
}

/// 探す言葉。そのまま見つからないときは、送り仮名の有無（取消と取り消し）か終わりの長音
/// （サーバーとサーバ）だけが違うもの [loose]、文字の組 [grams]、送り仮名を除いた漢字1文字 [stem] で、
/// 似ているかどうかを調べる。
class Word extends Target {
  @override
  final String text;
  final List<String> grams;
  final String? stem;
  final String kanji;
  final RegExp? loose;
  @override
  final bool isPhrase;

  Word._(
    this.text,
    this.grams,
    this.stem,
    this.kanji,
    this.loose,
    this.isPhrase,
  );

  factory Word(String text, int size, {bool isPhrase = false, String? stem}) {
    String kanji = "";
    RegExp? loose;
    if (_joined.hasMatch(text)) {
      final k = [for (final m in _oneKanji.allMatches(text)) m[0]!];
      if (k.length <= 4) {
        kanji = k.join();
        loose = RegExp("${k.join("[$_okuri]?")}(?<!$text)", unicode: true);
      }
    } else if (!isPhrase && text.runes.length > 2 && text.endsWith("ー")) {
      final String base = text.substring(0, text.length - 1);
      loose = RegExp("${RegExp.escape(base)}(?!ー)");
    }
    return Word._(
      text,
      isPhrase ? const [] : _grams(text, size),
      stem,
      kanji,
      loose,
      isPhrase,
    );
  }

  static List<String> _grams(String text, int size) {
    final List<int> r = text.runes.toList();
    if (r.length <= size) return const [];
    return {
      for (int i = 0; i + size <= r.length; i++)
        String.fromCharCodes(r, i, i + size),
    }.toList();
  }

  @override
  double match(String doc) {
    if (doc.contains(text)) return 1;
    if (loose != null && loose!.hasMatch(doc)) return _loosePoint;
    if (stem != null) return doc.contains(stem!) ? 0.5 : 0;
    if (grams.isEmpty) return 0;
    int n = 0;
    for (final g in grams) {
      if (doc.contains(g)) n++;
    }
    final double c = n / grams.length;
    return c >= _word ? 0.8 * c : 0;
  }

  @override
  bool strict(String doc) =>
      _isAscii(text) ? doc.contains(text) : match(doc) > 0;

  @override
  bool may(Has has) {
    if (_parts(text).every(has)) return true;
    if (loose != null) {
      final need = kanji.isEmpty
          ? _parts(text.substring(0, text.length - 1))
          : kanji.runes.map(String.fromCharCode);
      if (need.every(has)) return true;
    }
    if (stem != null) return has(stem!);
    if (grams.isEmpty) return false;
    return grams.where((g) => _parts(g).every(has)).length >=
        _word * grams.length;
  }
}

/// 「取り消し|undo|キャンセル」のように、同じ意味として扱う言葉。一番近いものの点になる。
class WordGroup extends Target {
  /// そのままの文字列と、それを分けた言葉。
  final List<(String, List<Target>)> alternatives;

  WordGroup(this.alternatives);

  @override
  String get text => alternatives.map((a) => a.$1).join("|");

  @override
  double match(String doc) {
    double best = 0;
    for (final (t, ws) in alternatives) {
      double x = 1;
      if (!doc.contains(t)) {
        x = 0;
        for (final w in ws) {
          x += w.match(doc);
        }
        x /= ws.length;
      }
      if (x > best) best = x;
    }
    return best;
  }

  @override
  bool strict(String doc) => alternatives.any(
    (a) => doc.contains(a.$1) || a.$2.every((w) => w.isPhrase || w.strict(doc)),
  );

  @override
  bool may(Has has) => alternatives.any((a) => a.$2.any((w) => w.may(has)));
}

/// 両端の「.」「-」「_」を除く。正規表現で除くと、これらが長く続く文章で、時間が長さの2乗になる。
String _trim(String s) {
  bool mark(int c) => c == 0x2E || c == 0x2D || c == 0x5F;
  int from = 0, to = s.length;
  while (from < to && mark(s.codeUnitAt(from))) {
    from++;
  }
  while (from < to && mark(s.codeUnitAt(to - 1))) {
    to--;
  }
  return s.substring(from, to);
}

/// 文章を、探す言葉に分ける。日本語は言葉の間に空白が無いので、文字の種類で分ける。
/// 漢字の並び、カタカナの並び、英数字の並びを1語とし、助詞などのひらがなは捨てる。
List<Target> splitWords(String text) {
  final Map<String, Target> out = {};
  void add(String w, int size, {bool isPhrase = false, String? stem}) =>
      out.putIfAbsent(w, () => Word(w, size, isPhrase: isPhrase, stem: stem));

  // 「a|b」の並びを取り出す。正規表現で探すと、長い文章で時間が長さの2乗になる
  final List<String> rest = [];
  for (final String part in text.split(_space)) {
    List<String> run = [];
    for (final String a in [...part.split(_bar), ""]) {
      if (a.isNotEmpty) {
        run.add(a);
        continue;
      }
      // 空の部分で、並びが切れる
      final List<(String, List<Target>)> alternatives = [];
      if (run.length > 1) {
        for (final String b in run) {
          final ws = splitWords(b);
          if (ws.isNotEmpty) alternatives.add((normalize(b), ws));
        }
      }
      if (alternatives.length > 1) {
        final g = WordGroup(alternatives);
        out.putIfAbsent(g.text, () => g);
      } else {
        rest.addAll(run);
      }
      run = [];
    }
  }
  final String joined = rest.join(" ").replaceAllMapped(_pairs, (m) {
    final String? c = _two[m[0]];
    return c == null ? m[0]! : String.fromCharCode(c.codeUnitAt(0) + 0x60);
  });
  for (final c in _chunk.allMatches(joined)) {
    final String chunk = _trim(c[0]!);
    final String whole = normalize(chunk);
    if (whole.isEmpty) continue;
    final int n = out.length;
    // カタカナは、ひらがなに変換する前に見分ける
    for (final m in _token.allMatches(chunk)) {
      String w = normalize(m[0]!);
      if (w.codeUnitAt(0) <= 0x7F) {
        for (final x in _latin.allMatches(w)) {
          add(x[0]!, 3);
        }
        continue;
      }
      if (_okurigana.hasMatch(w)) {
        if (w.length == 2) {
          add(w, 2, stem: w[0]);
          continue;
        }
        w = w.substring(0, w.length - 1); // 漢字が2文字以上なら、送り仮名は要らない
      }
      add(w, 2);
    }
    if (out.length == n && !out.containsKey(whole)) {
      if (!_isAscii(whole)) add(whole, 2); // ひらがなだけの言葉
    } else if (out.length - n > 1) {
      for (final m in _compound.allMatches(whole)) {
        add(m[0]!, 2, isPhrase: true);
      }
      add(whole, 2, isPhrase: true); // 並びのまま見つかれば、より近い
    }
  }
  return out.values.toList();
}

/// 値の中の文字列を全て集める。
void collectText(dynamic value, List<String> out) {
  if (value is String) {
    out.add(value);
  } else if (value is Map) {
    for (final v in value.values) {
      collectText(v, out);
    }
  } else if (value is List) {
    for (final v in value) {
      collectText(v, out);
    }
  }
}

/// 探す文章が長すぎるときのエラーメッセージ。長さの上限は delta_trace_db と同じ。
String? tooLong(String text) => text.runes.length > maxTextLength
    ? "text must be $maxTextLength characters or less."
    : null;

/// 1回の検索。要素を順に [add] し、最後に [ranked] を呼ぶ。
/// 点は 0 より大きく 1 以下で、全ての言葉がそのままあれば 1。多くの要素にある言葉は、点への影響が小さい。
class TextSearch {
  final List<Target> words;

  /// 調べた要素の数。言葉が無いと分かっていて飛ばした要素も、呼び出し側が加える。
  int count = 0;
  final List<int> _df; // その言葉をそのまま（送り仮名などの違いは除いて）含む要素の数
  final List<Float64List> _found = []; // 言葉ごとの一致
  final List<int> _sizes = []; // 文字列の長さ

  TextSearch(String text) : this._(splitWords(text));

  TextSearch._(this.words) : _df = List.filled(words.length, 0);

  /// 要素の文字列を加える。言葉が1つでも見つかれば true を返す。
  bool add(String text) {
    count++;
    final String doc = normalize(text);
    Float64List? m;
    for (int i = 0; i < words.length; i++) {
      final double x = words[i].match(doc);
      if (x == 0) continue;
      (m ??= Float64List(words.length))[i] = x;
      if (x >= _loosePoint) _df[i]++;
    }
    if (m == null) return false;
    _found.add(m);
    _sizes.add(doc.runes.length);
    return true;
  }

  /// 見つかった要素の (そのうちの何番目か, 点) を、点の高い順に返す。同点なら、文字列の短い順。
  List<(int, double)> ranked() {
    final List<double> weight = [
      for (final d in _df) math.log(1 + (count + 1) / (d + 1)),
    ];
    double total = 0;
    for (final w in weight) {
      total += w;
    }
    final scores = Float64List(_found.length);
    for (int i = 0; i < scores.length; i++) {
      double s = 0;
      for (int k = 0; k < weight.length; k++) {
        s += weight[k] * _found[i][k];
      }
      scores[i] = double.parse((s / total).toStringAsFixed(4));
    }
    final order = List<int>.generate(scores.length, (i) => i)
      ..sort((a, b) {
        int c = scores[b].compareTo(scores[a]);
        if (c == 0) c = _sizes[a].compareTo(_sizes[b]);
        return c != 0 ? c : a.compareTo(b);
      });
    return [for (final i in order) (i, scores[i])];
  }
}

// ---------------------------------------------------------------- 塊の印
const int _signBits = 1 << 18; // 印の大きさの上限

/// 文章の集まりにある、文字と2文字の組の印（ブルームフィルタ）。[docs] は [normalize] の後のもの。
/// 印に無ければ、その文字の組は必ず無い。印にあっても、無いことがある。Python 版と同じ印になる。
Uint8List signature(Iterable<String> docs) {
  final Set<int> found = {};
  int last = -1;
  for (final doc in docs) {
    if (last >= 0) {
      found.add(last * 40503); // 文章の境目は "\0" でつなぐ
      found.add(0);
      last = 0;
    }
    for (final int r in doc.runes) {
      found.add(r * 40503);
      if (last >= 0) found.add(last * 40503 + r);
      last = r;
    }
    if (last < 0) last = 0;
  }
  int n = 256;
  while (n < 8 * found.length && n < _signBits) {
    n *= 2;
  }
  final bits = Uint8List(n ~/ 8);
  n--;
  for (final p in found) {
    int k = p & n;
    bits[k >> 3] |= 1 << (k & 7);
    k = p * 2654435761 >> 15 & n;
    bits[k >> 3] |= 1 << (k & 7);
  }
  return bits;
}

/// 印を付けた文章の集まりに、言葉が見つかる文章があり得るか。
bool mayMatch(List<Target> words, Uint8List mark) {
  final int n = mark.length * 8 - 1;
  bool has(String part) {
    final r = part.runes.toList();
    final int p = r[0] * 40503 + (r.length > 1 ? r[1] : 0);
    int k = p & n;
    if (mark[k >> 3] >> (k & 7) & 1 == 0) return false;
    k = p * 2654435761 >> 15 & n;
    return mark[k >> 3] >> (k & 7) & 1 == 1;
  }

  return words.any((w) => w.may(has));
}
