# coding: utf-8
"""
ゆるい検索（searchText）の、言葉の分け方と点の付け方。

ディスクに関係しない純粋な処理だけを置く。delta_trace_db に同じ機能が入ったら、このファイルは不要になる。
辞書や形態素解析は使わない。Dart でも同じ結果になるように、文字の変換は自前の表で行う。
"""
import heapq
import math
import operator
import re
from typing import Any, Dict, List, Optional, Tuple

_HALF = "ｦｧｨｩｪｫｬｭｮｯｰｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜﾝ"
_FULL = "をぁぃぅぇぉゃゅょっーあいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわん"
_VOICED = dict(zip("ウカキクケコサシスセソタチツテトハヒフヘホ", "ヴガギグゲゴザジズゼゾダヂヅデドバビブベボ"))
_SEMI = dict(zip("ハヒフヘホ", "パピプペポ"))


def _tables() -> Tuple[Dict[int, str], Dict[str, str]]:
    one = {i: chr(i - 0xFEE0) for i in range(0xFF01, 0xFF5F)}  # 全角の英数字と記号
    one[0x3000] = " "
    one.update({i: chr(i - 0x60) for i in range(0x30A1, 0x30F7)})  # カタカナ → ひらがな
    one.update({ord(a): b for a, b in zip(_HALF, _FULL)})
    two = {}
    kata = {chr(ord(b) + 0x60) if "ぁ" <= b <= "ん" else b: a for a, b in zip(_HALF, _FULL)}
    for table, mark in ((_VOICED, "ﾞ"), (_SEMI, "ﾟ")):
        for a, b in table.items():
            two[kata[a] + mark] = chr(ord(b) - 0x60)
    return one, two


_ONE, _TWO = _tables()
_pairs = re.compile("[ｦ-ﾝ][ﾞﾟ]")


def normalize(s: str) -> str:
    """大文字と小文字、全角と半角、ひらがなとカタカナの違いを無くす。"""
    if s.isascii():
        return s.lower()
    s = _pairs.sub(lambda m: _TWO.get(m[0], m[0]), s)
    return s.translate(_ONE).lower().replace("ς", "σ")  # Python だけが、語の終わりの Σ を ς にする


_KATA = [(chr(i), chr(i - 0x60)) for i in range(0x30A1, 0x30F7)]
_has_kata = re.compile("[ァ-ヶ]")
_has_width = re.compile("[！-～　ｦ-ﾟ]")


def normalize_all(docs: List[str]) -> Tuple[List[str], str]:
    """
    [normalize(d) for d in docs] と、それを "\\0" でつなげたもの。
    1文字ずつ変換すると遅いので、つなげてまとめて置き換える。
    """
    s = "\0".join(docs)
    if not s.isascii():
        if _has_width.search(s):
            s = "\0".join(map(normalize, docs))
        elif _has_kata.search(s):
            for a, b in _KATA:
                s = s.replace(a, b)
    s = s.lower().replace("ς", "σ")
    out = s.split("\0")
    if len(out) != len(docs):  # 文字列の中に "\0" がある
        out = [normalize(d) for d in docs]
        s = "\0".join(out)
    return out, s


# 言葉の区切り。英数字は、delta_trace_db や 0.10.1 のような並びを1語にする
_LATIN = re.compile(r"[0-9a-z]+(?:[_.\-][0-9a-z]+)*")
_KANJI = "々〆㐀-䶿一-鿿豈-﫿"
_HIRA = "ぁ-ゟー"
_OKURI = "いきぎしちびみりえけげせてねべめれ"  # 漢字の間に入る送り仮名（取り消し、問い合わせ、受け付け）
_CHUNK = re.compile(f"[^\\s、。・，．「」『』（）()\\[\\]{{}}<>【】〈〉《》,;:!?\"'`/\\\\|=+*&^%$#@~…‥！？：；｜]+")
_GROUP = re.compile(r"[^\s|｜]+(?:[|｜][^\s|｜]+)+")
_TOKEN = re.compile(f"[0-9A-Za-z０-９Ａ-Ｚａ-ｚ_.\\-]+|[{_KANJI}]+[{_HIRA}]?|[ァ-ヺーｦ-ﾟ]{{2,}}|[^\\x00-\\x7f{_HIRA}{_KANJI}ァ-ヺーｦ-ﾟ０-９Ａ-Ｚａ-ｚ]+")
_COMPOUND = re.compile(f"[{_KANJI}]+(?:[{_OKURI}][{_KANJI}]+)+[{_OKURI}]?")
_ONE_KANJI = re.compile(f"[{_KANJI}]")
_WORD = 0.5  # 言葉の一部だけが見つかったとき、これより少なければ無関係とみなす
_LOOSE = 0.9  # 送り仮名か長音だけが違うとき


