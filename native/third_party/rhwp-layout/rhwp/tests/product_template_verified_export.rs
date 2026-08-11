use std::fs;
use std::io::{Cursor, Read};
use std::path::PathBuf;

use rhwp::model::control::Control;
use rhwp::model::header_footer::HeaderFooterParagraphPath;
use rhwp::parser::hwpx::parse_hwpx;
use rhwp::serializer::hwpx::{serialize_hwpx, serialize_hwpx_verified};

const PRODUCT_TEMPLATES: &[&str] = &[
    "일반보고",
    "말씀자료",
    "이슈분석",
    "지역경찰_부산청",
    "국회요구자료답변",
    "보도자료",
    "gongsang-approval-application",
    "gongsang-investigation-report",
];

fn repository_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .expect("repository root")
}

fn section_xml(hwpx: &[u8]) -> String {
    let mut archive = zip::ZipArchive::new(Cursor::new(hwpx)).expect("open HWPX");
    let mut xml = String::new();
    archive
        .by_name("Contents/section0.xml")
        .expect("section0.xml")
        .read_to_string(&mut xml)
        .expect("read section0.xml");
    xml
}

fn header_suffix_after_first_cell(xml: &str) -> &str {
    let header_start = xml.find("<hp:header").expect("header start");
    let first_cell_end = xml[header_start..]
        .find("</hp:tc>")
        .map(|offset| header_start + offset + "</hp:tc>".len())
        .expect("first header cell end");
    let header_end = xml[first_cell_end..]
        .find("</hp:header>")
        .map(|offset| first_cell_end + offset + "</hp:header>".len())
        .expect("header end");
    &xml[first_cell_end..header_end]
}

fn first_header_cell_paragraph(xml: &str) -> &str {
    let header_start = xml.find("<hp:header").expect("header start");
    let cell_start = xml[header_start..]
        .find("<hp:tc")
        .map(|offset| header_start + offset)
        .expect("first header cell");
    let paragraph_start = xml[cell_start..]
        .find("<hp:p")
        .map(|offset| cell_start + offset)
        .expect("first header cell paragraph");
    let paragraph_end = xml[paragraph_start..]
        .find("</hp:p>")
        .map(|offset| paragraph_start + offset + "</hp:p>".len())
        .expect("first header cell paragraph end");
    &xml[paragraph_start..paragraph_end]
}

fn paragraph_open_tag(paragraph: &str) -> &str {
    &paragraph[..=paragraph.find('>').expect("paragraph open tag end")]
}

fn paragraph_linesegarray(paragraph: &str) -> &str {
    let start = paragraph
        .find("<hp:linesegarray")
        .expect("paragraph linesegarray");
    let end = paragraph[start..]
        .find("</hp:linesegarray>")
        .map(|offset| start + offset + "</hp:linesegarray>".len())
        .expect("paragraph linesegarray end");
    &paragraph[start..end]
}

