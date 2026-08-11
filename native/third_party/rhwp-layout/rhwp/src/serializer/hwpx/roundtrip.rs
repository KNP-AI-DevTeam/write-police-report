//! HWPX 라운드트립 IR diff — `parse → serialize → parse` 한 IR을 원본과 비교.
//!
//! XML 속성 순서나 ZIP 압축 결과 대신, 저장 후에도 보존되어야 하는 IR 의미값을
//! 안정적인 경로로 펼쳐 비교한다. 차이는 경로와 저장 전·후 값을 함께 제공하므로
//! 개수 변화뿐 아니라 특정 문단/스타일 값의 손실도 회귀 원인까지 추적할 수 있다.
//! `raw_*`/원본 캐시, 표 `dirty`/`cell_grid`, 줄 배치 출처, 계산된 자동 번호는
//! 저장 의미값이 아니므로 비교 대상에서 제외한다.

#![allow(dead_code)]

use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Debug;

use crate::model::control::Control;
use crate::model::document::{Document, SectionDef};
use crate::model::image::Picture;
use crate::model::page::PageDef;
use crate::model::paragraph::Paragraph;
use crate::model::shape::{Caption, CommonObjAttr};
use crate::model::style::{BorderFill, Bullet, CharShape, Fill, Font, Numbering, Style};
use crate::model::table::Table;
use crate::model::Padding;
use crate::parser::hwpx::parse_hwpx;
use crate::serializer::hwpx::serialize_hwpx;
use crate::serializer::SerializeError;

type SemanticFacts = BTreeMap<String, String>;

macro_rules! insert_field {
    ($facts:expr, $base:expr, $value:expr, $field:ident) => {
        insert_value(
            $facts,
            format!("{}.{}", $base, stringify!($field)),
            &$value.$field,
        )
    };
}

/// IR diff 결과 — 발견된 차이 목록을 보관.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct IrDiff {
    pub differences: Vec<IrDifference>,
}

impl IrDiff {
    pub fn is_empty(&self) -> bool {
        self.differences.is_empty()
    }

    pub fn push(&mut self, difference: IrDifference) {
        self.differences.push(difference);
    }

    /// 관용 규칙 하에서 통과로 볼 수 있는가.
    pub fn allowed(&self, _allow: IrDiffAllow) -> bool {
        self.is_empty()
    }
}

/// 도형 raw 바이트 불일치 등을 허용하기 위한 옵션 (현재 미사용).
#[derive(Debug, Default, Clone, Copy)]
pub struct IrDiffAllow {
    pub shape_raw: bool,
}

/// 발견된 단일 의미값 차이.
///
/// 한쪽에 경로 자체가 없으면 해당 값은 `None`이다. 예를 들어 문단이 삭제되면
/// `paragraphs.count`와 함께 삭제된 문단의 개별 의미 경로가 모두 보고된다.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IrDifference {
    pub path: String,
    pub expected: Option<String>,
    pub actual: Option<String>,
}

impl std::fmt::Display for IrDifference {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let expected = self.expected.as_deref().unwrap_or("<missing>");
        let actual = self.actual.as_deref().unwrap_or("<missing>");
        write!(f, "{}: expected={} actual={}", self.path, expected, actual)
    }
}

/// HWPX 바이트 → parse → serialize → parse → 원본 IR과 비교.
pub fn roundtrip_ir_diff(hwpx_bytes: &[u8]) -> Result<IrDiff, SerializeError> {
    let expected = parse_hwpx(hwpx_bytes)
        .map_err(|e| SerializeError::XmlError(format!("원본 HWPX 파싱 실패: {}", e)))?;
    let serialized = serialize_hwpx(&expected)?;
    let actual = parse_hwpx(&serialized)
        .map_err(|e| SerializeError::XmlError(format!("재직렬화 HWPX 파싱 실패: {}", e)))?;
    Ok(diff_documents(&expected, &actual))
}

/// 두 문서 IR의 저장 의미값을 경로 단위로 비교한다.
///
/// 반환 순서는 경로의 사전순으로 고정되어 동일 입력에서 항상 같은 진단을 만든다.
pub fn diff_documents(expected: &Document, actual: &Document) -> IrDiff {
    let expected_facts = collect_document_facts(expected);
    let actual_facts = collect_document_facts(actual);
    diff_facts(&expected_facts, &actual_facts)
}

/// HWP 본문이 보유한 SectionDef control은 HWPX의 `secPr`와 같은 구조를 가리키는
/// 내부 별칭이다. writer가 별칭을 생략하기 전에 실제 구역 정의와 같은지 검증한다.
pub(super) fn diff_section_defs(expected: &SectionDef, actual: &SectionDef) -> IrDiff {
    let mut expected_facts = SemanticFacts::new();
    let mut actual_facts = SemanticFacts::new();
    collect_section_def(&mut expected_facts, "section_def", expected);
    collect_section_def(&mut actual_facts, "section_def", actual);
    diff_facts(&expected_facts, &actual_facts)
}

/// 원본 HWPX에서 동적 XML 바깥에 보존하기로 한 패키지 요소를 비교한다.
/// 새 문서는 보존 원본이 없으므로 검사하지 않고, 삭제된 BinData의 예전 binding은
/// 의도한 삭제를 막지 않도록 비교 대상에서 제외한다.
pub fn diff_preserved_package(expected: &Document, actual: &Document) -> IrDiff {
    let Some(expected_package) = &expected.hwpx_package else {
        return IrDiff::default();
    };
    let Some(actual_package) = &actual.hwpx_package else {
        return IrDiff {
            differences: vec![IrDifference {
                path: "hwpx_package.present".to_string(),
                expected: Some("true".to_string()),
                actual: Some("false".to_string()),
            }],
        };
    };

    let mut expected_facts = SemanticFacts::new();
    let mut actual_facts = SemanticFacts::new();
    collect_preserved_part_facts(&mut expected_facts, expected_package);
    collect_preserved_part_facts(&mut actual_facts, actual_package);
    collect_header_preservation_facts(&mut expected_facts, expected_package);
    collect_header_preservation_facts(&mut actual_facts, actual_package);

    if expected_package.section_hrefs.len() == expected.sections.len() {
        collect_values(
            &mut expected_facts,
            "hwpx_package.section_hrefs",
            &expected_package.section_hrefs,
        );
        collect_values(
            &mut actual_facts,
            "hwpx_package.section_hrefs",
            &actual_package.section_hrefs,
        );
    }

    for expected_binding in &expected_package.bin_data_bindings {
        if !expected
            .bin_data_content
            .iter()
            .any(|content| content.id == expected_binding.storage_id)
        {
            continue;
        }
        let base = format!(
            "hwpx_package.bin_data_bindings[{}]",
            expected_binding.storage_id
        );
        insert_field!(&mut expected_facts, base, expected_binding, manifest_id);
        insert_field!(&mut expected_facts, base, expected_binding, href);
        insert_field!(&mut expected_facts, base, expected_binding, media_type);
        if let Some(actual_binding) = actual_package
            .bin_data_bindings
            .iter()
            .find(|binding| binding.storage_id == expected_binding.storage_id)
        {
            insert_field!(&mut actual_facts, base, actual_binding, manifest_id);
            insert_field!(&mut actual_facts, base, actual_binding, href);
            insert_field!(&mut actual_facts, base, actual_binding, media_type);
        }
    }

    if expected_package.section_hrefs == actual_package.section_hrefs
        && package_bindings_equal(
            &expected_package.bin_data_bindings,
            &actual_package.bin_data_bindings,
        )
    {
        collect_optional_bytes_fact(
            &mut expected_facts,
            "hwpx_package.content_hpf",
            expected_package.content_hpf.as_deref(),
        );
        collect_optional_bytes_fact(
            &mut actual_facts,
            "hwpx_package.content_hpf",
            actual_package.content_hpf.as_deref(),
        );
    }

    diff_facts(&expected_facts, &actual_facts)
}

fn diff_facts(expected_facts: &SemanticFacts, actual_facts: &SemanticFacts) -> IrDiff {
    let paths: BTreeSet<&String> = expected_facts.keys().chain(actual_facts.keys()).collect();

    let differences = paths
        .into_iter()
        .filter_map(|path| {
            let expected = expected_facts.get(path);
            let actual = actual_facts.get(path);
            (expected != actual).then(|| IrDifference {
                path: path.clone(),
                expected: expected.cloned(),
                actual: actual.cloned(),
            })
        })
        .collect();

    IrDiff { differences }
}

fn collect_preserved_part_facts(
    facts: &mut SemanticFacts,
    package: &crate::model::document::HwpxPackageState,
) {
    let mut parts = package.preserved_parts.iter().collect::<Vec<_>>();
    parts.sort_by(|left, right| left.0.cmp(&right.0).then_with(|| left.1.cmp(&right.1)));
    insert_value(facts, "hwpx_package.preserved_parts.count", &parts.len());
    for (index, (name, data)) in parts.into_iter().enumerate() {
        let base = format!("hwpx_package.preserved_parts[{index}]");
        insert_value(facts, format!("{base}.name"), name);
        insert_value(facts, format!("{base}.length"), &data.len());
        insert_value(facts, format!("{base}.fnv1a64"), &stable_hash(data));
    }
}

fn collect_header_preservation_facts(
    facts: &mut SemanticFacts,
    package: &crate::model::document::HwpxPackageState,
) {
    let mut attributes = package
        .header_preservation
        .root_attributes
        .iter()
        .filter(|(key, _)| !is_standard_header_root_attribute(key))
        .collect::<Vec<_>>();
    attributes.sort();
    insert_value(
        facts,
        "hwpx_package.header.root_attributes.count",
        &attributes.len(),
    );
    for (index, (key, value)) in attributes.into_iter().enumerate() {
        let base = format!("hwpx_package.header.root_attributes[{index}]");
        insert_value(facts, format!("{base}.key"), key);
        insert_value(facts, format!("{base}.value"), value);
    }

    let elements = &package.header_preservation.top_level_elements;
    insert_value(
        facts,
        "hwpx_package.header.top_level_elements.count",
        &elements.len(),
    );
    for (index, element) in elements.iter().enumerate() {
        let base = format!("hwpx_package.header.top_level_elements[{index}]");
        insert_value(facts, format!("{base}.length"), &element.len());
        insert_value(facts, format!("{base}.fnv1a64"), &stable_hash(element));
    }
}

