"""表格流式导出窄端口协议、产物元信息 DTO 与内存参考桩（严禁导入 `agent-runtime`）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ExportArtifactMeta:
    """表格导出完成后的标准化产物元信息。"""

    row_count: int
    truncated: bool = False
    sheet_names: tuple[str, ...] = ()
    output_path: str | None = None
    byte_size: int | None = None
    summary: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化为 CamelCase JSON 友好字典。"""
        return {
            "rowCount": self.row_count,
            "truncated": self.truncated,
            "sheetNames": list(self.sheet_names),
            "outputPath": self.output_path,
            "byteSize": self.byte_size,
            "summary": dict(self.summary),
        }


@runtime_checkable
class TabularExportWriter(Protocol):
    """流式表格导出写入器窄端口（隔离 XlsxWriter 与自定义导出后端）。"""

    def write_row(self, row: Sequence[Any]) -> int: ...

    def write_rows(self, rows: Sequence[Sequence[Any]]) -> int: ...

    def finalize(self, *, truncated: bool = False) -> ExportArtifactMeta: ...

    def abort(self) -> None: ...


class InMemoryTabularExportWriter:
    """内存级 `TabularExportWriter` 参考桩（用于离线单测与自定义 `writer_factory` 验真）。"""

    def __init__(
        self,
        output_path: Path | str | Any = None,
        *,
        display_headers: Sequence[str] = (),
        raw_headers: Sequence[str] = (),
        sheet_name: str = "数据明细",
        summary_sheet_name: str = "数据说明与覆盖摘要",
        write_config: Any = None,
        style_config: Any = None,
    ) -> None:
        _ = (write_config, style_config)
        self.output_path: str | None = (
            str(output_path) if isinstance(output_path, (str, Path)) else None
        )
        self.display_headers: tuple[str, ...] = tuple(str(h) for h in display_headers)
        self.raw_headers: tuple[str, ...] = tuple(str(h) for h in raw_headers)
        self.sheet_name = sheet_name
        self.summary_sheet_name = summary_sheet_name
        self.rows: list[list[Any]] = []
        self.finalized: bool = False
        self.aborted: bool = False
        self.last_meta: ExportArtifactMeta | None = None

    def write_row(self, row: Sequence[Any]) -> int:
        """写入单行明细并返回累计行数。"""
        return self.write_rows((row,))

    def write_rows(self, rows: Sequence[Sequence[Any]]) -> int:
        """批量写入明细行并返回累计行数。"""
        if self.finalized or self.aborted:
            raise RuntimeError("InMemoryTabularExportWriter 已结束，禁止继续写入")
        for row in rows:
            self.rows.append(list(row))
        return len(self.rows)

    def finalize(self, *, truncated: bool = False, **kwargs: Any) -> ExportArtifactMeta:
        """完成导出并返回内存产物元信息。"""
        _ = kwargs
        if self.finalized or self.aborted:
            raise RuntimeError("InMemoryTabularExportWriter 已结束，禁止重复调用 finalize")
        self.finalized = True
        sheet_names = (self.sheet_name, self.summary_sheet_name)
        summary: dict[str, Any] = {
            "rowCount": len(self.rows),
            "truncated": bool(truncated),
            "sheetNames": list(sheet_names),
            "sheetCount": 1,
        }
        meta = ExportArtifactMeta(
            row_count=len(self.rows),
            truncated=bool(truncated),
            sheet_names=sheet_names,
            output_path=self.output_path,
            byte_size=None,
            summary=summary,
        )
        self.last_meta = meta
        return meta

    def abort(self) -> None:
        """中止并标记写入器已取消。"""
        self.aborted = True


__all__ = [
    "ExportArtifactMeta",
    "InMemoryTabularExportWriter",
    "TabularExportWriter",
]
