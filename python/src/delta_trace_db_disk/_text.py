# coding: utf-8
"""
ゆるい検索（searchText）の、言葉の分け方と点の付け方。

ディスクに関係しない純粋な処理だけを置く。delta_trace_db に同じ機能が入ったら、このファイルは不要になる。
辞書や形態素解析は使わない。Dart でも同じ結果になるように、文字の変換は自前の表で行う。
"""
import math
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


def normalize_all(docs: List[str]) -> List[str]:
    """[normalize(d) for d in docs] と同じ。1文字ずつ変換すると遅いので、つなげてまとめて置き換える。"""
    s = "\0".join(docs)
    if not s.isascii():
        if _has_width.search(s):
            return [normalize(d) for d in docs]
        if _has_kata.search(s):
            for a, b in _KATA:
                s = s.replace(a, b)
    out = s.lower().replace("ς", "σ").split("\0")
    return out if len(out) == len(docs) else [normalize(d) for d in docs]


# 言葉の区切り。英数字は、delta_trace_db や 0.10.1 のような並びを1語にする
_LATIN = re.compile(r"[0-9a-z]+(?:[_.\-][0-9a-z]+)*")
_KANJI = "々〆㐀-䶿一-鿿豈-﫿"
_HIRA = "ぁ-ゟー"
_CHUNK = re.compile(f"[^\\s、。・，．「」『』（）()\\[\\]{{}}<>【】〈〉《》,;:!?\"'`/\\\\|=+*&^%$#@~…‥！？：；]+")
_WORD = 0.5  # 言葉の一部だけが見つかったとき、これより少なければ無関係とみなす


class Word:
    """
    探す言葉。そのまま見つからないときは、次の方法で似ているかどうかを調べる。
    grams は文字の組。stem は送り仮名を除いた漢字1文字（「消し」と「消す」を近いとみなす）。
    """
    __slots__ = ("text", "grams", "stem", "phrase")

    def __init__(self, text: str, size: int, phrase: bool = False, stem: Optional[str] = None):
        self.text = text
        self.stem = stem
        self.phrase = phrase  # 文章の中の並びそのもの
        self.grams = () if phrase or len(text) <= size else tuple(
            dict.fromkeys(text[i:i + size] for i in range(len(text) - size + 1)))

    def match(self, doc: str) -> float:
        """0（無い）から 1（そのままある）。"""
        if self.text in doc:
            return 1.0
        if self.stem is not None:
            return 0.5 if self.stem in doc else 0.0
        if not self.grams:
            return 0.0
        c = sum(g in doc for g in self.grams) / len(self.grams)
        return 0.8 * c if c >= _WORD else 0.0


def words(text: str) -> List[Word]:
    """
    文章を、探す言葉に分ける。日本語は言葉の間に空白が無いので、文字の種類で分ける。
    漢字の並び、カタカナの並び、英数字の並びを1語とし、助詞などのひらがなは捨てる。
    """
    out: Dict[str, Word] = {}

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
        for m in re.finditer(f"[0-9A-Za-z０-９Ａ-Ｚａ-ｚ_.\\-]+|[{_KANJI}]+[{_HIRA}]?|[ァ-ヺーｦ-ﾟ]{{2,}}|[^\\x00-\\x7f{_HIRA}{_KANJI}ァ-ヺーｦ-ﾟ０-９Ａ-Ｚａ-ｚ]+",
                             chunk):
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
            add(whole, 2, True)  # 並びのまま見つかれば、より近い
    return list(out.values())


def collect_text(value: Any, out: List[str]) -> None:
    """値の中の文字列を全て集める。"""
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            collect_text(v, out)
    elif isinstance(value, list):
        for v in value:
            collect_text(v, out)


class TextSearch:
    """
    1回の検索。要素を順に add し、最後に ranked を呼ぶ。
    df は、その言葉をそのまま含む要素の数。
    点は 0 より大きく 1 以下で、全ての言葉がそのままあれば 1。多くの要素にある言葉は、点への影響が小さい。
    """

    def __init__(self, text: str):
        self.words = words(text)
        self.count = 0
        self.df = [0] * len(self.words)
        self.found: List[Tuple[List[float], int]] = []  # (言葉ごとの一致, 文字列の長さ)

    def add(self, docs: List[str]) -> List[int]:
        """要素の文字列（要素ごとに1つ）を加える。言葉が1つでも見つかった要素の位置を返す。"""
        self.count += len(docs)
        out = []
        for i, doc in enumerate(normalize_all(docs)):
            m = [w.match(doc) for w in self.words]
            if not any(m):
                continue
            for k, x in enumerate(m):
                if x == 1.0:
                    self.df[k] += 1
            self.found.append((m, len(doc)))
            out.append(i)
        return out

    def ranked(self) -> List[Tuple[int, float]]:
        """見つかった要素の (そのうちの何番目か, 点) を、点の高い順に返す。同点なら、文字列の短い順。"""
        weight = [math.log(1 + (self.count + 1) / (d + 1)) for d in self.df]
        total = sum(weight) or 1.0
        out = [(i, round(sum(w * x for w, x in zip(weight, m)) / total, 4)) for i, (m, _) in enumerate(self.found)]
        out.sort(key=lambda r: (-r[1], self.found[r[0]][1]))
        return out


def around(s: str, ws: List[Word], size: int) -> Tuple[int, int]:
    """長い文字列の中で、言葉が一番多く集まっている範囲（始め, 終わり）。言葉が無ければ先頭。"""
    doc = normalize(s)
    at = []
    for k, w in enumerate(ws):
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