fn is_standard_header_root_attribute(key: &str) -> bool {
    matches!(
        key,
        "xmlns:ha"
            | "xmlns:hp"
            | "xmlns:hp10"
            | "xmlns:hwpunitchar"
            | "xmlns:hs"
            | "xmlns:hc"
            | "xmlns:hh"
            | "xmlns:hhs"
            | "xmlns:hm"
            | "xmlns:dc"
            | "xmlns:opf"
            | "xmlns:epub"
            | "xmlns:ooxmlchart"
            | "xmlns:hpf"
            | "xmlns:config"
    )
}

fn collect_optional_bytes_fact(facts: &mut SemanticFacts, base: &str, data: Option<&[u8]>) {
    insert_value(facts, format!("{base}.present"), &data.is_some());
    if let Some(data) = data {
        insert_value(facts, format!("{base}.length"), &data.len());
        insert_value(facts, format!("{base}.fnv1a64"), &stable_hash(data));
    }
}

fn package_bindings_equal(
    expected: &[crate::model::document::HwpxBinDataBinding],
    actual: &[crate::model::document::HwpxBinDataBinding],
) -> bool {
    let mut expected = expected
        .iter()
        .map(|binding| {
            (
                binding.storage_id,
                binding.manifest_id.as_str(),
                binding.href.as_str(),
                binding.media_type.as_str(),
            )
        })
        .collect::<Vec<_>>();
    let mut actual = actual
        .iter()
        .map(|binding| {
            (
                binding.storage_id,
                binding.manifest_id.as_str(),
                binding.href.as_str(),
                binding.media_type.as_str(),
            )
        })
        .collect::<Vec<_>>();
    expected.sort_unstable();
    actual.sort_unstable();
    expected == actual
}

fn collect_document_facts(document: &Document) -> SemanticFacts {
    let mut facts = SemanticFacts::new();

    insert_value(&mut facts, "sections.count", &document.sections.len());
    insert_value(
        &mut facts,
        "doc_info.bin_data_list.count",
        &document.doc_info.bin_data_list.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.font_faces.count",
        &document.doc_info.font_faces.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.border_fills.count",
        &document.doc_info.border_fills.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.char_shapes.count",
        &document.doc_info.char_shapes.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.tab_defs.count",
        &document.doc_info.tab_defs.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.numberings.count",
        &document.doc_info.numberings.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.bullets.count",
        &document.doc_info.bullets.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.para_shapes.count",
        &document.doc_info.para_shapes.len(),
    );
    insert_value(
        &mut facts,
        "doc_info.styles.count",
        &document.doc_info.styles.len(),
    );

    for (language_index, fonts) in document.doc_info.font_faces.iter().enumerate() {
        let base = format!("doc_info.font_faces[{language_index}]");
        insert_value(&mut facts, format!("{base}.count"), &fonts.len());
        for (font_index, font) in fonts.iter().enumerate() {
            collect_font(&mut facts, &format!("{base}[{font_index}]"), font);
        }
    }

    for (index, char_shape) in document.doc_info.char_shapes.iter().enumerate() {
        collect_char_shape(
            &mut facts,
            &format!("doc_info.char_shapes[{index}]"),
            char_shape,
        );
    }

    for (index, border_fill) in document.doc_info.border_fills.iter().enumerate() {
        collect_border_fill(
            &mut facts,
            &format!("doc_info.border_fills[{index}]"),
            border_fill,
        );
    }

    for (index, numbering) in document.doc_info.numberings.iter().enumerate() {
        collect_numbering(
            &mut facts,
            &format!("doc_info.numberings[{index}]"),
            numbering,
        );
    }

    for (index, bullet) in document.doc_info.bullets.iter().enumerate() {
        collect_bullet(&mut facts, &format!("doc_info.bullets[{index}]"), bullet);
    }

    for (index, style) in document.doc_info.styles.iter().enumerate() {
        collect_style(&mut facts, &format!("doc_info.styles[{index}]"), style);
    }

    for (index, para_shape) in document.doc_info.para_shapes.iter().enumerate() {
        let base = format!("doc_info.para_shapes[{index}]");
        insert_field!(&mut facts, base, para_shape, attr1);
        insert_field!(&mut facts, base, para_shape, margin_left);
        insert_field!(&mut facts, base, para_shape, margin_right);
        insert_field!(&mut facts, base, para_shape, indent);
        insert_field!(&mut facts, base, para_shape, spacing_before);
        insert_field!(&mut facts, base, para_shape, spacing_after);
        insert_field!(&mut facts, base, para_shape, line_spacing);
        insert_field!(&mut facts, base, para_shape, alignment);
        insert_field!(&mut facts, base, para_shape, line_spacing_type);
        insert_field!(&mut facts, base, para_shape, tab_def_id);
        insert_field!(&mut facts, base, para_shape, numbering_id);
        insert_field!(&mut facts, base, para_shape, border_fill_id);
        insert_field!(&mut facts, base, para_shape, border_spacing);
        insert_field!(&mut facts, base, para_shape, attr2);
        insert_field!(&mut facts, base, para_shape, attr3);
        insert_field!(&mut facts, base, para_shape, line_spacing_v2);
        insert_field!(&mut facts, base, para_shape, head_type);
        insert_field!(&mut facts, base, para_shape, para_level);
        insert_value(
            &mut facts,
            format!("{base}.hwpx_condense"),
            &para_shape
                .hwpx_condense
                .unwrap_or(((para_shape.attr1 >> 9) & 0x7f) as u8),
        );
        insert_value(
            &mut facts,
            format!("{base}.hwpx_snap_to_grid"),
            &para_shape
                .hwpx_snap_to_grid
                .unwrap_or((para_shape.attr1 & (1 << 8)) != 0),
        );
        insert_value(
            &mut facts,
            format!("{base}.hwpx_suppress_line_numbers"),
            &para_shape.hwpx_suppress_line_numbers.unwrap_or(false),
        );
        insert_value(
            &mut facts,
            format!("{base}.hwpx_checked"),
            &para_shape.hwpx_checked.unwrap_or(false),
        );
        insert_value(
            &mut facts,
            format!("{base}.hwpx_line_wrap"),
            para_shape.hwpx_line_wrap.as_deref().unwrap_or("BREAK"),
        );
    }

    for (index, tab_def) in document.doc_info.tab_defs.iter().enumerate() {
        let base = format!("doc_info.tab_defs[{index}]");
        insert_field!(&mut facts, base, tab_def, attr);
        insert_field!(&mut facts, base, tab_def, auto_tab_left);
        insert_field!(&mut facts, base, tab_def, auto_tab_right);
        insert_value(
            &mut facts,
            format!("{base}.tabs.count"),
            &tab_def.tabs.len(),
        );
        for (tab_index, tab) in tab_def.tabs.iter().enumerate() {
            let tab_base = format!("{base}.tabs[{tab_index}]");
            insert_field!(&mut facts, tab_base, tab, position);
            insert_field!(&mut facts, tab_base, tab, tab_type);
            insert_field!(&mut facts, tab_base, tab, fill_type);
        }
    }

    for (index, bin_data) in document.doc_info.bin_data_list.iter().enumerate() {
        let base = format!("doc_info.bin_data_list[{index}]");
        insert_field!(&mut facts, base, bin_data, attr);
        insert_field!(&mut facts, base, bin_data, data_type);
        insert_field!(&mut facts, base, bin_data, compression);
        insert_field!(&mut facts, base, bin_data, status);
        insert_field!(&mut facts, base, bin_data, abs_path);
        insert_field!(&mut facts, base, bin_data, rel_path);
        insert_field!(&mut facts, base, bin_data, storage_id);
        insert_field!(&mut facts, base, bin_data, extension);
    }

    insert_value(
        &mut facts,
        "bin_data_content.count",
        &document.bin_data_content.len(),
    );
    for (index, content) in document.bin_data_content.iter().enumerate() {
        let base = format!("bin_data_content[{index}]");
        insert_field!(&mut facts, base, content, id);
        insert_field!(&mut facts, base, content, extension);
        insert_value(
            &mut facts,
            format!("{base}.data.length"),
            &content.data.len(),
        );
        facts.insert(format!("{base}.data.fnv1a64"), stable_hash(&content.data));
    }

    for (section_index, section) in document.sections.iter().enumerate() {
        let base = format!("sections[{section_index}]");
        collect_section_def(
            &mut facts,
            &format!("{base}.section_def"),
            &section.section_def,
        );
        collect_paragraphs(
            &mut facts,
            &format!("{base}.paragraphs"),
            &section.paragraphs,
        );
    }

    facts
}

fn collect_font(facts: &mut SemanticFacts, base: &str, font: &Font) {
    insert_field!(facts, base, font, name);
    insert_field!(facts, base, font, alt_type);
    insert_field!(facts, base, font, alt_name);
    insert_field!(facts, base, font, default_name);
}

fn collect_char_shape(facts: &mut SemanticFacts, base: &str, char_shape: &CharShape) {
    collect_values(facts, &format!("{base}.font_ids"), &char_shape.font_ids);
    collect_values(facts, &format!("{base}.ratios"), &char_shape.ratios);
    collect_values(facts, &format!("{base}.spacings"), &char_shape.spacings);
    collect_values(
        facts,
        &format!("{base}.relative_sizes"),
        &char_shape.relative_sizes,
    );
    collect_values(
        facts,
        &format!("{base}.char_offsets"),
        &char_shape.char_offsets,
    );
    insert_field!(facts, base, char_shape, base_size);
    insert_field!(facts, base, char_shape, attr);
    insert_field!(facts, base, char_shape, italic);
    insert_field!(facts, base, char_shape, bold);
    insert_field!(facts, base, char_shape, underline_type);
    insert_field!(facts, base, char_shape, outline_type);
    insert_field!(facts, base, char_shape, shadow_type);
    insert_field!(facts, base, char_shape, shadow_offset_x);
    insert_field!(facts, base, char_shape, shadow_offset_y);
    insert_field!(facts, base, char_shape, text_color);
    insert_field!(facts, base, char_shape, underline_color);
    insert_field!(facts, base, char_shape, shade_color);
    insert_field!(facts, base, char_shape, shadow_color);
    insert_field!(facts, base, char_shape, border_fill_id);
    insert_field!(facts, base, char_shape, strike_color);
    insert_field!(facts, base, char_shape, strikethrough);
    insert_field!(facts, base, char_shape, subscript);
    insert_field!(facts, base, char_shape, superscript);
    insert_field!(facts, base, char_shape, emboss);
    insert_field!(facts, base, char_shape, engrave);
    insert_field!(facts, base, char_shape, emphasis_dot);
    insert_field!(facts, base, char_shape, underline_shape);
    insert_field!(facts, base, char_shape, strike_shape);
    insert_field!(facts, base, char_shape, kerning);
    insert_field!(facts, base, char_shape, use_font_space);
}