def _parts(text: str) -> List[str]:
    """文字列があるために、必ず必要な文字の組。"""
    return [text] if len(text) < 2 else [text[i:i + 2] for i in range(len(text) - 1)]


class Word:
    """
    探す言葉。そのまま見つからないときは、次の方法で似ているかどうかを調べる。
    loose は、送り仮名の有無（取消と取り消し）か、終わりの長音（サーバーとサーバ）だけが違うもの。
    grams は文字の組。stem は送り仮名を除いた漢字1文字（「消し」と「消す」を近いとみなす）。
    """
    __slots__ = ("text", "grams", "stem", "phrase", "loose", "kanji")

    def __init__(self, text: str, size: int, phrase: bool = False, stem: Optional[str] = None):
        self.text = text
        self.stem = stem
        self.phrase = phrase  # 文章の中の並びそのもの
        self.grams = () if phrase or len(text) <= size else tuple(
            dict.fromkeys(text[i:i + size] for i in range(len(text) - size + 1)))
        self.kanji = ""
        self.loose = None
        if _COMPOUND.fullmatch(text) or re.fullmatch(f"[{_KANJI}]{{2,4}}", text):
            kanji = "".join(_ONE_KANJI.findall(text))
            if len(kanji) <= 4:
                self.kanji = kanji
                self.loose = re.compile(f"[{_OKURI}]?".join(kanji) + f"(?<!{text})")
        elif len(text) > 2 and text[-1] == "ー" and not phrase:
            self.loose = re.compile(re.escape(text[:-1]) + "(?!ー)")

    def match(self, doc: str) -> float:
        """0（無い）から 1（そのままある）。"""
        if self.text in doc:
            return 1.0
        if self.loose is not None and self.loose.search(doc):
            return _LOOSE
        if self.stem is not None:
            return 0.5 if self.stem in doc else 0.0
        if not self.grams:
            return 0.0
        c = sum([g in doc for g in self.grams]) / len(self.grams)
        return 0.8 * c if c >= _WORD else 0.0

    def match_all(self, docs: List[str], joined: str) -> Optional[List[float]]:
        """[match(d) for d in docs]。どれも 0 なら None。joined は、docs を "\\0" でつなげたもの。"""
        t = self.text
        if self.loose is None or not self.loose.search(joined):
            if self.stem is not None:
                near = self.stem in joined
            else:
                near = bool(self.grams) and sum([g in joined for g in self.grams]) >= _WORD * len(self.grams)
            if not near:
                return [1.0 if t in d else 0.0 for d in docs] if t in joined else None
        return [self.match(d) for d in docs]

    def strict(self, doc: str) -> bool:
        """履歴を探すときの判定。英数字は名前や番号のことが多いので、似ているだけのものは含めない。"""
        return self.text in doc if self.text.isascii() else self.match(doc) > 0

    def flat(self) -> List["Word"]:
        return [self]

    def may(self, has) -> bool:
        """has(文字か、2文字の組) が、ある文章の集まりに含まれるかを返すとき、match が 0 でない文章があり得るか。"""
        if all(map(has, _parts(self.text))):
            return True
        if self.loose is not None and all(map(has, self.kanji or _parts(self.text[:-1]))):
            return True
        if self.stem is not None:
            return has(self.stem)
        return bool(self.grams) and sum([all(map(has, _parts(g))) for g in self.grams]) >= _WORD * len(self.grams)


