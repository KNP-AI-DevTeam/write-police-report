use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use rhwp::document_core::DocumentCore;
use rhwp::model::control::Control;
use rhwp::model::document::Document;
use rhwp::model::header_footer::HeaderFooterApply;
use rhwp::model::paragraph::Paragraph;
use rhwp::parser::hwpx::parse_hwpx;
use rhwp::serializer::hwpx::roundtrip::diff_preserved_package;
use rhwp::serializer::hwpx::serialize_hwpx_verified;

const SPACINGS: [i8; 7] = [-24; 7];
const SPACING_JSON: &str = r#"{"spacings":[-24,-24,-24,-24,-24,-24,-24]}"#;

#[derive(Debug, Clone, PartialEq, Eq)]
struct ParagraphFact {
    text: String,
    char_shapes: Vec<(u32, u32)>,
    line_segs: Vec<(u32, i32, i32, i32, i32, i32, i32, i32, u32)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct StableParagraphFact {
    text: String,
    line_segs: Vec<(u32, i32, i32, i32, i32, i32, i32, i32, u32)>,
}

#[derive(Debug, Clone, Copy)]
struct BodyCellTarget {
    parent_para_idx: usize,
    control_idx: usize,
    cell_idx: usize,
    cell_para_idx: usize,
}

#[derive(Debug, Clone)]
struct HeaderCellTarget {
    host_para_idx: usize,
    control_idx: usize,
    hf_para_idx: usize,
    apply_to: u8,
    cell_path: Vec<(usize, usize, usize)>,
}

fn repository_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .expect("repository root")
}

fn general_report_core() -> DocumentCore {
    let path = repository_root()
        .join("templates")
        .join("일반보고")
        .join("template_raw.hwpx");
    let source = fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    DocumentCore::from_bytes(&source).expect("open general-report product template")
}

fn paragraph_fact(paragraph: &Paragraph) -> ParagraphFact {
    ParagraphFact {
        text: paragraph.text.clone(),
        char_shapes: paragraph
            .char_shapes
            .iter()
            .map(|shape| (shape.start_pos, shape.char_shape_id))
            .collect(),
        line_segs: paragraph
            .line_segs
            .iter()
            .map(|line| {
                (
                    line.text_start,
                    line.vertical_pos,
                    line.line_height,
                    line.text_height,
                    line.baseline_distance,
                    line.line_spacing,
                    line.column_start,
                    line.segment_width,
                    line.tag,
                )
            })
            .collect(),
    }
}

fn collect_paragraph_facts(document: &Document) -> BTreeMap<String, ParagraphFact> {
    let mut facts = BTreeMap::new();
    for (section_idx, section) in document.sections.iter().enumerate() {
        collect_nested_paragraph_facts(
            &section.paragraphs,
            &format!("sections[{section_idx}].paragraphs"),
            &mut facts,
        );
    }
    facts
}

fn collect_nested_paragraph_facts(
    paragraphs: &[Paragraph],
    prefix: &str,
    facts: &mut BTreeMap<String, ParagraphFact>,
) {
    for (paragraph_idx, paragraph) in paragraphs.iter().enumerate() {
        let path = format!("{prefix}[{paragraph_idx}]");
        facts.insert(path.clone(), paragraph_fact(paragraph));
        for (control_idx, control) in paragraph.controls.iter().enumerate() {
            let control_path = format!("{path}.controls[{control_idx}]");
            match control {
                Control::Table(table) => {
                    for (cell_idx, cell) in table.cells.iter().enumerate() {
                        collect_nested_paragraph_facts(
                            &cell.paragraphs,
                            &format!("{control_path}.table.cells[{cell_idx}].paragraphs"),
                            facts,
                        );
                    }
                }
                Control::Header(header) => collect_nested_paragraph_facts(
                    &header.paragraphs,
                    &format!("{control_path}.header.paragraphs"),
                    facts,
                ),
                Control::Footer(footer) => collect_nested_paragraph_facts(
                    &footer.paragraphs,
                    &format!("{control_path}.footer.paragraphs"),
                    facts,
                ),
                _ => {}
            }
        }
    }
}