fn collect_border_fill(facts: &mut SemanticFacts, base: &str, border_fill: &BorderFill) {
    insert_field!(facts, base, border_fill, attr);
    for (index, border) in border_fill.borders.iter().enumerate() {
        let border_base = format!("{base}.borders[{index}]");
        insert_field!(facts, border_base, border, line_type);
        insert_field!(facts, border_base, border, width);
        insert_field!(facts, border_base, border, color);
    }
    let diagonal_base = format!("{base}.diagonal");
    insert_field!(facts, diagonal_base, border_fill.diagonal, diagonal_type);
    insert_field!(facts, diagonal_base, border_fill.diagonal, width);
    insert_field!(facts, diagonal_base, border_fill.diagonal, color);
    collect_fill(facts, &format!("{base}.fill"), &border_fill.fill);
}

fn collect_fill(facts: &mut SemanticFacts, base: &str, fill: &Fill) {
    insert_field!(facts, base, fill, fill_type);
    insert_field!(facts, base, fill, alpha);
    insert_value(
        facts,
        format!("{base}.solid.present"),
        &fill.solid.is_some(),
    );
    if let Some(solid) = &fill.solid {
        let solid_base = format!("{base}.solid");
        insert_field!(facts, solid_base, solid, background_color);
        insert_field!(facts, solid_base, solid, pattern_color);
        insert_field!(facts, solid_base, solid, pattern_type);
    }

    insert_value(
        facts,
        format!("{base}.gradient.present"),
        &fill.gradient.is_some(),
    );
    if let Some(gradient) = &fill.gradient {
        let gradient_base = format!("{base}.gradient");
        insert_field!(facts, gradient_base, gradient, gradient_type);
        insert_field!(facts, gradient_base, gradient, angle);
        insert_field!(facts, gradient_base, gradient, center_x);
        insert_field!(facts, gradient_base, gradient, center_y);
        insert_field!(facts, gradient_base, gradient, blur);
        collect_values(facts, &format!("{gradient_base}.colors"), &gradient.colors);
        collect_values(
            facts,
            &format!("{gradient_base}.positions"),
            &gradient.positions,
        );
    }

    insert_value(
        facts,
        format!("{base}.image.present"),
        &fill.image.is_some(),
    );
    if let Some(image) = &fill.image {
        let image_base = format!("{base}.image");
        insert_field!(facts, image_base, image, fill_mode);
        insert_field!(facts, image_base, image, brightness);
        insert_field!(facts, image_base, image, contrast);
        insert_field!(facts, image_base, image, effect);
        insert_field!(facts, image_base, image, bin_data_id);
    }
}

fn collect_numbering(facts: &mut SemanticFacts, base: &str, numbering: &Numbering) {
    for (index, head) in numbering.heads.iter().enumerate() {
        let head_base = format!("{base}.heads[{index}]");
        insert_field!(facts, head_base, head, attr);
        insert_field!(facts, head_base, head, width_adjust);
        insert_field!(facts, head_base, head, text_distance);
        insert_field!(facts, head_base, head, char_shape_id);
        insert_field!(facts, head_base, head, number_format);
    }
    collect_values(
        facts,
        &format!("{base}.level_formats"),
        &numbering.level_formats,
    );
    insert_field!(facts, base, numbering, start_number);
    collect_values(
        facts,
        &format!("{base}.level_start_numbers"),
        &numbering.level_start_numbers,
    );
}

fn collect_bullet(facts: &mut SemanticFacts, base: &str, bullet: &Bullet) {
    insert_field!(facts, base, bullet, attr);
    insert_field!(facts, base, bullet, width_adjust);
    insert_field!(facts, base, bullet, text_distance);
    insert_field!(facts, base, bullet, char_shape_id);
    insert_field!(facts, base, bullet, bullet_char);
    insert_field!(facts, base, bullet, image_bullet);
    if bullet.image_bullet != 0 {
        collect_values(facts, &format!("{base}.image_data"), &bullet.image_data);
    }
    insert_field!(facts, base, bullet, check_bullet_char);
}

fn collect_style(facts: &mut SemanticFacts, base: &str, style: &Style) {
    insert_field!(facts, base, style, local_name);
    insert_field!(facts, base, style, english_name);
    insert_field!(facts, base, style, style_type);
    insert_field!(facts, base, style, next_style_id);
    insert_field!(facts, base, style, para_shape_id);
    insert_field!(facts, base, style, char_shape_id);
}

fn collect_section_def(facts: &mut SemanticFacts, base: &str, section: &SectionDef) {
    insert_field!(facts, base, section, flags);
    insert_field!(facts, base, section, column_spacing);
    insert_field!(facts, base, section, default_tab_spacing);
    insert_field!(facts, base, section, page_num);
    insert_field!(facts, base, section, page_num_type);
    insert_field!(facts, base, section, picture_num);
    insert_field!(facts, base, section, table_num);
    insert_field!(facts, base, section, equation_num);
    insert_field!(facts, base, section, hide_header);
    insert_field!(facts, base, section, hide_footer);
    insert_field!(facts, base, section, hide_master_page);
    insert_field!(facts, base, section, hide_border);
    insert_field!(facts, base, section, hide_fill);
    insert_field!(facts, base, section, hide_empty_line);
    insert_field!(facts, base, section, text_direction);
    insert_field!(facts, base, section, outline_numbering_id);
    collect_page_def(facts, &format!("{base}.page_def"), &section.page_def);
}

fn collect_page_def(facts: &mut SemanticFacts, base: &str, page: &PageDef) {
    insert_field!(facts, base, page, width);
    insert_field!(facts, base, page, height);
    insert_field!(facts, base, page, margin_left);
    insert_field!(facts, base, page, margin_right);
    insert_field!(facts, base, page, margin_top);
    insert_field!(facts, base, page, margin_bottom);
    insert_field!(facts, base, page, margin_header);
    insert_field!(facts, base, page, margin_footer);
    insert_field!(facts, base, page, margin_gutter);
    insert_field!(facts, base, page, attr);
    insert_field!(facts, base, page, landscape);
    insert_field!(facts, base, page, binding);
}

fn collect_paragraphs(facts: &mut SemanticFacts, base: &str, paragraphs: &[Paragraph]) {
    collect_paragraphs_with_line_seg_policy(facts, base, paragraphs, false);
}

fn collect_paragraphs_with_line_seg_policy(
    facts: &mut SemanticFacts,
    base: &str,
    paragraphs: &[Paragraph],
    canonicalize_unmeasured_lines: bool,
) {
    insert_value(facts, format!("{base}.count"), &paragraphs.len());
    for (index, paragraph) in paragraphs.iter().enumerate() {
        collect_paragraph(
            facts,
            &format!("{base}[{index}]"),
            paragraph,
            canonicalize_unmeasured_lines,
        );
    }
}

