"""LLM-assisted draft metadata for newly extracted HWPX templates."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model

from hwp_fit_mcp.generation.template_payload_schema import (
    build_template_payload_model,
    dump_template_payload,
)


class TemplateSchemaAssistantField(BaseModel):
    key: str
    label: str
    description: str = ""
    writer: Literal["ai", "user"] = "ai"
    grounding_required: bool = True
    example: str = ""


class TemplateSchemaAssistantRepeatBlock(BaseModel):
    block_id: str
    label: str
    description: str = ""
    example_count: int = 2


class TemplateSchemaAssistantOutput(BaseModel):
    fields: list[TemplateSchemaAssistantField] = Field(default_factory=list)
    repeat_blocks: list[TemplateSchemaAssistantRepeatBlock] = Field(default_factory=list)
    sample_payload: dict[str, Any] = Field(default_factory=dict)
    style_prompt: str = ""
    warnings: list[str] = Field(default_factory=list)


def generate_template_schema_assistant_draft(
    provider: Any,
    detail: Any,
    *,
    style_prompt: str = "",
) -> TemplateSchemaAssistantOutput:
    """Ask an LLM for user-facing schema labels, guidance, and sample input.

    The output is intentionally a draft. Callers must compile the final product schema from
    extractor-owned field keys and repeat-block ids, then merge only suggestions that match.
    """
    if not hasattr(provider, "generate_structured"):
        raise RuntimeError("템플릿 스키마 생성을 위한 AI provider가 구조화 생성을 지원하지 않아요.")
    response_schema = _schema_assistant_response_model(detail)
    draft = provider.generate_structured(
        _schema_assistant_messages(detail, style_prompt=style_prompt),
        response_schema=response_schema,
        temperature=0.2,
        max_tokens=_schema_assistant_max_tokens(detail),
    )
    return TemplateSchemaAssistantOutput(
        fields=draft.fields,
        repeat_blocks=draft.repeat_blocks,
        sample_payload=dump_template_payload(draft.sample_payload),
        style_prompt=draft.style_prompt,
        warnings=draft.warnings,
    )


def _schema_assistant_response_model(detail: Any) -> type[BaseModel]:
    payload_model = build_template_payload_model(
        detail,
        model_name="TemplateSchemaAssistantSamplePayload",
    )
    return create_model(
        "TemplateSchemaAssistantLLMOutput",
        __config__=ConfigDict(populate_by_name=True, extra="forbid"),
        fields=(list[TemplateSchemaAssistantField], Field(default_factory=list)),
        repeat_blocks=(list[TemplateSchemaAssistantRepeatBlock], Field(default_factory=list)),
        sample_payload=(payload_model, ...),
        style_prompt=(str, Field(default="")),
        warnings=(list[str], Field(default_factory=list)),
    )


def _schema_assistant_max_tokens(detail: Any) -> int:
    content_schema = getattr(detail, "content_schema", None)
    field_count = len(getattr(content_schema, "fields", []) or [])
    repeat_blocks = list(getattr(content_schema, "repeat_blocks", []) or [])
    repeat_item_count = sum(len(getattr(block, "item_schema", []) or []) for block in repeat_blocks)
    return min(
        9000,
        2200 + field_count * 120 + len(repeat_blocks) * 220 + repeat_item_count * 80,
    )


def _schema_assistant_messages(detail: Any, *, style_prompt: str) -> list[dict[str, str]]:
    template_name = str(getattr(getattr(detail, "summary", None), "template_name", "") or "")
    content_schema = getattr(detail, "content_schema", None)
    fields = [
        {
            "key": str(getattr(field, "key", "")),
            "label": str(getattr(field, "label", "")),
            "description": str(getattr(field, "description", "") or ""),
            "type": str(getattr(field, "type", "string") or "string"),
            "required": bool(getattr(field, "required", True)),
            "occurrence_count": int(getattr(field, "occurrence_count", 0) or 0),
            "examples": list(getattr(field, "examples", []) or [])[:3],
        }
        for field in getattr(content_schema, "fields", []) or []
    ]
    repeat_blocks = [
        {
            "block_id": str(getattr(block, "block_id", "")),
            "label": str(getattr(block, "label", "")),
            "repeat_target": str(getattr(block, "repeat_target", "")),
            "item_fields": [
                {
                    "key": str(getattr(item, "key", "")),
                    "label": str(getattr(item, "label", "")),
                    "description": str(getattr(item, "description", "") or ""),
                }
                for item in getattr(block, "item_schema", []) or []
            ],
        }
        for block in getattr(content_schema, "repeat_blocks", []) or []
    ]
    payload = {
        "template_name": template_name,
        "fields": fields,
        "repeat_blocks": repeat_blocks,
        "current_style_prompt": style_prompt,
    }
    system_prompt = (
        "너는 한국어 공공문서 양식을 처음 준비하는 사용자를 돕는 스키마 보조자다. "
        "제공된 field key와 repeat block id를 절대 새로 만들거나 바꾸지 않는다. "
        "설명과 예시 입력은 사용자가 이해하기 쉬운 한국어로 작성한다. "
        "참고자료에 없는 사실을 만들라는 지시를 넣지 않는다. "
        "sample_payload는 제공된 field key와 repeat block id만 사용해 만든다. "
        "반복 항목은 item_fields key만 가진 객체 배열로 작성한다."
    )
    user_prompt = (
        "아래 extractor 결과를 바탕으로 작성 항목 설명, 반복 항목 설명, 예시 입력, "
        "기본 문체/근거 사용 기준을 제안해 주세요. "
        "예시 입력은 sample_payload에 담고, 반복 항목은 객체 배열로 작성해 주세요.\n\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