fn assert_only_target_paragraph_changed(before: &Document, after: &Document, target_path: &str) {
    let mut before_facts = collect_paragraph_facts(before);
    let mut after_facts = collect_paragraph_facts(after);
    let before_target = before_facts
        .remove(target_path)
        .unwrap_or_else(|| panic!("missing before target: {target_path}"));
    let after_target = after_facts
        .remove(target_path)
        .unwrap_or_else(|| panic!("missing after target: {target_path}"));
    assert_eq!(
        before_facts, after_facts,
        "non-target paragraph facts changed"
    );
    assert_eq!(
        before_target.text, after_target.text,
        "spacing changed text"
    );
    assert_ne!(
        before_target.char_shapes, after_target.char_shapes,
        "target charPr reference did not change"
    );
    assert_ne!(
        before_target.line_segs, after_target.line_segs,
        "target paragraph lineseg did not change"
    );
}

fn stable_paragraph_facts(document: &Document) -> BTreeMap<String, StableParagraphFact> {
    collect_paragraph_facts(document)
        .into_iter()
        .map(|(path, fact)| {
            (
                path,
                StableParagraphFact {
                    text: fact.text,
                    line_segs: fact.line_segs,
                },
            )
        })
        .collect()
}

fn assert_non_target_stable_facts_unchanged(
    before: &Document,
    after: &Document,
    target_path: &str,
) {
    let mut before_facts = stable_paragraph_facts(before);
    let mut after_facts = stable_paragraph_facts(after);
    before_facts
        .remove(target_path)
        .unwrap_or_else(|| panic!("missing before target: {target_path}"));
    after_facts
        .remove(target_path)
        .unwrap_or_else(|| panic!("missing after target: {target_path}"));
    assert_eq!(
        before_facts, after_facts,
        "non-target text or lineseg facts changed after reopen"
    );
}

fn assert_saved_reopened_twice(
    core: &DocumentCore,
    before: &Document,
    target_path: &str,
    target_paragraph: impl Fn(&Document) -> &Paragraph,
) {
    let edited = core.document().clone();
    assert_only_target_paragraph_changed(before, &edited, target_path);
    assert!(
        diff_preserved_package(before, &edited).is_empty(),
        "spacing edit changed preserved package facts before export"
    );

    let first_saved = core
        .export_hwpx_native()
        .expect("first strict verified export");
    let reopened = parse_hwpx(&first_saved).expect("reopen first strict export");
    assert_eq!(
        reopened.doc_info.char_shapes[target_paragraph(&reopened)
            .char_shape_id_at(0)
            .expect("target charPr") as usize]
            .spacings,
        SPACINGS,
        "all seven language spacing values must survive reopen"
    );
    assert_non_target_stable_facts_unchanged(before, &reopened, target_path);
    assert!(
        diff_preserved_package(before, &reopened).is_empty(),
        "spacing export changed non-target package facts"
    );

    let second_saved = serialize_hwpx_verified(&reopened).expect("second strict verified export");
    let reopened_twice = parse_hwpx(&second_saved).expect("reopen second strict export");
    assert_eq!(
        reopened_twice.doc_info.char_shapes[target_paragraph(&reopened_twice)
            .char_shape_id_at(0)
            .expect("target charPr after second reopen")
            as usize]
            .spacings,
        SPACINGS,
        "all seven language spacing values must survive the second reopen"
    );
    assert_non_target_stable_facts_unchanged(before, &reopened_twice, target_path);
    assert!(
        diff_preserved_package(before, &reopened_twice).is_empty(),
        "second spacing export changed non-target package facts"
    );
}

fn first_body_table_target(document: &Document, ordinal: usize) -> BodyCellTarget {
    let mut seen = 0;
    for (parent_para_idx, paragraph) in document.sections[0].paragraphs.iter().enumerate() {
        for (control_idx, control) in paragraph.controls.iter().enumerate() {
            if let Control::Table(table) = control {
                if seen == ordinal {
                    assert!(!table.cells.is_empty(), "target body table has no cells");
                    assert!(
                        !table.cells[0].paragraphs.is_empty(),
                        "target body table cell has no paragraphs"
                    );
                    return BodyCellTarget {
                        parent_para_idx,
                        control_idx,
                        cell_idx: 0,
                        cell_para_idx: 0,
                    };
                }
                seen += 1;
            }
        }
    }
    panic!("body table ordinal {ordinal} was not found")
}