fn collect_paragraph(
    facts: &mut SemanticFacts,
    base: &str,
    paragraph: &Paragraph,
    canonicalize_unmeasured_lines: bool,
) {
    let section_alias_slots = paragraph
        .controls
        .iter()
        .filter(|control| matches!(control, Control::SectionDef(_)))
        .count() as u32
        * 8;
    insert_value(
        facts,
        format!("{base}.char_count"),
        &paragraph.char_count.saturating_sub(section_alias_slots),
    );
    insert_field!(facts, base, paragraph, para_shape_id);
    insert_field!(facts, base, paragraph, style_id);
    let column_type = match paragraph.column_type {
        crate::model::paragraph::ColumnBreakType::Section => {
            crate::model::paragraph::ColumnBreakType::None
        }
        crate::model::paragraph::ColumnBreakType::MultiColumn
            if paragraph
                .controls
                .iter()
                .any(|control| matches!(control, Control::ColumnDef(_))) =>
        {
            crate::model::paragraph::ColumnBreakType::None
        }
        value => value,
    };
    insert_value(facts, format!("{base}.column_type"), &column_type);
    insert_field!(facts, base, paragraph, text);
    insert_field!(facts, base, paragraph, numbering_restart);

    insert_value(
        facts,
        format!("{base}.char_offsets.count"),
        &paragraph.char_offsets.len(),
    );
    for (index, offset) in paragraph.char_offsets.iter().enumerate() {
        insert_value(facts, format!("{base}.char_offsets[{index}]"), offset);
    }

    let char_shapes = semantic_char_shape_changes(paragraph);
    insert_value(
        facts,
        format!("{base}.char_shapes.count"),
        &char_shapes.len(),
    );
    for (index, (start_pos, char_shape_id)) in char_shapes.iter().enumerate() {
        let char_base = format!("{base}.char_shapes[{index}]");
        insert_value(facts, format!("{char_base}.start_pos"), start_pos);
        insert_value(facts, format!("{char_base}.char_shape_id"), char_shape_id);
    }

    // HWPX에는 HWP PARA_HEADER의 control_mask가 없어서 편집 중 재계산된 값은
    // 저장 의미값이 아니다. 반면 lineseg는 원본 조판 캐시를 보존하되, 고정
    // 머리말 표의 합성 캐시는 serializer 계약대로 미측정 sentinel로 비교한다.
    let canonical_unmeasured_line;
    let line_segs = if canonicalize_unmeasured_lines
        && (!paragraph.line_segs_from_source || paragraph.line_segs.is_empty())
    {
        canonical_unmeasured_line = [crate::model::paragraph::LineSeg {
            tag: 0x0006_0000,
            ..Default::default()
        }];
        canonical_unmeasured_line.as_slice()
    } else {
        paragraph.line_segs.as_slice()
    };
    insert_value(facts, format!("{base}.line_segs.count"), &line_segs.len());
    for (index, line_seg) in line_segs.iter().enumerate() {
        let line_base = format!("{base}.line_segs[{index}]");
        insert_field!(facts, line_base, line_seg, text_start);
        insert_field!(facts, line_base, line_seg, vertical_pos);
        insert_field!(facts, line_base, line_seg, line_height);
        insert_field!(facts, line_base, line_seg, text_height);
        insert_field!(facts, line_base, line_seg, baseline_distance);
        insert_field!(facts, line_base, line_seg, line_spacing);
        insert_field!(facts, line_base, line_seg, column_start);
        insert_field!(facts, line_base, line_seg, segment_width);
        insert_field!(facts, line_base, line_seg, tag);
    }

    insert_value(
        facts,
        format!("{base}.range_tags.count"),
        &paragraph.range_tags.len(),
    );
    for (index, range_tag) in paragraph.range_tags.iter().enumerate() {
        let range_base = format!("{base}.range_tags[{index}]");
        insert_field!(facts, range_base, range_tag, start);
        insert_field!(facts, range_base, range_tag, end);
        insert_field!(facts, range_base, range_tag, tag);
    }

    insert_value(
        facts,
        format!("{base}.field_ranges.count"),
        &paragraph.field_ranges.len(),
    );
    for (index, field_range) in paragraph.field_ranges.iter().enumerate() {
        let field_base = format!("{base}.field_ranges[{index}]");
        insert_field!(facts, field_base, field_range, start_char_idx);
        insert_field!(facts, field_base, field_range, end_char_idx);
        insert_field!(facts, field_base, field_range, control_idx);
    }

    insert_value(
        facts,
        format!("{base}.tab_extended.count"),
        &paragraph.tab_extended.len(),
    );
    for (tab_index, tab) in paragraph.tab_extended.iter().enumerate() {
        for (value_index, value) in tab.iter().enumerate() {
            insert_value(
                facts,
                format!("{base}.tab_extended[{tab_index}][{value_index}]"),
                value,
            );
        }
    }

    let controls = paragraph
        .controls
        .iter()
        .filter(|control| !matches!(control, Control::SectionDef(_)))
        .collect::<Vec<_>>();
    insert_value(facts, format!("{base}.controls.count"), &controls.len());
    for (index, control) in controls.into_iter().enumerate() {
        collect_control(facts, &format!("{base}.controls[{index}]"), control);
    }
}

/// HWPX run/인라인 컨트롤 경계가 달라도 보이는 글자와 입력 커서의 모양이 같으면
/// 같은 의미로 비교한다. 같은 내부 위치의 마지막 선언이 유효하고, 0번 모양은
/// 명시하지 않아도 적용되는 기준값이다.
fn semantic_char_shape_changes(paragraph: &Paragraph) -> Vec<(u32, u32)> {
    let mut effective_by_start = BTreeMap::<u32, u32>::new();
    for char_shape in &paragraph.char_shapes {
        effective_by_start.insert(char_shape.start_pos, char_shape.char_shape_id);
    }

    let mut effective = Vec::new();
    let mut active_char_shape_id = 0;
    let fallback_char_shape_id = effective_by_start
        .first_key_value()
        .map(|(_, char_shape_id)| *char_shape_id)
        .unwrap_or(0);
    let char_shape_at = |source_pos: u32| {
        effective_by_start
            .range(..=source_pos)
            .next_back()
            .map(|(_, char_shape_id)| *char_shape_id)
            .unwrap_or(fallback_char_shape_id)
    };

    let mut visual_pos = 0_u32;
    for (index, character) in paragraph.text.chars().enumerate() {
        let source_pos = paragraph
            .char_offsets
            .get(index)
            .copied()
            .unwrap_or(visual_pos);
        let char_shape_id = char_shape_at(source_pos);
        if char_shape_id == active_char_shape_id {
            visual_pos = visual_pos.saturating_add(semantic_char_width(character));
            continue;
        }
        effective.push((visual_pos, char_shape_id));
        active_char_shape_id = char_shape_id;
        visual_pos = visual_pos.saturating_add(semantic_char_width(character));
    }

    let cursor_char_shape_id = char_shape_at(paragraph.char_count.saturating_sub(1));
    if cursor_char_shape_id != active_char_shape_id {
        effective.push((visual_pos, cursor_char_shape_id));
    }
    effective
}

fn semantic_char_width(character: char) -> u32 {
    if character == '\t' {
        8
    } else if (character as u32) > 0xFFFF {
        2
    } else {
        1
    }
}

fn collect_table(facts: &mut SemanticFacts, base: &str, table: &Table) {
    // HWP table.attr은 HWPX에 직접 대응하는 값이 아니라 아래의 textWrap/pageBreak 등
    // 구조화 필드로 풀린다. 원시 비트가 아니라 구조화 의미값을 비교한다.
    insert_field!(facts, base, table, locked);
    insert_field!(facts, base, table, table_role);
    insert_field!(facts, base, table, row_count);
    insert_field!(facts, base, table, col_count);
    insert_field!(facts, base, table, cell_spacing);
    collect_padding(facts, &format!("{base}.padding"), &table.padding);
    let row_sizes = (0..table.row_count)
        .map(|row| {
            table
                .cells
                .iter()
                .filter(|cell| cell.row == row && cell.row_span == 1)
                .map(|cell| cell.height as i16)
                .max()
                .unwrap_or(0)
        })
        .collect::<Vec<_>>();
    collect_values(facts, &format!("{base}.row_sizes"), &row_sizes);
    insert_field!(facts, base, table, border_fill_id);
    insert_field!(facts, base, table, page_break);
    insert_field!(facts, base, table, repeat_header);
    insert_field!(facts, base, table, outer_margin_left);
    insert_field!(facts, base, table, outer_margin_right);
    insert_field!(facts, base, table, outer_margin_top);
    insert_field!(facts, base, table, outer_margin_bottom);
    collect_common_obj_attr(facts, &format!("{base}.common"), &table.common);

    insert_value(facts, format!("{base}.zones.count"), &table.zones.len());
    for (index, zone) in table.zones.iter().enumerate() {
        let zone_base = format!("{base}.zones[{index}]");
        insert_field!(facts, zone_base, zone, start_col);
        insert_field!(facts, zone_base, zone, start_row);
        insert_field!(facts, zone_base, zone, end_col);
        insert_field!(facts, zone_base, zone, end_row);
        insert_field!(facts, zone_base, zone, border_fill_id);
    }

    insert_value(
        facts,
        format!("{base}.caption.present"),
        &table.caption.is_some(),
    );
    if let Some(caption) = &table.caption {
        collect_caption(facts, &format!("{base}.caption"), caption);
    }

    insert_value(facts, format!("{base}.cells.count"), &table.cells.len());
    for (index, cell) in table.cells.iter().enumerate() {
        let cell_base = format!("{base}.cells[{index}]");
        insert_field!(facts, cell_base, cell, col);
        insert_field!(facts, cell_base, cell, row);
        insert_field!(facts, cell_base, cell, col_span);
        insert_field!(facts, cell_base, cell, row_span);
        insert_field!(facts, cell_base, cell, width);
        insert_field!(facts, cell_base, cell, height);
        collect_padding(facts, &format!("{cell_base}.padding"), &cell.padding);
        insert_field!(facts, cell_base, cell, border_fill_id);
        insert_field!(facts, cell_base, cell, list_header_width_ref);
        insert_field!(facts, cell_base, cell, text_direction);
        insert_field!(facts, cell_base, cell, vertical_align);
        insert_field!(facts, cell_base, cell, apply_inner_margin);
        insert_field!(facts, cell_base, cell, is_header);
        insert_field!(facts, cell_base, cell, protected);
        insert_field!(facts, cell_base, cell, editable);
        insert_field!(facts, cell_base, cell, field_name);
        collect_paragraphs_with_line_seg_policy(
            facts,
            &format!("{cell_base}.paragraphs"),
            &cell.paragraphs,
            matches!(
                table.table_role.as_deref(),
                Some("header_table" | "header_meta_table")
            ),
        );
    }
}

fn collect_caption(facts: &mut SemanticFacts, base: &str, caption: &Caption) {
    insert_field!(facts, base, caption, direction);
    insert_field!(facts, base, caption, vert_align);
    insert_field!(facts, base, caption, width);
    insert_field!(facts, base, caption, spacing);
    insert_field!(facts, base, caption, max_width);
    insert_field!(facts, base, caption, include_margin);
    collect_paragraphs(facts, &format!("{base}.paragraphs"), &caption.paragraphs);
}

fn collect_common_obj_attr(facts: &mut SemanticFacts, base: &str, common: &CommonObjAttr) {
    insert_field!(facts, base, common, ctrl_id);
    insert_field!(facts, base, common, attr);
    insert_field!(facts, base, common, vertical_offset);
    insert_field!(facts, base, common, horizontal_offset);
    insert_field!(facts, base, common, width);
    insert_field!(facts, base, common, height);
    insert_field!(facts, base, common, z_order);
    collect_padding(facts, &format!("{base}.margin"), &common.margin);
    insert_field!(facts, base, common, instance_id);
    insert_field!(facts, base, common, prevent_page_break);
    insert_field!(facts, base, common, treat_as_char);
    insert_field!(facts, base, common, vert_rel_to);
    insert_field!(facts, base, common, vert_align);
    insert_field!(facts, base, common, horz_rel_to);
    insert_field!(facts, base, common, horz_align);
    insert_field!(facts, base, common, text_wrap);
    insert_field!(facts, base, common, width_criterion);
    insert_field!(facts, base, common, height_criterion);
    insert_field!(facts, base, common, description);
}

