"""Deterministic conservative rewrite helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass

from hwp_fit_mcp.domain import ParagraphIR, RewriteProposal
from hwp_fit_mcp.layout_backends.models import LayoutBackendName
from hwp_fit_mcp.layout_backends.registry import get_layout_backend


@dataclass(frozen=True, slots=True)
class _RewriteRule:
    rule_id: str
    pattern: str
    replacement: str
    reason: str
    risk_level: str = "low"


_REWRITE_RULES: tuple[_RewriteRule, ...] = (
    _RewriteRule(
        rule_id="join_response_plan",
        pattern=r"대응 방안",
        replacement="대응방안",
        reason="행정 문서에서 흔한 복합명사를 붙여 폭을 줄입니다.",
    ),
    _RewriteRule(
        rule_id="join_action_plan",
        pattern=r"추진 계획",
        replacement="추진계획",
        reason="행정 문서에서 흔한 복합명사를 붙여 폭을 줄입니다.",
    ),
    _RewriteRule(
        rule_id="join_management_plan",
        pattern=r"관리 방안",
        replacement="관리방안",
        reason="행정 문서에서 흔한 복합명사를 붙여 폭을 줄입니다.",
    ),
    _RewriteRule(
        rule_id="join_cooperation_system",
        pattern=r"협력 체계",
        replacement="협력체계",
        reason="행정 문서에서 흔한 복합명사를 붙여 폭을 줄입니다.",
    ),
    _RewriteRule(
        rule_id="join_operation_strategy",
        pattern=r"운영 전략",
        replacement="운영전략",
        reason="행정 문서에서 흔한 복합명사를 붙여 폭을 줄입니다.",
    ),
    _RewriteRule(
        rule_id="replace_and_middle_dot",
        pattern=r"\s+및\s+",
        replacement="·",
        reason="병렬 항목 연결어를 더 짧은 기호로 치환합니다.",
    ),
)


def propose_rewrites(
    paragraph: ParagraphIR,
    *,
    upstream_failure_reason: str | None = None,
    backend: LayoutBackendName | str | None = "heuristic",
) -> list[RewriteProposal]:
    """Return conservative rewrite candidates for *paragraph*."""

    original_text = paragraph.text
    if not original_text.strip():
        return []

    layout_backend = get_layout_backend(backend)
    baseline_prediction = layout_backend.measure_paragraph(
        text=original_text,
        style_profile=paragraph.style_profile,
        container_width_hwpunit=paragraph.container_width_hwpunit,
        paragraph_layout=paragraph.paragraph_layout,
        runs=paragraph.runs,
    )

    if baseline_prediction.fits_single_line:
        return []

    candidate_map: dict[str, RewriteProposal] = {}
    for ruleset in _candidate_rulesets(original_text):
        candidate_text, applied_rules = _apply_rules(original_text, ruleset)
        if candidate_text == original_text or not applied_rules:
            continue
        prediction_after = layout_backend.measure_paragraph(
            text=candidate_text,
            style_profile=paragraph.style_profile,
            container_width_hwpunit=paragraph.container_width_hwpunit,
            paragraph_layout=paragraph.paragraph_layout,
        )
        candidate_map[candidate_text] = RewriteProposal(
            paragraph_id=paragraph.paragraph_id,
            original_text=original_text,
            proposed_text=candidate_text,
            reason=" ".join(rule.reason for rule in applied_rules),
            risk_level=_risk_level_for_rules(applied_rules),
            predicted_line_count_before=baseline_prediction.predicted_line_count,
            predicted_line_count_after=prediction_after.predicted_line_count,
            expected_width_delta_hwpunit=(
                prediction_after.predicted_width_hwpunit - baseline_prediction.predicted_width_hwpunit
            ),
            applied_rules=[rule.rule_id for rule in applied_rules],
            upstream_failure_reason=upstream_failure_reason,
        )

    return sorted(
        candidate_map.values(),
        key=lambda item: (
            item.predicted_line_count_after or 10**6,
            item.expected_width_delta_hwpunit or 10**6,
            len(item.proposed_text),
            item.proposed_text,
        ),
    )


def _candidate_rulesets(text: str) -> list[tuple[_RewriteRule, ...]]:
    matched_rules = [rule for rule in _REWRITE_RULES if re.search(rule.pattern, text)]
    rulesets: list[tuple[_RewriteRule, ...]] = [(rule,) for rule in matched_rules]
    if len(matched_rules) > 1:
        rulesets.append(tuple(matched_rules))
    return rulesets


def _apply_rules(text: str, ruleset: tuple[_RewriteRule, ...]) -> tuple[str, list[_RewriteRule]]:
    updated_text = text
    applied_rules: list[_RewriteRule] = []
    for rule in ruleset:
        next_text, replacements = re.subn(rule.pattern, rule.replacement, updated_text)
        if replacements <= 0:
            continue
        updated_text = next_text
        applied_rules.append(rule)
    return updated_text, applied_rules


def _risk_level_for_rules(ruleset: list[_RewriteRule]) -> str:
    if any(rule.risk_level == "medium" for rule in ruleset):
        return "medium"
    if any(rule.risk_level == "high" for rule in ruleset):
        return "high"
    return "low"