class Group:
    """「取り消し|undo|キャンセル」のように、同じ意味として扱う言葉。一番近いものの点になる。"""
    __slots__ = ("alts",)
    phrase, stem = False, None

    def __init__(self, alts: List[Tuple[str, List[Word]]]):
        self.alts = alts  # (そのままの文字列, それを分けた言葉)

    @property
    def text(self) -> str:
        return "|".join(t for t, _ in self.alts)

    def match(self, doc: str) -> float:
        best = 0.0
        for t, ws in self.alts:
            x = 1.0 if t in doc else sum([w.match(doc) for w in ws]) / len(ws)
            if x > best:
                best = x
        return best

    def match_all(self, docs: List[str], joined: str) -> Optional[List[float]]:
        return [self.match(d) for d in docs] if any(
            w.match_all([joined], joined) is not None for w in self.flat()) else None

    def strict(self, doc: str) -> bool:
        return any(t in doc or all(w.strict(doc) for w in ws if not w.phrase) for t, ws in self.alts)

    def flat(self) -> List[Word]:
        return [w for _, ws in self.alts for w in ws]

    def may(self, has) -> bool:
        return any(w.may(has) for w in self.flat())


def words(text: str) -> List[Any]:
    """
    文章を、探す言葉（Word か Group）に分ける。日本語は言葉の間に空白が無いので、文字の種類で分ける。
    漢字の並び、カタカナの並び、英数字の並びを1語とし、助詞などのひらがなは捨てる。
    """
    out: Dict[str, Any] = {}

    def group(m) -> str:
        alts = [(normalize(a), ws) for a in re.split("[|｜]", m[0]) if (ws := words(a))]
        if len(alts) > 1:
            g = Group(alts)
            out.setdefault(g.text, g)
            return " "
        return m[0]

    text = _GROUP.sub(group, text)

    def add(w: str, size: int, phrase: bool = False, stem: Optional[str] = None) -> None:
        if w not in out:
            out[w] = Word(w, size, phrase, stem)

    for chunk in _CHUNK.findall(_pairs.sub(lambda m: chr(ord(_TWO[m[0]]) + 0x60) if m[0] in _TWO else m[0], text)):
        chunk = chunk.strip(".-_")
        whole = normalize(chunk)
        if not whole:
            continue
        n = len(out)
        # カタカナは、ひらがなに変換する前に見分ける
        for m in _TOKEN.finditer(chunk):
            w = normalize(m[0])
            if w[0].isascii():
                for x in _LATIN.findall(w):
                    add(x, 3)
                continue
            if re.fullmatch(f"[{_KANJI}]+[{_HIRA}]", w):
                if len(w) == 2:
                    add(w, 2, stem=w[0])
                    continue
                w = w[:-1]  # 漢字が2文字以上なら、送り仮名は要らない
            add(w, 2)
        if len(out) == n and whole not in out:  # ひらがなだけの言葉
            if not whole.isascii():
                add(whole, 2)
        elif len(out) - n > 1:
            for m in _COMPOUND.finditer(whole):
                add(m[0], 2, True)
            add(whole, 2, True)  # 並びのまま見つかれば、より近い
    return list(out.values())


def collect_text(value: Any, out: List[str]) -> None:
    """値の中の文字列を全て集める。"""
    if type(value) is str:
        out.append(value)
    elif type(value) is dict:
        for v in value.values():
            t = type(v)
            if t is str:
                out.append(v)
            elif t is dict or t is list:
                collect_text(v, out)
    elif type(value) is list:
        for v in value:
            collect_text(v, out)