fn collect_padding(facts: &mut SemanticFacts, base: &str, padding: &Padding) {
    insert_field!(facts, base, padding, left);
    insert_field!(facts, base, padding, right);
    insert_field!(facts, base, padding, top);
    insert_field!(facts, base, padding, bottom);
}

fn collect_picture(facts: &mut SemanticFacts, base: &str, picture: &Picture) {
    collect_common_obj_attr(facts, &format!("{base}.common"), &picture.common);
    insert_field!(facts, base, picture, border_color);
    insert_field!(facts, base, picture, border_width);
    insert_value(
        facts,
        format!("{base}.border_attr.color"),
        &picture.border_attr.color,
    );
    insert_value(
        facts,
        format!("{base}.border_attr.width"),
        &picture.border_attr.width,
    );
    insert_value(
        facts,
        format!("{base}.border_attr.attr"),
        &picture.border_attr.attr,
    );
    insert_value(
        facts,
        format!("{base}.border_attr.outline_style"),
        &picture.border_attr.outline_style,
    );
    collect_values(facts, &format!("{base}.border_x"), &picture.border_x);
    collect_values(facts, &format!("{base}.border_y"), &picture.border_y);
    insert_value(facts, format!("{base}.crop.left"), &picture.crop.left);
    insert_value(facts, format!("{base}.crop.top"), &picture.crop.top);
    insert_value(facts, format!("{base}.crop.right"), &picture.crop.right);
    insert_value(facts, format!("{base}.crop.bottom"), &picture.crop.bottom);
    collect_padding(facts, &format!("{base}.padding"), &picture.padding);
    insert_value(
        facts,
        format!("{base}.image_attr.brightness"),
        &picture.image_attr.brightness,
    );
    insert_value(
        facts,
        format!("{base}.image_attr.contrast"),
        &picture.image_attr.contrast,
    );
    insert_value(
        facts,
        format!("{base}.image_attr.effect"),
        &picture.image_attr.effect,
    );
    insert_value(
        facts,
        format!("{base}.image_attr.bin_data_id"),
        &picture.image_attr.bin_data_id,
    );
    insert_field!(facts, base, picture, border_opacity);
    insert_field!(facts, base, picture, instance_id);
    insert_value(
        facts,
        format!("{base}.caption.present"),
        &picture.caption.is_some(),
    );
    if let Some(caption) = &picture.caption {
        collect_caption(facts, &format!("{base}.caption"), caption);
    }
}

fn collect_control(facts: &mut SemanticFacts, base: &str, control: &Control) {
    facts.insert(
        format!("{base}.variant"),
        control_variant_name(control).to_string(),
    );

    match control {
        Control::SectionDef(section) => {
            collect_section_def(facts, &format!("{base}.section_def"), section)
        }
        Control::ColumnDef(column) => {
            let column_base = format!("{base}.column_def");
            insert_field!(facts, column_base, column, column_type);
            insert_field!(facts, column_base, column, column_count);
            insert_field!(facts, column_base, column, direction);
            insert_field!(facts, column_base, column, same_width);
            insert_field!(facts, column_base, column, spacing);
            collect_values(facts, &format!("{column_base}.widths"), &column.widths);
            collect_values(facts, &format!("{column_base}.gaps"), &column.gaps);
            insert_field!(facts, column_base, column, proportional_widths);
            insert_field!(facts, column_base, column, separator_type);
            insert_field!(facts, column_base, column, separator_width);
            insert_field!(facts, column_base, column, separator_color);
        }
        Control::Table(table) => collect_table(facts, &format!("{base}.table"), table),
        Control::Picture(picture) => collect_picture(facts, &format!("{base}.picture"), picture),
        Control::Header(header) => {
            let header_base = format!("{base}.header");
            insert_field!(facts, header_base, header, control_id);
            insert_field!(facts, header_base, header, sublist_id);
            insert_field!(facts, header_base, header, text_direction);
            insert_field!(facts, header_base, header, line_wrap);
            insert_field!(facts, header_base, header, vertical_align);
            insert_field!(facts, header_base, header, link_list_id_ref);
            insert_field!(facts, header_base, header, link_list_next_id_ref);
            insert_field!(facts, header_base, header, apply_to);
            insert_field!(facts, header_base, header, text_width);
            insert_field!(facts, header_base, header, text_height);
            insert_field!(facts, header_base, header, has_text_ref);
            insert_field!(facts, header_base, header, has_num_ref);
            collect_paragraphs(
                facts,
                &format!("{header_base}.paragraphs"),
                &header.paragraphs,
            );
        }
        Control::Footer(footer) => {
            let footer_base = format!("{base}.footer");
            insert_field!(facts, footer_base, footer, control_id);
            insert_field!(facts, footer_base, footer, sublist_id);
            insert_field!(facts, footer_base, footer, text_direction);
            insert_field!(facts, footer_base, footer, line_wrap);
            insert_field!(facts, footer_base, footer, vertical_align);
            insert_field!(facts, footer_base, footer, link_list_id_ref);
            insert_field!(facts, footer_base, footer, link_list_next_id_ref);
            insert_field!(facts, footer_base, footer, apply_to);
            insert_field!(facts, footer_base, footer, text_width);
            insert_field!(facts, footer_base, footer, text_height);
            insert_field!(facts, footer_base, footer, has_text_ref);
            insert_field!(facts, footer_base, footer, has_num_ref);
            collect_paragraphs(
                facts,
                &format!("{footer_base}.paragraphs"),
                &footer.paragraphs,
            );
        }
        Control::Footnote(footnote) => {
            let footnote_base = format!("{base}.footnote");
            insert_field!(facts, footnote_base, footnote, number);
            collect_paragraphs(
                facts,
                &format!("{footnote_base}.paragraphs"),
                &footnote.paragraphs,
            );
        }
        Control::Endnote(endnote) => {
            let endnote_base = format!("{base}.endnote");
            insert_field!(facts, endnote_base, endnote, number);
            collect_paragraphs(
                facts,
                &format!("{endnote_base}.paragraphs"),
                &endnote.paragraphs,
            );
        }
        Control::AutoNumber(number) => {
            let number_base = format!("{base}.auto_number");
            insert_field!(facts, number_base, number, number_type);
            insert_field!(facts, number_base, number, format);
            insert_field!(facts, number_base, number, superscript);
            insert_field!(facts, number_base, number, number);
            insert_field!(facts, number_base, number, user_symbol);
            insert_field!(facts, number_base, number, prefix_char);
            insert_field!(facts, number_base, number, suffix_char);
        }
        Control::NewNumber(number) => {
            let number_base = format!("{base}.new_number");
            insert_field!(facts, number_base, number, number_type);
            insert_field!(facts, number_base, number, number);
        }
        Control::PageNumberPos(position) => {
            let position_base = format!("{base}.page_number_pos");
            insert_field!(facts, position_base, position, format);
            insert_field!(facts, position_base, position, position);
            insert_field!(facts, position_base, position, user_symbol);
            insert_field!(facts, position_base, position, prefix_char);
            insert_field!(facts, position_base, position, suffix_char);
            insert_field!(facts, position_base, position, dash_char);
        }
        Control::Bookmark(bookmark) => {
            insert_value(facts, format!("{base}.bookmark.name"), &bookmark.name);
        }
        Control::Hyperlink(link) => {
            insert_value(facts, format!("{base}.hyperlink.url"), &link.url);
            insert_value(facts, format!("{base}.hyperlink.text"), &link.text);
        }
        Control::Ruby(ruby) => {
            insert_value(facts, format!("{base}.ruby.ruby_text"), &ruby.ruby_text);
            insert_value(facts, format!("{base}.ruby.alignment"), &ruby.alignment);
        }
        Control::CharOverlap(overlap) => {
            let overlap_base = format!("{base}.char_overlap");
            collect_values(facts, &format!("{overlap_base}.chars"), &overlap.chars);
            insert_field!(facts, overlap_base, overlap, border_type);
            insert_field!(facts, overlap_base, overlap, inner_char_size);
            insert_field!(facts, overlap_base, overlap, expansion);
            collect_values(
                facts,
                &format!("{overlap_base}.char_shape_ids"),
                &overlap.char_shape_ids,
            );
        }
        Control::PageHide(page_hide) => {
            let hide_base = format!("{base}.page_hide");
            insert_field!(facts, hide_base, page_hide, hide_header);
            insert_field!(facts, hide_base, page_hide, hide_footer);
            insert_field!(facts, hide_base, page_hide, hide_master_page);
            insert_field!(facts, hide_base, page_hide, hide_border);
            insert_field!(facts, hide_base, page_hide, hide_fill);
            insert_field!(facts, hide_base, page_hide, hide_page_num);
        }
        Control::HiddenComment(comment) => collect_paragraphs(
            facts,
            &format!("{base}.hidden_comment.paragraphs"),
            &comment.paragraphs,
        ),
        Control::Equation(equation) => {
            let equation_base = format!("{base}.equation");
            collect_common_obj_attr(facts, &format!("{equation_base}.common"), &equation.common);
            insert_field!(facts, equation_base, equation, script);
            insert_field!(facts, equation_base, equation, font_size);
            insert_field!(facts, equation_base, equation, color);
            insert_field!(facts, equation_base, equation, baseline);
            insert_field!(facts, equation_base, equation, font_name);
            insert_field!(facts, equation_base, equation, version_info);
        }
        Control::Field(field) => {
            let field_base = format!("{base}.field");
            insert_field!(facts, field_base, field, field_type);
            insert_field!(facts, field_base, field, command);
            insert_field!(facts, field_base, field, properties);
            insert_field!(facts, field_base, field, extra_properties);
            insert_field!(facts, field_base, field, field_id);
            // HWP ctrl_id는 HWPX type으로 정규화되고, 빈 name은 속성 존재 여부와 무관하다.
            insert_value(
                facts,
                format!("{field_base}.ctrl_data_name"),
                field
                    .ctrl_data_name
                    .as_deref()
                    .filter(|value| !value.is_empty())
                    .unwrap_or(""),
            );
            insert_field!(facts, field_base, field, memo_index);
        }
        Control::Form(form) => {
            let form_base = format!("{base}.form");
            insert_field!(facts, form_base, form, form_type);
            insert_field!(facts, form_base, form, name);
            insert_field!(facts, form_base, form, caption);
            insert_field!(facts, form_base, form, text);
            insert_field!(facts, form_base, form, width);
            insert_field!(facts, form_base, form, height);
            insert_field!(facts, form_base, form, fore_color);
            insert_field!(facts, form_base, form, back_color);
            insert_field!(facts, form_base, form, value);
            insert_field!(facts, form_base, form, enabled);
            insert_value(
                facts,
                format!("{form_base}.properties.count"),
                &form.properties.len(),
            );
            let sorted_properties: BTreeMap<_, _> = form.properties.iter().collect();
            for (key, value) in sorted_properties {
                insert_value(facts, format!("{form_base}.properties[{key:?}]"), value);
            }
        }
        Control::Unknown(unknown) => {
            insert_value(facts, format!("{base}.unknown.ctrl_id"), &unknown.ctrl_id);
        }
        _ => {}
    }
}

