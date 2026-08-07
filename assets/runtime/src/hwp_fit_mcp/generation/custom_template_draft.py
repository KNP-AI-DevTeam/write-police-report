"""LLM payload drafting for user-managed HWPX templates."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from hwp_fit_mcp.generation.template_payload_schema import (
    build_template_payload_model,
    dump_template_payload,
)


class CustomTemplatePayloadDraftOutput(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


def generate_custom_template_payload_draft(
    provider: Any,
    detail: Any,
    *,
    source_text: str,
    user_prompt: str = "",
    style_prompt: str = "",
) -> CustomTemplatePayloadDraftOutput:
    if not hasattr(provider, "generate_structured"):
        raise RuntimeError("커스텀 양식 초안 생성을 위한 AI provider가 구조화 생성을 지원하지 않아요.")
    response_schema = _custom_template_payload_response_model(detail)
    draft = provider.generate_structured(
        _custom_template_payload_messages(
            detail,
            source_text=source_text,
            user_prompt=user_prompt,
            style_prompt=style_prompt,
        ),
        response_schema=response_schema,
        temperature=0.2,
        max_tokens=_custom_template_payload_max_tokens(detail),
    )
    return CustomTemplatePayloadDraftOutput(
        payload=dump_template_payload(draft.payload),
        warnings=list(draft.warnings),
    )


def _custom_template_payload_response_model(detail: Any) -> type[BaseModel]:
    payload_model = build_template_payload_model(
        detail,
        model_name="CustomTemplateGeneratedPayload",
    )
    return create_model(
        "CustomTemplatePayloadDraftLLMOutput",
        __config__=ConfigDict(populate_by_name=True, extra="forbid"),
        payload=(payload_model, ...),
        warnings=(list[str], Field(default_factory=list)),
    )


def _custom_template_payload_max_tokens(detail: Any) -> int:
    content_schema = getattr(detail, "content_schema", None)
    field_count = len(getattr(content_schema, "fields", []) or [])
    repeat_blocks = list(getattr(content_schema, "repeat_blocks", []) or [])
    repeat_item_count = sum(len(getattr(block, "item_schema", []) or []) for block in repeat_blocks)
    return min(
        9000,
        2600 + field_count * 100 + len(repeat_blocks) * 180 + repeat_item_count * 70,
    )


def _custom_template_payload_messages(
    detail: Any,
    *,
    source_text: str,
    user_prompt: str,
    style_prompt: str,
) -> list[dict[str, str]]:
    summary = getattr(detail, "summary", None)
    content_schema = getattr(detail, "content_schema", None)
    fields = [
        {
            "key": str(getattr(field, "key", "")),
            "label": str(getattr(field, "label", "")),
            "description": str(getattr(field, "description", "") or ""),
            "type": str(getattr(field, "type", "string") or "string"),
            "required": bool(getattr(field, "required", True)),
            "examples": list(getattr(field, "examples", []) or [])[:3],
        }
        for field in getattr(content_schema, "fields", []) or []
    ]
    repeat_blocks = [
        {
            "block_id": str(getattr(block, "block_id", "")),
            "label": str(getattr(block, "label", "")),
            "description": str(getattr(block, "description", "") or ""),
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
        "template_id": str(getattr(summary, "template_id", "") or ""),
        "template_name": str(getattr(summary, "template_name", "") or ""),
        "fields": fields,
        "repeat_blocks": repeat_blocks,
        "style_prompt": style_prompt,
        "user_prompt": user_prompt,
        "source_text": source_text,
    }
    system_prompt = (
        "너는 한국어 공공문서 양식에 원문을 맞춰 넣는 작성 보조자다. "
        "제공된 field key와 repeat block id만 payload의 key로 사용한다. "
        "원문과 사용자 요청에 근거한 내용만 작성하고, 없는 사실을 만들지 않는다. "
        "반복 항목은 item_fields key만 가진 객체 배열로 작성한다."
    )
    user_message = (
        "아래 원문을 양식 schema에 맞춰 작성 입력값으로 바꿔 주세요. "
        "양식에 맞는 값이 원문에 없으면 빈 문자열이나 빈 배열을 사용해 주세요.\n\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