#[test]
fn product_header_cell_spacing_survives_verified_export_and_reopen() {
    const TARGET_SENTINEL: &str = r#"<?vendor-header-edit value="preserve-me"?>"#;
    const SECOND_RUN_TEXT: &str = "VENDOR_SECOND_RUN";
    let path = repository_root()
        .join("templates")
        .join("일반보고")
        .join("template_raw.hwpx");
    let source = fs::read(&path).expect("read 일반보고 template");
    let mut document = parse_hwpx(&source).expect("parse 일반보고 template");
    let header = document.sections[0]
        .paragraphs
        .iter_mut()
        .flat_map(|paragraph| &mut paragraph.controls)
        .find_map(|control| match control {
            Control::Header(header) => Some(header),
            _ => None,
        })
        .expect("header control");
    let raw_header = header.raw_hwpx.as_mut().expect("preserved raw header");
    raw_header.xml = raw_header.xml.replacen(
        "</hp:run>",
        &format!(
            "</hp:run>{TARGET_SENTINEL}<hp:run charPrIDRef=\"0\"><hp:t>{SECOND_RUN_TEXT}</hp:t></hp:run>"
        ),
        1,
    );
    let sentinelized_source = serialize_hwpx(&document).expect("materialize sentinel fixture");
    let sentinelized_section = section_xml(&sentinelized_source);
    let sentinelized_target = first_header_cell_paragraph(&sentinelized_section);
    let original_target_open_tag = paragraph_open_tag(sentinelized_target).to_string();
    let original_target_linesegs = paragraph_linesegarray(sentinelized_target).to_string();
    document = parse_hwpx(&sentinelized_source).expect("reparse sentinel fixture");

    let base_char_shape_id = document.sections[0]
        .paragraphs
        .iter()
        .flat_map(|paragraph| &paragraph.controls)
        .find_map(|control| match control {
            Control::Header(header) => header.paragraphs.iter().find_map(|paragraph| {
                paragraph.controls.iter().find_map(|control| match control {
                    Control::Table(table) => table.cells[0].paragraphs[0]
                        .char_shapes
                        .first()
                        .map(|shape| shape.char_shape_id as usize),
                    _ => None,
                })
            }),
            _ => None,
        })
        .expect("header table cell char shape");
    let mut edited_char_shape = document.doc_info.char_shapes[base_char_shape_id].clone();
    edited_char_shape.raw_data = None;
    edited_char_shape.raw_hwpx_xml = None;
    edited_char_shape.spacings = [-7; 7];
    let edited_char_shape_id = document.doc_info.char_shapes.len() as u32;
    document.doc_info.char_shapes.push(edited_char_shape);

    let target = document.sections[0]
        .paragraphs
        .iter_mut()
        .flat_map(|paragraph| &mut paragraph.controls)
        .find_map(|control| match control {
            Control::Header(header) => header.paragraphs.iter_mut().find_map(|paragraph| {
                paragraph
                    .controls
                    .iter_mut()
                    .find_map(|control| match control {
                        Control::Table(table) => table.cells[0].paragraphs.get_mut(0),
                        _ => None,
                    })
            }),
            _ => None,
        })
        .expect("header table cell paragraph");
    target.char_shapes[0].char_shape_id = edited_char_shape_id;
    target.line_segs_from_source = false;
    target.line_segs[0].segment_width -= 1;
    document.sections[0]
        .paragraphs
        .iter_mut()
        .flat_map(|paragraph| &mut paragraph.controls)
        .find_map(|control| match control {
            Control::Header(header) => Some(header),
            _ => None,
        })
        .expect("header control")
        .edited_paragraph_paths
        .push(HeaderFooterParagraphPath {
            header_footer_paragraph_index: 0,
            cell_path: vec![(0, 0, 0)],
        });

    let saved = serialize_hwpx_verified(&document).expect("verified header spacing export");
    let saved_section = section_xml(&saved);
    let saved_target = first_header_cell_paragraph(&saved_section);
    assert_eq!(
        saved_target.matches(TARGET_SENTINEL).count(),
        1,
        "unsupported target-paragraph child must occur exactly once"
    );
    let first_run_text = saved_target
        .find("{{부서명@shared}}")
        .expect("first target run text");
    let sentinel = saved_target
        .find(TARGET_SENTINEL)
        .expect("target paragraph sentinel");
    let second_run_text = saved_target
        .find(SECOND_RUN_TEXT)
        .expect("second target run text");
    assert!(
        first_run_text < sentinel && sentinel < second_run_text,
        "vendor child must remain byte-ordered between its corresponding runs"
    );
    assert_eq!(
        paragraph_open_tag(saved_target),
        original_target_open_tag,
        "edited paragraph open-tag attributes must remain byte-identical"
    );
    assert_ne!(
        paragraph_linesegarray(saved_target),
        original_target_linesegs,
        "edited target linesegarray must be replaced"
    );
    assert_eq!(
        header_suffix_after_first_cell(&section_xml(&source)),
        header_suffix_after_first_cell(&saved_section),
        "non-target header cells and closing control XML must remain byte-identical"
    );
    let reopened = parse_hwpx(&saved).expect("reopen header spacing export");
    assert_eq!(
        reopened.doc_info.char_shapes[edited_char_shape_id as usize].spacings,
        [-7; 7]
    );
    serialize_hwpx_verified(&reopened).expect("second verified header spacing export");
}

#[test]
fn product_templates_support_strict_no_edit_verified_export() {
    let root = repository_root();
    for template_id in PRODUCT_TEMPLATES {
        let path = root
            .join("templates")
            .join(template_id)
            .join("template_raw.hwpx");
        let source = fs::read(&path)
            .unwrap_or_else(|error| panic!("read product template {}: {error}", path.display()));
        let document = parse_hwpx(&source)
            .unwrap_or_else(|error| panic!("parse product template {template_id}: {error}"));
        let saved = serialize_hwpx_verified(&document).unwrap_or_else(|error| {
            panic!("strict no-edit export for product template {template_id}: {error}")
        });
        parse_hwpx(&saved)
            .unwrap_or_else(|error| panic!("reopen product template {template_id}: {error}"));
    }
}
