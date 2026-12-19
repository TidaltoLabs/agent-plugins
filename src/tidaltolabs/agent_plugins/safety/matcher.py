"""Unicode 安全归一化与纯标准库 O(N) Aho-Corasick 多模式敏感词扫描器。"""

from __future__ import annotations

import unicodedata
from collections import deque
from collections.abc import Sequence

#: 匹配副本剔除的不可见/干扰 Unicode 类别（保留换行/制表分隔控制符）
_STRIPPED_CATEGORIES = frozenset({"Cf", "Mn", "Me", "Cc", "Co", "Cn"})
_KEPT_CONTROLS = frozenset({"\t", "\n", "\r"})
#: 不在上述类别但同样不可见或不承载语义的填充码点（韩文填充符 U+115F/1160/3164/FFA0、盲文空白 U+2800）
_INVISIBLE_FILLERS = frozenset({"\u115f", "\u1160", "\u2800", "\u3164", "\uffa0"})


def _is_ascii_word_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "_"


def _normalize_with_mapping(text: str) -> tuple[str, list[int]]:
    """执行 NFKD 分解 + casefold 折叠并剔除音标/不可见码点，同步记录原文坐标起点。"""
    if not text:
        return "", []
    chars: list[str] = []
    orig_indices: list[int] = []
    for orig_idx, raw_ch in enumerate(text):
        # 先 NFKD 拆解组合字符再 casefold（同时根治 NFD/NFC 音标绕过、德语 ß->ss 与土语 \u0130 坐标漂移）
        folded = unicodedata.normalize("NFKD", raw_ch).casefold()
        for ch in folded:
            if ch not in _INVISIBLE_FILLERS and (
                unicodedata.category(ch) not in _STRIPPED_CATEGORIES or ch in _KEPT_CONTROLS
            ):
                chars.append(ch)
                orig_indices.append(orig_idx)
    return "".join(chars), orig_indices


def normalize_for_safety(text: str) -> str:
    """对文本执行 NFKD+casefold 归一化并剔除不可见混淆码点，用于安全匹配副本。"""
    normalized, _ = _normalize_with_mapping(text)
    return normalized


class AhoCorasickMatcher:
    """标准 Aho-Corasick 自动机（`_local_output` + `_dict_link` 实现严格 O(N) 建图）。"""

    def __init__(self, words: Sequence[str], *, ascii_word_boundary: bool = False) -> None:
        self._children: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        # 每个节点仅存储自身精确终止的词条（避免 fail 链合并复制导致 O(N*M) 退化）
        self._local_output: list[str | None] = [None]
        # 字典后缀链接：指向最近的具备终止词条的 fail 祖先节点，-1 表示无
        self._dict_link: list[int] = [-1]
        self._ascii_word_boundary = bool(ascii_word_boundary)

        seen: set[str] = set()
        for raw_word in words:
            normalized = normalize_for_safety(raw_word)
            if normalized and normalized not in seen:
                seen.add(normalized)
                self._insert(normalized)
        self._build_fail_links()

    def _insert(self, word: str) -> None:
        node = 0
        for ch in word:
            nxt = self._children[node].get(ch)
            if nxt is None:
                nxt = len(self._children)
                self._children.append({})
                self._fail.append(0)
                self._local_output.append(None)
                self._dict_link.append(-1)
                self._children[node][ch] = nxt
            node = nxt
        self._local_output[node] = word

    def _build_fail_links(self) -> None:
        queue: deque[int] = deque()
        for child in self._children[0].values():
            self._fail[child] = 0
            self._dict_link[child] = -1
            queue.append(child)

        while queue:
            node = queue.popleft()
            for ch, child in self._children[node].items():
                queue.append(child)
                fail = self._fail[node]
                while fail != 0 and ch not in self._children[fail]:
                    fail = self._fail[fail]
                candidate = self._children[fail].get(ch, 0)
                target = candidate if candidate != child else 0
                self._fail[child] = target
                # O(1) 构造字典后缀链接，杜绝列表复制
                if self._local_output[target] is not None:
                    self._dict_link[child] = target
                else:
                    self._dict_link[child] = self._dict_link[target]

    def _iter_node_outputs(self, node: int) -> list[str]:
        """沿 `_dict_link` 遍历当前状态全部命中词条（仅访问实际命中节点）。"""
        hits: list[str] = []
        own = self._local_output[node]
        if own is not None:
            hits.append(own)
        link = self._dict_link[node]
        while link != -1:
            pat = self._local_output[link]
            if pat is not None:
                hits.append(pat)
            link = self._dict_link[link]
        return hits

    def scan_spans(self, text: str) -> list[tuple[int, int, str]]:
        """扫描输入文本并返回映射回原文坐标的 `(orig_start, orig_end, hit_word)` 有序命中区间列表。"""
        normalized, orig_indices = _normalize_with_mapping(text)
        if not normalized:
            return []
        node = 0
        spans: list[tuple[int, int, str]] = []
        n_orig = len(text)
        n_norm = len(normalized)
        for idx, ch in enumerate(normalized):
            while node != 0 and ch not in self._children[node]:
                node = self._fail[node]
            node = self._children[node].get(ch, 0)
            for pat in self._iter_node_outputs(node):
                norm_start = max(0, idx - len(pat) + 1)
                if self._ascii_word_boundary and pat and all(_is_ascii_word_char(c) for c in pat):
                    left_ok = norm_start == 0 or not _is_ascii_word_char(normalized[norm_start - 1])
                    right_ok = (idx + 1 >= n_norm) or not _is_ascii_word_char(normalized[idx + 1])
                    if not (left_ok and right_ok):
                        continue
                orig_start = orig_indices[norm_start]
                orig_end = min(n_orig, orig_indices[idx] + 1)
                spans.append((orig_start, orig_end, pat))
        spans.sort(key=lambda item: (item[0], item[1], item[2]))
        return spans

    def scan(self, text: str) -> list[str]:
        """扫描输入文本并返回命中的归一化词条有序列表（空列表表示未命中）。"""
        return sorted({pat for _, _, pat in self.scan_spans(text)})
