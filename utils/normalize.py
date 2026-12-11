"""合成テキストの正規化（純粋関数・標準ライブラリのみ）。

キャッシュキーと COEIROINK へ送る合成テキストの両方に同じ正規化を
適用することで、「表記ゆれだけが違うテキスト」が同じキャッシュを
共有できるようにする。副作用を持たないのでどこからでも呼べる。
"""
import re
import unicodedata

# カタカナ（ァ U+30A1 〜 ヶ U+30F6）を対応するひらがなへずらす変換表。
# 長音符ー (U+30FC) と中黒・ (U+30FB) は範囲外なのでそのまま保持される。
# ヽヾ（繰り返し記号）もひらがな側のゝゞに対応付ける。
_KATAKANA_TO_HIRAGANA_TABLE: dict[int, int] = {
    code: code - 0x60 for code in range(0x30A1, 0x30F6 + 1)
}
_KATAKANA_TO_HIRAGANA_TABLE[0x30FD] = 0x309D  # ヽ -> ゝ
_KATAKANA_TO_HIRAGANA_TABLE[0x30FE] = 0x309E  # ヾ -> ゞ

_WHITESPACE_RE = re.compile(r"\s+")


def katakana_to_hiragana(text: str) -> str:
    """カタカナをひらがなに変換する。長音符ーは保持する。"""
    return text.translate(_KATAKANA_TO_HIRAGANA_TABLE)


def normalize_for_synthesis(text: str) -> str:
    """合成・キャッシュキー用の正規化を行う。

    1. NFKC 正規化（全角英数・半角カタカナなどを統一）
    2. 小文字化
    3. カタカナ -> ひらがな（長音符ーは保持）
    4. 連続する空白を半角スペース1つに圧縮し、前後の空白を除去

    冪等である（正規化済みテキストに再適用しても変わらない）ため、
    呼び出し側とキャッシュ側で二重に適用しても結果は一致する。
    """
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text).lower()
    normalized = katakana_to_hiragana(normalized)
    return _WHITESPACE_RE.sub(" ", normalized).strip()