fn control_variant_name(control: &Control) -> &'static str {
    match control {
        Control::SectionDef(_) => "SectionDef",
        Control::ColumnDef(_) => "ColumnDef",
        Control::Table(_) => "Table",
        Control::Shape(_) => "Shape",
        Control::Picture(_) => "Picture",
        Control::Header(_) => "Header",
        Control::Footer(_) => "Footer",
        Control::Footnote(_) => "Footnote",
        Control::Endnote(_) => "Endnote",
        Control::AutoNumber(_) => "AutoNumber",
        Control::NewNumber(_) => "NewNumber",
        Control::PageNumberPos(_) => "PageNumberPos",
        Control::Bookmark(_) => "Bookmark",
        Control::Hyperlink(_) => "Hyperlink",
        Control::Ruby(_) => "Ruby",
        Control::CharOverlap(_) => "CharOverlap",
        Control::PageHide(_) => "PageHide",
        Control::HiddenComment(_) => "HiddenComment",
        Control::Equation(_) => "Equation",
        Control::Field(_) => "Field",
        Control::Form(_) => "Form",
        Control::Unknown(_) => "Unknown",
    }
}

fn insert_value<T: Debug + ?Sized>(facts: &mut SemanticFacts, path: impl Into<String>, value: &T) {
    facts.insert(path.into(), format!("{value:?}"));
}

fn collect_values<T: Debug>(facts: &mut SemanticFacts, base: &str, values: &[T]) {
    insert_value(facts, format!("{base}.count"), &values.len());
    for (index, value) in values.iter().enumerate() {
        insert_value(facts, format!("{base}[{index}]"), value);
    }
}

