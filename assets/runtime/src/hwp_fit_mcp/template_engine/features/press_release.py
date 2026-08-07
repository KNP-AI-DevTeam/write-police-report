"""Press-release assembly feature rules."""

from __future__ import annotations

from hwp_fit_mcp.template_engine.models import AssemblyBlock


def is_press_release_datetime_field(field_key: str | None, *, normalize_identifier) -> bool:
    normalized = normalize_identifier(str(field_key or ""))
    if not normalized:
        return False
    return any(
        token in normalized
        for token in (
            "보도시점",
            "방송일시",
            "방송보도시점",
            "온라인방송보도시점",
        )
    )


def is_press_release_body_dynamic_table_block(block: AssemblyBlock) -> bool:
    return block.spec.block_id == "문단목록" and block.spec.scope_path.endswith("/문단목록")