fn body_cell_path(target: BodyCellTarget) -> String {
    format!(
        "sections[0].paragraphs[{}].controls[{}].table.cells[{}].paragraphs[{}]",
        target.parent_para_idx, target.control_idx, target.cell_idx, target.cell_para_idx
    )
}

fn body_cell_paragraph(document: &Document, target: BodyCellTarget) -> &Paragraph {
    let Control::Table(table) =
        &document.sections[0].paragraphs[target.parent_para_idx].controls[target.control_idx]
    else {
        panic!("body target is no longer a table")
    };
    &table.cells[target.cell_idx].paragraphs[target.cell_para_idx]
}

fn first_header_cell_target(document: &Document) -> HeaderCellTarget {
    for (host_para_idx, paragraph) in document.sections[0].paragraphs.iter().enumerate() {
        for (control_idx, control) in paragraph.controls.iter().enumerate() {
            if let Control::Header(header) = control {
                for (hf_para_idx, header_paragraph) in header.paragraphs.iter().enumerate() {
                    for (table_control_idx, nested) in header_paragraph.controls.iter().enumerate()
                    {
                        if let Control::Table(table) = nested {
                            assert!(!table.cells[0].paragraphs.is_empty());
                            return HeaderCellTarget {
                                host_para_idx,
                                control_idx,
                                hf_para_idx,
                                apply_to: match header.apply_to {
                                    HeaderFooterApply::Both => 0,
                                    HeaderFooterApply::Even => 1,
                                    HeaderFooterApply::Odd => 2,
                                },
                                cell_path: vec![(table_control_idx, 0, 0)],
                            };
                        }
                    }
                }
            }
        }
    }
    panic!("actual header table cell was not found")
}

fn header_cell_path(target: &HeaderCellTarget) -> String {
    let (table_control_idx, cell_idx, cell_para_idx) = target.cell_path[0];
    format!(
        "sections[0].paragraphs[{}].controls[{}].header.paragraphs[{}].controls[{}].table.cells[{}].paragraphs[{}]",
        target.host_para_idx,
        target.control_idx,
        target.hf_para_idx,
        table_control_idx,
        cell_idx,
        cell_para_idx
    )
}

fn header_cell_paragraph<'a>(document: &'a Document, target: &HeaderCellTarget) -> &'a Paragraph {
    let Control::Header(header) =
        &document.sections[0].paragraphs[target.host_para_idx].controls[target.control_idx]
    else {
        panic!("header target is no longer a header")
    };
    let (table_control_idx, cell_idx, cell_para_idx) = target.cell_path[0];
    let Control::Table(table) = &header.paragraphs[target.hf_para_idx].controls[table_control_idx]
    else {
        panic!("header target is no longer a table")
    };
    &table.cells[cell_idx].paragraphs[cell_para_idx]
}

#[test]
fn general_report_fixed_title_table_spacing_survives_strict_save_reopen_matrix() {
    let mut core = general_report_core();
    let before = core.document().clone();
    let target = first_body_table_target(core.document(), 0);
    let target_path = body_cell_path(target);
    let end = body_cell_paragraph(core.document(), target)
        .text
        .chars()
        .count()
        .min(4);
    assert!(end > 0, "fixed title table target must contain text");

    core.apply_char_format_in_cell_native(
        0,
        target.parent_para_idx,
        target.control_idx,
        target.cell_idx,
        target.cell_para_idx,
        0,
        end,
        SPACING_JSON,
    )
    .expect("apply fixed-title-table spacing");

    assert_saved_reopened_twice(&core, &before, &target_path, |document| {
        body_cell_paragraph(document, target)
    });
}

