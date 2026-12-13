"""Unicode 安全归一化与纯标准库 Aho-Corasick 多模式敏感词扫描器。"""

from __future__ import annotations

import unicodedata
from collections import deque
from collections.abc import Sequence

#: 匹配副本剔除的不可见/干扰 Unicode 类别（保留换行/制表分隔控制符）
_STRIPPED_CATEGORIES = frozenset({"Cf", "Mn", "Me", "Cc", "Co", "Cn"})
_KEPT_CONTROLS = frozenset({"\t", "\n", "\r"})
#: 不在上述类别但同样不可见或不承载语义的填充码点（如韩文半角填充符、盲文空白）
_INVISIBLE_FILLERS = frozenset({"\u115f", "\u1160", "\u2800"})


def _normalize_with_mapping(text: str) -> tuple[str, list[int]]:
    """执行 NFKC 归一化与不可见符剔除，并同步记录每个归一化字符对应的原文索引范围起点。"""
    if not text:
        return "", []
    chars: list[str] = []
    orig_indices: list[int] = []
    for orig_idx, raw_ch in enumerate(text):
        # 先 NFKC 展开再统一小写，再剔除隐形字符与音标（防土语 \u0130 -> i\u0307 破坏长度对称或绕过）
        folded = unicodedata.normalize("NFKC", raw_ch).lower()
        for ch in folded:
            if ch not in _INVISIBLE_FILLERS and (
                unicodedata.category(ch) not in _STRIPPED_CATEGORIES or ch in _KEPT_CONTROLS
            ):
                chars.append(ch)
                orig_indices.append(orig_idx)
    return "".join(chars), orig_indices


def normalize_for_safety(text: str) -> str:
    """对文本执行 NFKC 归一化、剔除不可见混淆码点并统一小写，用于安全匹配副本。"""
    normalized, _ = _normalize_with_mapping(text)
    return normalized


class AhoCorasickMatcher:
    """标准 Aho-Corasick 自动机（纯标准库 trie + fail 指针，线性复杂度单趟扫描）。"""

    def __init__(self, words: Sequence[str]) -> None:
        self._children: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._output: list[list[str]] = [[]]

        for raw_word in words:
            normalized = normalize_for_safety(raw_word)
            # 跳过归一化为空的词条，避免污染根节点触发全量命中
            if normalized:
                self._insert(normalized)
        self._build_fail_links()

    def _insert(self, word: str) -> None:
        node = 0
        for ch in word:
            if ch not in self._children[node]:
                self._children.append({})
                self._fail.append(0)
                self._output.append([])
                self._children[node][ch] = len(self._children) - 1
            node = self._children[node][ch]
        if word not in self._output[node]:
            self._output[node].append(word)

    def _build_fail_links(self) -> None:
        queue: deque[int] = deque()
        for child in self._children[0].values():
            self._fail[child] = 0
            queue.append(child)

        while queue:
            node = queue.popleft()
            for ch, child in self._children[node].items():
                queue.append(child)
                fail = self._fail[node]
                while fail != 0 and ch not in self._children[fail]:
                    fail = self._fail[fail]
                candidate = self._children[fail].get(ch, 0)
                self._fail[child] = candidate if candidate != child else 0
                for pat in self._output[self._fail[child]]:
                    if pat not in self._output[child]:
                        self._output[child].append(pat)

    def scan_spans(self, text: str) -> list[tuple[int, int, str]]:
        """扫描输入文本并返回映射回原文坐标的 `(orig_start, orig_end, hit_word)` 有序命中区间列表。"""
        normalized, orig_indices = _normalize_with_mapping(text)
        if not normalized:
            return []
        node = 0
        spans: list[tuple[int, int, str]] = []
        n_orig = len(text)
        for idx, ch in enumerate(normalized):
            while node != 0 and ch not in self._children[node]:
                node = self._fail[node]
            node = self._children[node].get(ch, 0)
            for pat in self._output[node]:
                norm_start = max(0, idx - len(pat) + 1)
                orig_start = orig_indices[norm_start]
                orig_end = min(n_orig, orig_indices[idx] + 1)
                spans.append((orig_start, orig_end, pat))
        spans.sort(key=lambda item: (item[0], item[1], item[2]))
        return spans

    def scan(self, text: str) -> list[str]:
        """扫描输入文本并返回命中的归一化词条有序列表（空列表表示未命中）。"""
        return sorted({pat for _, _, pat in self.scan_spans(text)})
