"""Dynamic structured-output schemas for extracted template payloads."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model


def build_template_payload_model(detail: Any, *, model_name: str = "TemplatePayload") -> type[BaseModel]:
    content_schema = getattr(detail, "content_schema", None)
    field_definitions: dict[str, Any] = {}
    used_names: set[str] = set()

    for index, field in enumerate(getattr(content_schema, "fields", []) or []):
        key = str(getattr(field, "key", "") or "").strip()
        if not key:
            continue
        name = _safe_field_name(f"field_{index}_{key}", used_names)
        field_definitions[name] = (
            str,
            Field(
                description=_field_description(field),
                alias=key,
            ),
        )

    for index, block in enumerate(getattr(content_schema, "repeat_blocks", []) or []):
        block_id = str(getattr(block, "block_id", "") or "").strip()
        if not block_id:
            continue
        item_model = _build_repeat_item_model(block, index=index)
        name = _safe_field_name(f"repeat_{index}_{block_id}", used_names)
        field_definitions[name] = (
            list[item_model],  # type: ignore[valid-type]
            Field(
                description=_block_description(block),
                alias=block_id,
            ),
        )

    if not field_definitions:
        field_definitions["empty"] = (
            str,
            Field(description="작성할 항목이 없으면 빈 문자열을 넣습니다.", alias="empty"),
        )

    return create_model(
        model_name,
        __config__=ConfigDict(populate_by_name=True, extra="forbid"),
        **field_definitions,
    )


def dump_template_payload(model_instance: Any) -> dict[str, Any]:
    if isinstance(model_instance, BaseModel):
        payload = model_instance.model_dump(mode="json", by_alias=True)
    elif isinstance(model_instance, dict):
        payload = dict(model_instance)
    else:
        return {}
    payload.pop("empty", None)
    return payload


def _build_repeat_item_model(block: Any, *, index: int) -> type[BaseModel]:
    field_definitions: dict[str, Any] = {}
    used_names: set[str] = set()
    for item_index, item in enumerate(getattr(block, "item_schema", []) or []):
        key = str(getattr(item, "key", "") or "").strip()
        if not key:
            continue
        name = _safe_field_name(f"item_{item_index}_{key}", used_names)
        field_definitions[name] = (
            str,
            Field(
                description=_field_description(item),
                alias=key,
            ),
        )
    if not field_definitions:
        field_definitions["내용"] = (
            str,
            Field(description="반복 항목의 내용입니다.", alias="내용"),
        )
    return create_model(
        f"TemplateRepeatItem{index}",
        __config__=ConfigDict(populate_by_name=True, extra="forbid"),
        **field_definitions,
    )


def _safe_field_name(raw: str, used_names: set[str]) -> str:
    normalized = re.sub(r"\W+", "_", raw, flags=re.UNICODE).strip("_")
    if not normalized or normalized[0].isdigit():
        normalized = f"field_{len(used_names)}"
    candidate = normalized
    suffix = 2
    while candidate in used_names:
        candidate = f"{normalized}_{suffix}"
        suffix += 1
    used_names.add(candidate)
    return candidate


def _field_description(field: Any) -> str:
    return (
        str(getattr(field, "description", "") or "").strip()
        or str(getattr(field, "label", "") or "").strip()
        or str(getattr(field, "key", "") or "").strip()
        or "작성 항목입니다."
    )


def _block_description(block: Any) -> str:
    return (
        str(getattr(block, "description", "") or "").strip()
        or str(getattr(block, "label", "") or "").strip()
        or str(getattr(block, "block_id", "") or "").strip()
        or "반복 작성 항목입니다."
    )