#[test]
fn actual_header_table_cell_spacing_survives_strict_save_reopen_matrix() {
    let mut core = general_report_core();
    let before = core.document().clone();
    let target = first_header_cell_target(core.document());
    let target_path = header_cell_path(&target);
    let end = header_cell_paragraph(core.document(), &target)
        .text
        .chars()
        .count()
        .min(4);
    assert!(end > 0, "actual header table target must contain text");

    core.apply_char_format_in_hf_cell_by_path_native(
        0,
        true,
        target.apply_to,
        target.hf_para_idx,
        &target.cell_path,
        0,
        end,
        SPACING_JSON,
    )
    .expect("apply actual-header-cell spacing");

    assert_saved_reopened_twice(&core, &before, &target_path, |document| {
        header_cell_paragraph(document, &target)
    });
}

#[test]
fn payload_body_table_cell_spacing_survives_strict_save_reopen_matrix() {
    let mut core = DocumentCore::new_empty();
    core.create_blank_document_native().expect("blank document");
    core.create_table_native(0, 0, 0, 1, 1)
        .expect("create payload body table");
    let target = first_body_table_target(core.document(), 0);
    core.insert_text_in_cell_native(
        0,
        target.parent_para_idx,
        target.control_idx,
        target.cell_idx,
        target.cell_para_idx,
        0,
        "동적 본문 표 셀의 자간 저장과 재열기 검증 문장입니다. \
         같은 셀 안에서 여러 줄이 만들어질 만큼 충분히 긴 본문을 사용해 \
         자간 변경이 줄 배치 정보에만 반영되는지 확인합니다. \
         이 문장은 특정 예시 결과를 유도하지 않고 일반적인 표 셀 재조판을 검증합니다.",
    )
    .expect("insert payload body table text");
    let mut document = core.document().clone();
    let Control::Table(table) =
        &mut document.sections[0].paragraphs[target.parent_para_idx].controls[target.control_idx]
    else {
        panic!("created control is not a table")
    };
    table.table_role = Some("payload_table".to_string());
    core.set_document(document);
    let baseline_bytes = core
        .export_hwpx_native()
        .expect("materialize payload body table baseline");
    core = DocumentCore::from_bytes(&baseline_bytes).expect("reopen payload body table baseline");
    let target = first_body_table_target(core.document(), 0);
    let before = core.document().clone();
    let target_path = body_cell_path(target);

    core.apply_char_format_in_cell_native(
        0,
        target.parent_para_idx,
        target.control_idx,
        target.cell_idx,
        target.cell_para_idx,
        0,
        8,
        SPACING_JSON,
    )
    .expect("apply payload-body-table spacing");

    assert_saved_reopened_twice(&core, &before, &target_path, |document| {
        body_cell_paragraph(document, target)
    });
}

#[test]
fn body_paragraph_spacing_survives_strict_save_reopen_matrix() {
    let mut core = general_report_core();
    let para_idx = core.document().sections[0]
        .paragraphs
        .iter()
        .position(|paragraph| !paragraph.text.is_empty() && paragraph.controls.is_empty())
        .expect("general-report body paragraph with text");
    let before = core.document().clone();
    let target_path = format!("sections[0].paragraphs[{para_idx}]");
    let end = core.document().sections[0].paragraphs[para_idx]
        .text
        .chars()
        .count()
        .min(4);

    core.apply_char_format_native(0, para_idx, 0, end, SPACING_JSON)
        .expect("apply body-paragraph spacing");

    assert_saved_reopened_twice(&core, &before, &target_path, |document| {
        &document.sections[0].paragraphs[para_idx]
    });
}

#[test]
fn major_work_image_bullet_fixture_remains_explicitly_unsupported() {
    let path = repository_root()
        .join("templates")
        .join("주요업무")
        .join("template_raw.hwpx");
    let source = fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    let error = match DocumentCore::from_bytes(&source) {
        Ok(_) => panic!("image-bullet fixture must remain explicitly unsupported"),
        Err(error) => error,
    };
    assert!(
        error.to_string().contains("이미지 글머리표")
            && error
                .to_string()
                .contains("손실 없이 편집 저장할 수 없습니다"),
        "unsupported result must identify the image-bullet preservation boundary: {error}"
    );
}
