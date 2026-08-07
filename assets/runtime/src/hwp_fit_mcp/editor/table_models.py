"""Contracts for dynamic table generation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class TableSpec(BaseModel):
    """Rectangular table payload for dynamic HWPX generation."""

    table_id: str
    rows: list[list[str]] = Field(default_factory=list)
    cell_aligns: list[list[Literal["left", "center", "right"] | None]] | None = None
    header_row_count: int = 1
    header_col_count: int = 0
    width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    style_transform: Literal["none", "transpose"] = "none"
    treat_as_char: bool = True

    @model_validator(mode="after")
    def _validate_rectangular_rows(self) -> TableSpec:
        if not self.table_id.strip():
            raise ValueError("TableSpec.table_id must not be empty.")
        if not self.rows:
            raise ValueError("TableSpec.rows must contain at least one row.")
        first_row_width = len(self.rows[0])
        if first_row_width <= 0:
            raise ValueError("TableSpec rows must contain at least one column.")
        for row_index, row in enumerate(self.rows):
            if len(row) != first_row_width:
                raise ValueError(
                    "TableSpec rows must be rectangular; "
                    f"row 0 has {first_row_width} column(s) but row {row_index} has {len(row)}."
                )
        if self.cell_aligns is not None:
            if len(self.cell_aligns) != len(self.rows):
                raise ValueError("TableSpec.cell_aligns must match the row count.")
            for row_index, align_row in enumerate(self.cell_aligns):
                if len(align_row) != first_row_width:
                    raise ValueError(
                        "TableSpec.cell_aligns must be rectangular and match rows; "
                        f"row 0 has {first_row_width} column(s) but align row {row_index} has {len(align_row)}."
                    )
        if self.header_row_count < 0:
            raise ValueError("TableSpec.header_row_count must be zero or positive.")
        if self.header_row_count > len(self.rows):
            raise ValueError("TableSpec.header_row_count cannot exceed the total row count.")
        if self.header_col_count < 0:
            raise ValueError("TableSpec.header_col_count must be zero or positive.")
        if self.header_col_count > first_row_width:
            raise ValueError("TableSpec.header_col_count cannot exceed the column count.")
        return self


class MarkdownTableIR(BaseModel):
    """Parsed pipe-table markdown before conversion into TableSpec."""

    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)

    @property
    def matrix(self) -> list[list[str]]:
        """Return the full rectangular matrix with header row first."""

        return [self.headers, *self.rows]

    def to_table_spec(
        self,
        *,
        table_id: str = "markdown_table",
        header_row_count: int = 1,
        width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width",
        treat_as_char: bool = True,
    ) -> TableSpec:
        """Convert the markdown table into the editor-facing contract."""

        return TableSpec(
            table_id=table_id,
            rows=self.matrix,
            header_row_count=header_row_count,
            width_policy=width_policy,
            treat_as_char=treat_as_char,
        )


class MarkdownTableRequest(BaseModel):
    """JSON-friendly request model for markdown-to-table conversion."""

    table_id: str
    markdown: str
    header_row_count: int = 1
    width_policy: Literal["measured_text_width", "equal_split"] = "measured_text_width"
    treat_as_char: bool = True