class TextSearch:
    """
    1回の検索。要素を順に add し、最後に ranked を呼ぶ。
    df は、その言葉をそのまま（送り仮名などの違いは除いて）含む要素の数。
    点は 0 より大きく 1 以下で、全ての言葉がそのままあれば 1。多くの要素にある言葉は、点への影響が小さい。
    """

    def __init__(self, text: str):
        self.words = words(text)
        self.count = 0  # 調べた要素の数。言葉が無いと分かっていて飛ばした要素も、呼び出し側が加える
        self.df = [0] * len(self.words)
        self.found: List[Tuple[Tuple[float, ...], int]] = []  # (言葉ごとの一致, 文字列の長さ)
        self._none = [0.0]

    def add(self, docs: List[str], sign: bool = False) -> Tuple[List[int], Optional[bytes]]:
        """
        要素の文字列（要素ごとに1つ）を加える。言葉が1つでも見つかった要素の位置を返す。
        sign が True なら、docs の印も返す。
        """
        self.count += len(docs)
        docs, joined = normalize_all(docs)
        mark = signature(joined) if sign else None
        columns = [w.match_all(docs, joined) for w in self.words]
        if not any(columns):
            return [], mark
        for k, c in enumerate(columns):
            if c:
                self.df[k] += sum([x >= _LOOSE for x in c])
        rows = list(zip(*(c or self._none * len(docs) for c in columns)))
        out = [i for i, m in enumerate(rows) if any(m)]
        self.found += [(rows[i], len(docs[i])) for i in out]
        return out, mark

    def ranked(self, limit: Optional[int] = None) -> List[Tuple[int, float]]:
        """見つかった要素の (そのうちの何番目か, 点) を、点の高い順に limit 件まで返す。同点なら、文字列の短い順。"""
        weight = [math.log(1 + (self.count + 1) / (d + 1)) for d in self.df]
        total = sum(weight) or 1.0
        score = {m: round(sum(w * x for w, x in zip(weight, m)) / total, 4) for m in {m for m, _ in self.found}}
        rows = [(-score[m], n, i) for i, (m, n) in enumerate(self.found)]
        if limit is not None and limit * 10 < len(rows):
            rows = heapq.nsmallest(limit, rows)
        else:
            rows = sorted(rows)[:limit]
        return [(i, -x) for x, _, i in rows]


# ---------------------------------------------------------------- 塊の印
SIGN_BITS = 1 << 18  # 印の大きさの上限


def signature(joined: str) -> bytes:
    """
    文章の集まりにある、文字と2文字の組の印（ブルームフィルタ）。
    印に無ければ、その文字の組は必ず無い。印にあっても、無いことがある。
    """
    found = set(map(operator.add, joined, joined[1:]))
    one = set(joined)
    n = 256
    while n < 8 * (len(found) + len(one)) and n < SIGN_BITS:
        n *= 2
    bits = bytearray(n // 8)
    n -= 1
    for p in (*[ord(p[0]) * 40503 + ord(p[1]) for p in found], *[ord(c) * 40503 for c in one]):
        k = p & n
        bits[k >> 3] |= 1 << (k & 7)
        k = p * 2654435761 >> 15 & n
        bits[k >> 3] |= 1 << (k & 7)
    return bytes(bits)


def may_match(ws: List[Any], mark: bytes) -> bool:
    """印を付けた文章の集まりに、言葉が見つかる文章があり得るか。"""
    n = len(mark) * 8 - 1

    def has(p: str) -> bool:
        p = ord(p[0]) * 40503 + (ord(p[1]) if len(p) > 1 else 0)
        return all([mark[k >> 3] >> (k & 7) & 1 for k in (p & n, p * 2654435761 >> 15 & n)])

    return any(w.may(has) for w in ws)


def around(s: str, ws: List[Word], size: int) -> Tuple[int, int]:
    """長い文字列の中で、言葉が一番多く集まっている範囲（始め, 終わり）。言葉が無ければ先頭。"""
    doc = normalize(s)
    at = []
    for k, w in ((k, w) for k, x in enumerate(ws) for w in x.flat()):
        m = w.loose.search(doc) if w.loose is not None and w.text not in doc else None
        if m is not None:
            at.append((m.start(), k, _LOOSE))
            continue
        for t in (w.text, *([w.stem] if w.stem else w.grams)):
            i = doc.find(t)
            while i >= 0 and len(at) < 1000:
                at.append((i, k, 1.0 if t is w.text else 0.1))
                i = doc.find(t, i + 1)
            if at and at[-1][1] == k and t is w.text:
                break
    if not at:
        return 0, size
    at.sort()
    best, start = -1.0, 0
    for i, _, _ in at:
        found: Dict[int, float] = {}
        for j, k, x in at:
            if i <= j < i + size * 3 // 4:
                found[k] = max(found.get(k, 0.0), x)
        if sum(found.values()) > best:
            best, start = sum(found.values()), i
    start = max(0, start - size // 4)
    return (0, size) if start < 40 else (start, start + size)