/// 저장 회귀 진단용으로 플랫폼과 실행 시점에 무관한 64-bit FNV-1a를 사용한다.
fn stable_hash(data: &[u8]) -> String {
    let mut hash = 0xcbf29ce484222325_u64;
    for byte in data {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{hash:016x}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    use crate::model::bin_data::BinDataContent;
    use crate::model::control::{
        AutoNumber, Bookmark, CharOverlap, Equation, Field, FormObject, Hyperlink, NewNumber,
        PageHide, PageNumberPos, Ruby,
    };
    use crate::model::document::{HwpxPackageState, Section};
    use crate::model::page::ColumnDef;
    use crate::model::paragraph::{CharShapeRef, LineSeg};
    use crate::model::shape::Caption;
    use crate::model::style::{
        BorderFill, Bullet, CharShape, FillType, Font, Numbering, ParaShape, SolidFill, Style,
        TabDef, TabItem,
    };
    use crate::model::table::{Cell, Table, TableZone};

    fn assert_changed(diff: &IrDiff, path: &str) {
        assert!(
            diff.differences.iter().any(|item| item.path == path),
            "missing semantic diff path {path}; actual={:?}",
            diff.differences
        );
    }

    fn document_with_controls(controls: Vec<Control>) -> Document {
        let mut document = Document::default();
        document.sections.push(Section {
            paragraphs: vec![Paragraph {
                controls,
                ..Default::default()
            }],
            ..Default::default()
        });
        document
    }

    #[test]
    fn ir_diff_empty_default() {
        let diff = IrDiff::default();
        assert!(diff.is_empty());
    }

    #[test]
    fn diff_documents_empty_is_empty() {
        let expected = Document::default();
        let actual = Document::default();
        let diff = diff_documents(&expected, &actual);
        assert!(diff.is_empty(), "empty vs empty must have no diff");
    }

    #[test]
    fn fixed_header_synthetic_line_cache_matches_serialized_unmeasured_sentinel() {
        let table = Table {
            table_role: Some("header_table".to_string()),
            row_count: 1,
            col_count: 1,
            cells: vec![Cell {
                paragraphs: vec![Paragraph {
                    line_segs: vec![LineSeg {
                        line_height: 1000,
                        text_height: 1000,
                        baseline_distance: 850,
                        line_spacing: 600,
                        segment_width: 12964,
                        tag: 0x0006_0000,
                        ..Default::default()
                    }],
                    line_segs_from_source: false,
                    ..Default::default()
                }],
                ..Default::default()
            }],
            ..Default::default()
        };
        let expected = document_with_controls(vec![Control::Table(Box::new(table))]);
        let mut actual = expected.clone();
        {
            let Control::Table(actual_table) = &mut actual.sections[0].paragraphs[0].controls[0]
            else {
                panic!("table")
            };
            let actual_paragraph = &mut actual_table.cells[0].paragraphs[0];
            actual_paragraph.line_segs_from_source = true;
            actual_paragraph.line_segs = vec![LineSeg {
                tag: 0x0006_0000,
                ..Default::default()
            }];
        }

        let diff = diff_documents(&expected, &actual);
        assert!(
            diff.is_empty(),
            "serializer-owned unmeasured sentinel is semantically equivalent: {:?}",
            diff.differences
        );

        let Control::Table(actual_table) = &mut actual.sections[0].paragraphs[0].controls[0] else {
            panic!("table")
        };
        actual_table.cells[0].paragraphs[0].line_segs[0].line_height = 1;
        let diff = diff_documents(&expected, &actual);
        assert_changed(
            &diff,
            "sections[0].paragraphs[0].controls[0].table.cells[0].paragraphs[0].line_segs[0].line_height",
        );
    }

    #[test]
    fn diff_preserved_package_detects_opaque_part_tampering() {
        let mut expected = Document::default();
        expected.hwpx_package = Some(HwpxPackageState {
            content_hpf: Some(b"content".to_vec()),
            preserved_parts: vec![("Custom/opaque.bin".to_string(), b"abc".to_vec())],
            ..Default::default()
        });
        let mut actual = expected.clone();
        actual
            .hwpx_package
            .as_mut()
            .expect("package")
            .preserved_parts[0]
            .1 = b"abd".to_vec();

        let diff = diff_preserved_package(&expected, &actual);
        assert_changed(&diff, "hwpx_package.preserved_parts[0].fnv1a64");
    }

    #[test]
    fn diff_documents_treats_implicit_and_explicit_default_char_shape_as_equal() {
        let expected = document_with_controls(Vec::new());
        let mut actual = expected.clone();
        actual.sections[0].paragraphs[0]
            .char_shapes
            .push(CharShapeRef {
                start_pos: 0,
                char_shape_id: 0,
            });

        let diff = diff_documents(&expected, &actual);
        assert!(
            diff.is_empty(),
            "an explicit default run is semantically implicit: {:?}",
            diff.differences
        );
    }

    #[test]
    fn semantic_char_shape_changes_collapses_redundant_runs_but_keeps_cursor_style() {
        let paragraph = Paragraph {
            char_count: 7,
            text: "abcdef".to_string(),
            char_offsets: vec![0, 1, 2, 3, 4, 5],
            char_shapes: vec![
                CharShapeRef {
                    start_pos: 0,
                    char_shape_id: 0,
                },
                CharShapeRef {
                    start_pos: 0,
                    char_shape_id: 7,
                },
                CharShapeRef {
                    start_pos: 3,
                    char_shape_id: 7,
                },
                CharShapeRef {
                    start_pos: 5,
                    char_shape_id: 0,
                },
            ],
            ..Default::default()
        };

        assert_eq!(
            semantic_char_shape_changes(&paragraph),
            vec![(0, 7), (5, 0)]
        );
        assert_eq!(
            semantic_char_shape_changes(&Paragraph {
                char_shapes: vec![CharShapeRef {
                    start_pos: 0,
                    char_shape_id: 9,
                }],
                ..Default::default()
            }),
            vec![(0, 9)],
            "an empty paragraph's non-default cursor style is meaningful"
        );
    }

    #[test]
    fn diff_documents_reports_missing_paths_with_values() {
        let expected = Document::default();
        let mut actual = Document::default();
        actual.sections.push(Section::default());

        let diff = diff_documents(&expected, &actual);
        let count = diff
            .differences
            .iter()
            .find(|item| item.path == "sections.count")
            .expect("section count diff");
        assert_eq!(count.expected.as_deref(), Some("0"));
        assert_eq!(count.actual.as_deref(), Some("1"));

        let added_path = diff
            .differences
            .iter()
            .find(|item| item.path == "sections[0].section_def.page_num")
            .expect("new section semantic path");
        assert_eq!(added_path.expected, None);
        assert_eq!(added_path.actual.as_deref(), Some("0"));
    }

    #[test]
    fn diff_documents_detects_paragraph_content_layout_and_control_order() {
        let paragraph = Paragraph {
            char_count: 4,
            para_shape_id: 2,
            text: "원본".to_string(),
            char_shapes: vec![CharShapeRef {
                start_pos: 0,
                char_shape_id: 3,
            }],
            line_segs: vec![LineSeg {
                line_height: 900,
                ..Default::default()
            }],
            tab_extended: vec![[1, 2, 3, 4, 5, 6, 7]],
            controls: vec![
                Control::Bookmark(Bookmark::default()),
                Control::Hyperlink(Hyperlink::default()),
            ],
            ..Default::default()
        };
        let mut expected = Document::default();
        expected.sections.push(Section {
            paragraphs: vec![paragraph],
            ..Default::default()
        });
        let mut actual = expected.clone();
        let actual_paragraph = &mut actual.sections[0].paragraphs[0];
        actual_paragraph.text = "수정".to_string();
        actual_paragraph.para_shape_id = 4;
        actual_paragraph.char_shapes[0].char_shape_id = 5;
        actual_paragraph.line_segs[0].line_height = 901;
        actual_paragraph.tab_extended[0][3] = 40;
        actual_paragraph.controls.swap(0, 1);

        let diff = diff_documents(&expected, &actual);
        let base = "sections[0].paragraphs[0]";
        assert_changed(&diff, &format!("{base}.text"));
        assert_changed(&diff, &format!("{base}.para_shape_id"));
        assert_changed(&diff, &format!("{base}.char_shapes[0].char_shape_id"));
        assert_changed(&diff, &format!("{base}.line_segs[0].line_height"));
        assert_changed(&diff, &format!("{base}.tab_extended[0][3]"));
        assert_changed(&diff, &format!("{base}.controls[0].variant"));
        assert_changed(&diff, &format!("{base}.controls[1].variant"));
    }

    #[test]
    fn diff_documents_detects_para_tab_section_and_page_values() {
        let mut expected = Document::default();
        expected.doc_info.para_shapes.push(ParaShape {
            margin_left: 100,
            indent: -200,
            spacing_before: 300,
            spacing_after: 400,
            ..Default::default()
        });
        expected.doc_info.tab_defs.push(TabDef {
            attr: 7,
            tabs: vec![TabItem {
                position: 1200,
                tab_type: 1,
                fill_type: 2,
            }],
            ..Default::default()
        });
        expected.sections.push(Section::default());
        expected.sections[0].section_def.page_num = 3;
        expected.sections[0].section_def.page_def.width = 59_500;
        expected.sections[0].section_def.page_def.margin_top = 8_500;

        let mut actual = expected.clone();
        actual.doc_info.para_shapes[0].indent = 0;
        actual.doc_info.para_shapes[0].spacing_after = 0;
        actual.doc_info.tab_defs[0].attr = 0;
        actual.doc_info.tab_defs[0].tabs[0].position = 0;
        actual.sections[0].section_def.page_num = 0;
        actual.sections[0].section_def.page_def.width = 0;
        actual.sections[0].section_def.page_def.margin_top = 0;

        let diff = diff_documents(&expected, &actual);
        assert_changed(&diff, "doc_info.para_shapes[0].indent");
        assert_changed(&diff, "doc_info.para_shapes[0].spacing_after");
        assert_changed(&diff, "doc_info.tab_defs[0].attr");
        assert_changed(&diff, "doc_info.tab_defs[0].tabs[0].position");
        assert_changed(&diff, "sections[0].section_def.page_num");
        assert_changed(&diff, "sections[0].section_def.page_def.width");
        assert_changed(&diff, "sections[0].section_def.page_def.margin_top");
    }

    #[test]
    fn diff_documents_detects_bin_data_id_and_same_length_tampering() {
        let mut expected = Document::default();
        expected.bin_data_content.push(BinDataContent {
            id: 7,
            data: b"abc".to_vec(),
            extension: "png".to_string(),
        });
        let mut actual = expected.clone();
        actual.bin_data_content[0].id = 8;
        actual.bin_data_content[0].data = b"abd".to_vec();

        let diff = diff_documents(&expected, &actual);
        assert_changed(&diff, "bin_data_content[0].id");
        assert_changed(&diff, "bin_data_content[0].data.fnv1a64");
        assert!(!diff
            .differences
            .iter()
            .any(|item| item.path == "bin_data_content[0].data.length"));
    }

    #[test]
    fn diff_documents_recurses_into_table_cell_paragraphs() {
        let nested = Paragraph {
            text: "셀 원본".to_string(),
            ..Default::default()
        };
        let table = Table {
            cells: vec![Cell {
                paragraphs: vec![nested],
                ..Default::default()
            }],
            ..Default::default()
        };
        let outer = Paragraph {
            controls: vec![Control::Table(Box::new(table))],
            ..Default::default()
        };
        let mut expected = Document::default();
        expected.sections.push(Section {
            paragraphs: vec![outer],
            ..Default::default()
        });
        let mut actual = expected.clone();
        if let Control::Table(table) = &mut actual.sections[0].paragraphs[0].controls[0] {
            table.cells[0].paragraphs[0].text = "셀 수정".to_string();
        }

        let diff = diff_documents(&expected, &actual);
        assert_changed(
            &diff,
            "sections[0].paragraphs[0].controls[0].table.cells[0].paragraphs[0].text",
        );
    }

    #[test]
    fn diff_documents_detects_doc_info_definition_value_tampering() {
        let mut expected = Document::default();
        expected.doc_info.font_faces.push(vec![Font {
            name: "문서 글꼴".to_string(),
            alt_type: 1,
            ..Default::default()
        }]);

        let mut char_shape = CharShape::default();
        char_shape.spacings[0] = -4;
        char_shape.base_size = 1_000;
        expected.doc_info.char_shapes.push(char_shape);

        let mut border_fill = BorderFill::default();
        border_fill.borders[0].color = 0x0011_2233;
        border_fill.fill.fill_type = FillType::Solid;
        border_fill.fill.solid = Some(SolidFill {
            background_color: 0x0044_5566,
            ..Default::default()
        });
        expected.doc_info.border_fills.push(border_fill);

        let mut numbering = Numbering::default();
        numbering.heads[1].text_distance = 120;
        numbering.level_formats[1] = "^2.".to_string();
        expected.doc_info.numberings.push(numbering);
        expected.doc_info.bullets.push(Bullet {
            bullet_char: '●',
            ..Default::default()
        });
        expected.doc_info.styles.push(Style {
            local_name: "본문".to_string(),
            char_shape_id: 2,
            ..Default::default()
        });

        let mut actual = expected.clone();
        actual.doc_info.font_faces[0][0].name = "대체 글꼴".to_string();
        actual.doc_info.char_shapes[0].spacings[0] = -39;
        actual.doc_info.border_fills[0].borders[0].color = 0;
        actual.doc_info.border_fills[0]
            .fill
            .solid
            .as_mut()
            .expect("solid fill")
            .background_color = 0;
        actual.doc_info.numberings[0].heads[1].text_distance = 0;
        actual.doc_info.numberings[0].level_formats[1].clear();
        actual.doc_info.bullets[0].bullet_char = '○';
        actual.doc_info.styles[0].char_shape_id = 0;

        let diff = diff_documents(&expected, &actual);
        assert_changed(&diff, "doc_info.font_faces[0][0].name");
        assert_changed(&diff, "doc_info.char_shapes[0].spacings[0]");
        assert_changed(&diff, "doc_info.border_fills[0].borders[0].color");
        assert_changed(
            &diff,
            "doc_info.border_fills[0].fill.solid.background_color",
        );
        assert_changed(&diff, "doc_info.numberings[0].heads[1].text_distance");
        assert_changed(&diff, "doc_info.numberings[0].level_formats[1]");
        assert_changed(&diff, "doc_info.bullets[0].bullet_char");
        assert_changed(&diff, "doc_info.styles[0].char_shape_id");
    }

    #[test]
    fn diff_documents_detects_table_geometry_cell_zone_and_caption_tampering() {
        let table = Table {
            attr: 1,
            locked: true,
            table_role: Some("payload_table".to_string()),
            row_count: 1,
            col_count: 1,
            cell_spacing: 25,
            padding: Padding {
                left: 10,
                right: 20,
                top: 30,
                bottom: 40,
            },
            row_sizes: vec![1],
            border_fill_id: 2,
            zones: vec![TableZone {
                start_col: 0,
                start_row: 0,
                end_col: 0,
                end_row: 0,
                border_fill_id: 3,
            }],
            cells: vec![Cell {
                col: 0,
                row: 0,
                col_span: 1,
                row_span: 1,
                width: 20_000,
                height: 5_000,
                padding: Padding {
                    left: 50,
                    ..Default::default()
                },
                border_fill_id: 4,
                paragraphs: vec![Paragraph {
                    text: "셀".to_string(),
                    ..Default::default()
                }],
                apply_inner_margin: true,
                is_header: true,
                field_name: Some("입력셀".to_string()),
                ..Default::default()
            }],
            caption: Some(Caption {
                width: 8_000,
                paragraphs: vec![Paragraph {
                    text: "표 설명".to_string(),
                    ..Default::default()
                }],
                ..Default::default()
            }),
            common: CommonObjAttr {
                width: 20_000,
                height: 5_000,
                ..Default::default()
            },
            outer_margin_left: 100,
            ..Default::default()
        };
        let expected = document_with_controls(vec![Control::Table(Box::new(table))]);
        let mut actual = expected.clone();
        let Control::Table(table) = &mut actual.sections[0].paragraphs[0].controls[0] else {
            panic!("table control")
        };
        table.locked = false;
        table.row_sizes[0] = 2;
        table.zones[0].border_fill_id = 0;
        table.common.width = 0;
        table.caption.as_mut().expect("caption").width = 0;
        table.caption.as_mut().expect("caption").paragraphs[0]
            .text
            .clear();
        table.cells[0].col_span = 2;
        table.cells[0].height = 0;
        table.cells[0].padding.left = 0;
        table.cells[0].is_header = false;
        table.cells[0].field_name = None;

        let diff = diff_documents(&expected, &actual);
        let base = "sections[0].paragraphs[0].controls[0].table";
        assert_changed(&diff, &format!("{base}.locked"));
        assert_changed(&diff, &format!("{base}.row_sizes[0]"));
        assert_changed(&diff, &format!("{base}.zones[0].border_fill_id"));
        assert_changed(&diff, &format!("{base}.common.width"));
        assert_changed(&diff, &format!("{base}.caption.width"));
        assert_changed(&diff, &format!("{base}.caption.paragraphs[0].text"));
        assert_changed(&diff, &format!("{base}.cells[0].col_span"));
        assert_changed(&diff, &format!("{base}.cells[0].height"));
        assert_changed(&diff, &format!("{base}.cells[0].padding.left"));
        assert_changed(&diff, &format!("{base}.cells[0].is_header"));
        assert_changed(&diff, &format!("{base}.cells[0].field_name"));
    }

    #[test]
    fn diff_documents_detects_control_payload_tampering() {
        let controls = vec![
            Control::ColumnDef(ColumnDef {
                widths: vec![10_000],
                ..Default::default()
            }),
            Control::Equation(Box::new(Equation {
                script: "1 over 2".to_string(),
                ..Default::default()
            })),
            Control::AutoNumber(AutoNumber {
                number: 3,
                ..Default::default()
            }),
            Control::NewNumber(NewNumber {
                number: 4,
                ..Default::default()
            }),
            Control::PageNumberPos(PageNumberPos {
                position: 2,
                ..Default::default()
            }),
            Control::Bookmark(Bookmark {
                name: "위치".to_string(),
            }),
            Control::Hyperlink(Hyperlink {
                url: "https://example.invalid".to_string(),
                text: "링크".to_string(),
            }),
            Control::Ruby(Ruby {
                ruby_text: "덧말".to_string(),
                alignment: 1,
            }),
            Control::CharOverlap(CharOverlap {
                chars: vec!['가', '나'],
                expansion: 2,
                char_shape_ids: vec![1, 2],
                ..Default::default()
            }),
            Control::PageHide(PageHide {
                hide_header: true,
                ..Default::default()
            }),
            Control::Field(Field {
                command: "command".to_string(),
                properties: 1,
                ..Default::default()
            }),
            Control::Form(Box::new(FormObject {
                name: "form".to_string(),
                properties: HashMap::from([
                    ("zeta".to_string(), "2".to_string()),
                    ("alpha".to_string(), "1".to_string()),
                ]),
                ..Default::default()
            })),
        ];
        let expected = document_with_controls(controls);
        let mut actual = expected.clone();
        let paragraph = &mut actual.sections[0].paragraphs[0];
        let Control::ColumnDef(column) = &mut paragraph.controls[0] else {
            panic!("column")
        };
        column.widths[0] = 0;
        let Control::Equation(equation) = &mut paragraph.controls[1] else {
            panic!("equation")
        };
        equation.script.clear();
        let Control::AutoNumber(number) = &mut paragraph.controls[2] else {
            panic!("auto number")
        };
        number.number = 0;
        let Control::NewNumber(number) = &mut paragraph.controls[3] else {
            panic!("new number")
        };
        number.number = 0;
        let Control::PageNumberPos(position) = &mut paragraph.controls[4] else {
            panic!("page number position")
        };
        position.position = 0;
        let Control::Bookmark(bookmark) = &mut paragraph.controls[5] else {
            panic!("bookmark")
        };
        bookmark.name.clear();
        let Control::Hyperlink(link) = &mut paragraph.controls[6] else {
            panic!("hyperlink")
        };
        link.url.clear();
        let Control::Ruby(ruby) = &mut paragraph.controls[7] else {
            panic!("ruby")
        };
        ruby.ruby_text.clear();
        let Control::CharOverlap(overlap) = &mut paragraph.controls[8] else {
            panic!("char overlap")
        };
        overlap.expansion = 0;
        let Control::PageHide(page_hide) = &mut paragraph.controls[9] else {
            panic!("page hide")
        };
        page_hide.hide_header = false;
        let Control::Field(field) = &mut paragraph.controls[10] else {
            panic!("field")
        };
        field.properties = 0;
        let Control::Form(form) = &mut paragraph.controls[11] else {
            panic!("form")
        };
        form.properties
            .insert("alpha".to_string(), "changed".to_string());

        let diff = diff_documents(&expected, &actual);
        let base = "sections[0].paragraphs[0].controls";
        assert_changed(&diff, &format!("{base}[0].column_def.widths[0]"));
        assert_changed(&diff, &format!("{base}[1].equation.script"));
        assert_changed(&diff, &format!("{base}[2].auto_number.number"));
        assert_changed(&diff, &format!("{base}[3].new_number.number"));
        assert_changed(&diff, &format!("{base}[4].page_number_pos.position"));
        assert_changed(&diff, &format!("{base}[5].bookmark.name"));
        assert_changed(&diff, &format!("{base}[6].hyperlink.url"));
        assert_changed(&diff, &format!("{base}[7].ruby.ruby_text"));
        assert_changed(&diff, &format!("{base}[8].char_overlap.expansion"));
        assert_changed(&diff, &format!("{base}[9].page_hide.hide_header"));
        assert_changed(&diff, &format!("{base}[10].field.properties"));
        assert_changed(&diff, &format!("{base}[11].form.properties[\"alpha\"]"));
    }

    #[test]
    fn diff_documents_sorts_form_properties_and_excludes_runtime_fields() {
        let table = Table {
            cells: vec![Cell::default()],
            ..Default::default()
        };
        let form = FormObject {
            properties: HashMap::from([
                ("alpha".to_string(), "1".to_string()),
                ("beta".to_string(), "2".to_string()),
            ]),
            ..Default::default()
        };
        let expected = document_with_controls(vec![
            Control::Table(Box::new(table)),
            Control::AutoNumber(AutoNumber::default()),
            Control::Form(Box::new(form)),
        ]);
        let mut actual = expected.clone();
        let paragraph = &mut actual.sections[0].paragraphs[0];
        paragraph.control_mask = u32::MAX;
        paragraph.line_segs_from_source = true;
        let Control::Table(table) = &mut paragraph.controls[0] else {
            panic!("table")
        };
        table.raw_ctrl_data = vec![1];
        table.raw_table_record_attr = 7;
        table.raw_table_record_extra = vec![2];
        table.dirty = true;
        table.cell_grid = vec![Some(0)];
        table.common.raw_extra = vec![3];
        table.cells[0].raw_list_extra = vec![4];
        let Control::AutoNumber(number) = &mut paragraph.controls[1] else {
            panic!("auto number")
        };
        number.assigned_number = 99;
        let Control::Form(form) = &mut paragraph.controls[2] else {
            panic!("form")
        };
        form.properties.clear();
        form.properties.insert("beta".to_string(), "2".to_string());
        form.properties.insert("alpha".to_string(), "1".to_string());

        let diff = diff_documents(&expected, &actual);
        assert!(
            diff.is_empty(),
            "raw/cache/runtime-only fields must not affect semantic diff: {:?}",
            diff.differences
        );
    }

    #[test]
    fn ref_empty_hwpx_semantic_roundtrip_is_lossless() {
        let source = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let expected = parse_hwpx(source).expect("parse ref_empty HWPX");
        let serialized = serialize_hwpx(&expected).expect("serialize ref_empty HWPX");
        let actual = parse_hwpx(&serialized).expect("parse saved ref_empty HWPX");
        let diff = diff_documents(&expected, &actual);
        let mut families = BTreeMap::<String, usize>::new();
        for difference in &diff.differences {
            let mut in_index = false;
            let mut family = String::new();
            for ch in difference.path.chars() {
                match ch {
                    '[' => {
                        in_index = true;
                        family.push_str("[*");
                    }
                    ']' => {
                        in_index = false;
                        family.push(']');
                    }
                    _ if !in_index => family.push(ch),
                    _ => {}
                }
            }
            *families.entry(family).or_default() += 1;
        }
        let mut families = families.into_iter().collect::<Vec<_>>();
        families.sort_by(|left, right| right.1.cmp(&left.1).then_with(|| left.0.cmp(&right.0)));

        assert!(
            diff.is_empty(),
            "ref_empty semantic loss ({} differences) by family:\n{}\nfirst differences:\n{}",
            diff.differences.len(),
            families
                .iter()
                .take(60)
                .map(|(family, count)| format!("{count}: {family}"))
                .collect::<Vec<_>>()
                .join("\n"),
            diff.differences
                .iter()
                .take(80)
                .map(ToString::to_string)
                .collect::<Vec<_>>()
                .join("\n")
        );
    }

    #[test]
    fn blank_hwp_template_semantic_hwpx_roundtrip_is_lossless() {
        let mut core = crate::DocumentCore::new_empty();
        core.create_blank_document_native()
            .expect("create blank document from bundled HWP template");
        let serialized = serialize_hwpx(&core.document).expect("serialize blank document as HWPX");
        let actual = parse_hwpx(&serialized).expect("parse saved blank HWPX");
        let diff = diff_documents(&core.document, &actual);

        assert!(
            diff.is_empty(),
            "blank HWP template semantic loss ({} differences):\n{}",
            diff.differences.len(),
            diff.differences
                .iter()
                .take(250)
                .map(ToString::to_string)
                .collect::<Vec<_>>()
                .join("\n")
        );
    }

    #[test]
    fn text_bullet_semantic_hwpx_roundtrip_is_lossless() {
        let mut core = crate::DocumentCore::new_empty();
        core.create_blank_document_native()
            .expect("create blank document from bundled HWP template");
        core.document.doc_info.bullets.push(Bullet {
            attr: 2 | (1 << 2) | (1 << 3) | (1 << 4) | (8 << 5),
            width_adjust: -120,
            text_distance: 75,
            char_shape_id: 1,
            bullet_char: '◆',
            check_bullet_char: '✓',
            ..Default::default()
        });

        let serialized = serialize_hwpx(&core.document).expect("serialize text bullet as HWPX");
        let actual = parse_hwpx(&serialized).expect("parse saved text bullet HWPX");
        let diff = diff_documents(&core.document, &actual);

        assert!(
            diff.is_empty(),
            "text bullet semantic loss: {:?}",
            diff.differences
        );
    }

    #[test]
    fn image_bullet_export_is_blocked_instead_of_silently_dropped() {
        let mut core = crate::DocumentCore::new_empty();
        core.create_blank_document_native()
            .expect("create blank document from bundled HWP template");
        core.document.doc_info.bullets.push(Bullet {
            bullet_char: '●',
            image_bullet: 3,
            image_data: [1, 2, 3, 4],
            ..Default::default()
        });

        let error = serialize_hwpx(&core.document).expect_err("image bullet must be blocked");
        assert!(
            matches!(error, SerializeError::UnsupportedInput(_)),
            "unexpected error: {error:?}"
        );
        assert!(error.to_string().contains("이미지 글머리표"));
    }
}
