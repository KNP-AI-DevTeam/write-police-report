//! Contents/section{N}.xml — Section 본문 직렬화
//!
//! Stage 2 (#182): 기존 템플릿 기반 구조를 유지하되, `<hp:p>` 와 `<hp:run>` 의 속성을
//! IR에서 가져와 동적으로 생성한다. `secPr`/`pagePr`/`grid` 등 섹션 정의는 템플릿 보존
//! (IR에 대응 필드가 더 담길 때까지 점진적으로 동적화 예정).
//!
//! Stage #177 (2026-04-18): `<hp:lineseg>` 직렬화를 IR 기반으로 전환.
//! `Paragraph.line_segs` 의 6개 필드(line_height, text_height, baseline_distance,
//! line_spacing, column_start/segment_width, tag)를 그대로 출력하여 **원본 lineseg 값
//! 보존**. rhwp 는 자신의 문서에서 새로 부정확한 값을 생산하지 않는다.
//!
//! IR 매핑 관행:
//!   - `section.paragraphs` 여러 개 = 하드 문단 경계 (`<hp:p>` 여러 개)
//!   - `paragraph.text` 내 `\n` = 소프트 라인브레이크 (`<hp:lineBreak/>`, 같은 문단 내)
//!   - `paragraph.text` 내 `\t` = 탭 (`<hp:tab width=... leader="0" type="1"/>`)
//!   - `paragraph.para_shape_id` → `<hp:p paraPrIDRef>`
//!   - `paragraph.style_id` → `<hp:p styleIDRef>`
//!   - `paragraph.column_type` → `<hp:p pageBreak/columnBreak>`
//!   - `paragraph.char_shapes` → 텍스트 구간별 `<hp:run charPrIDRef>`
//!   - `paragraph.line_segs[i]` → 각 `<hp:lineseg>` 속성 (6개 필드 그대로 출력)

use crate::model::control::{
    AutoNumber, AutoNumberType, CharOverlap, Control, Equation, Hyperlink, NewNumber, PageHide,
    PageNumberPos, Ruby,
};
use crate::model::document::{Document, Section};
use crate::model::footnote::{
    Endnote, Footnote, FootnoteNumbering, FootnotePlacement, FootnoteShape, NumberFormat,
};
use crate::model::header_footer::{Footer, Header, HeaderFooterApply, HeaderFooterParagraphPath};
use crate::model::page::{
    BindingMethod, ColumnDef, ColumnDirection, ColumnType, PageBorderFill, PageDef,
};
use crate::model::paragraph::{ColumnBreakType, LineSeg, Paragraph};
use crate::model::shape::{HorzAlign, HorzRelTo, TextWrap, VertAlign, VertRelTo};
use crate::model::HwpxRawFragment;

use quick_xml::events::{BytesStart, Event};
use quick_xml::{Reader, Writer};

use super::context::SerializeContext;
use super::text_runs;
use super::utils::xml_escape;
use super::SerializeError;

const EMPTY_SECTION_XML: &str = include_str!("templates/empty_section0.xml");
const LINESEG_SLOT_OPEN: &str = "<hp:linesegarray>";
const LINESEG_SLOT_CLOSE: &str = "</hp:linesegarray>";
const PARA_CLOSE: &str = "</hp:p></hs:sec>";

// 템플릿 내 첫 <hp:p> 태그의 실제 문자열 (id="3121190098" 랜덤 해시 포함).
// 템플릿은 정적이므로 이 문자열이 고정 위치에 있음이 보장됨.
const TEMPLATE_FIRST_P_TAG: &str = r#"<hp:p id="3121190098" paraPrIDRef="0" styleIDRef="0" pageBreak="0" columnBreak="0" merged="0">"#;
const TEMPLATE_PAGE_PR: &str = r#"<hp:pagePr landscape="WIDELY" width="59528" height="84186" gutterType="LEFT_ONLY"><hp:margin header="4252" footer="4252" gutter="0" left="8504" right="8504" top="5668" bottom="4252"/></hp:pagePr>"#;
const TEMPLATE_SEC_PR_OPEN: &str = r#"<hp:secPr id="" textDirection="HORIZONTAL" spaceColumns="1134" tabStop="8000" outlineShapeIDRef="1" memoShapeIDRef="0" textVerticalWidthHead="0" masterPageCnt="0">"#;
const TEMPLATE_START_NUM: &str =
    r#"<hp:startNum pageStartsOn="BOTH" page="0" pic="0" tbl="0" equation="0"/>"#;
const TEMPLATE_VISIBILITY: &str = r#"<hp:visibility hideFirstHeader="0" hideFirstFooter="0" hideFirstMasterPage="0" border="SHOW_ALL" fill="SHOW_ALL" hideFirstPageNum="0" hideFirstEmptyLine="0" showLineNumber="0"/>"#;
const TEMPLATE_COLUMN_CTRL: &str = r#"<hp:ctrl><hp:colPr id="" type="NEWSPAPER" layout="LEFT" colCount="1" sameSz="1" sameGap="0"/></hp:ctrl>"#;
const TEMPLATE_TEXT_RUN: &str = r#"<hp:run charPrIDRef="0"><hp:t/></hp:run>"#;

/// 레퍼런스 기준 줄 레이아웃 파라미터.
const VERT_STEP: u32 = 1600; // vertsize(1000) + spacing(600)
const LINE_FLAGS: u32 = 393216;
const HORZ_SIZE: u32 = 42520;
/// Stage 2 진입점. `ctx` 는 Stage 3+ 에서 파라미터 검증에 사용.
pub fn write_section(
    section: &Section,
    _doc: &Document,
    _index: usize,
    ctx: &mut SerializeContext,
) -> Result<Vec<u8>, SerializeError> {
    validate_section_def_aliases(section)?;
    let mut vert_cursor: u32 = 0;

    let first_para = section.paragraphs.first();
    let (first_runs, first_linesegs, first_advance) = match first_para {
        Some(p) => render_paragraph_parts(p, vert_cursor, ctx)?,
        None => render_paragraph_parts_for_text("", vert_cursor),
    };
    vert_cursor = first_advance;

    // 본문 run 안에 표·머리말처럼 자체 linesegarray를 가진 컨트롤이 들어갈 수 있으므로,
    // 템플릿 본문 lineseg 슬롯을 먼저 채운 뒤 run 콘텐츠를 삽입한다.
    let mut out = replace_first_linesegs(EMPTY_SECTION_XML, &first_linesegs);
    out = out.replacen(TEMPLATE_TEXT_RUN, &first_runs, 1);
    if let Some(raw) = section.section_def.raw_hwpx.as_ref() {
        validate_preserved_section_def_edits(&section.section_def)?;
        let sec_pr = rewrite_preserved_sec_pr(&raw.xml, &section.section_def)?;
        out = replace_template_sec_pr(&out, &sec_pr)?;
    } else {
        validate_generated_section_def(&section.section_def)?;
        out = replace_section_def(&out, &section.section_def);
        out = replace_section_page_pr(&out, &section.section_def.page_def);
    }
    if first_para.is_some_and(|para| {
        para.controls
            .iter()
            .any(|control| matches!(control, Control::ColumnDef(_)))
    }) {
        // `empty_section0.xml`의 기본 단 정의와 IR에서 직렬화하는 단 정의가 중복되지 않게 한다.
        out = out.replacen(TEMPLATE_COLUMN_CTRL, "", 1);
    }

    // 첫 문단 `<hp:p>` 태그를 IR 기반 속성으로 교체
    if let Some(p) = first_para {
        let new_p_tag = render_hp_p_open(p, 0);
        out = out.replacen(TEMPLATE_FIRST_P_TAG, &new_p_tag, 1);
    }

    // 추가 문단: `</hp:p></hs:sec>` 직전에 `<hp:p>` 요소를 삽입.
    if section.paragraphs.len() > 1 {
        let mut extra = String::new();
        for (idx, p) in section.paragraphs.iter().enumerate().skip(1) {
            let (runs, linesegs, advance) = render_paragraph_parts(p, vert_cursor, ctx)?;
            vert_cursor = advance;
            extra.push_str(&render_hp_p_open(p, idx as u32));
            extra.push_str(&runs);
            extra.push_str(r#"<hp:linesegarray>"#);
            extra.push_str(&linesegs);
            extra.push_str(r#"</hp:linesegarray></hp:p>"#);
        }
        out = out.replacen(PARA_CLOSE, &format!("</hp:p>{}</hs:sec>", extra), 1);
    }

    out = add_preserved_namespace_declarations(out, section);
    Ok(out.into_bytes())
}

fn replace_section_def(
    section_xml: &str,
    section_def: &crate::model::document::SectionDef,
) -> String {
    let text_direction = if section_def.text_direction == 1 {
        "VERTICAL"
    } else {
        "HORIZONTAL"
    };
    let sec_pr_open = format!(
        r#"<hp:secPr id="" textDirection="{}" spaceColumns="{}" tabStop="{}" outlineShapeIDRef="{}" memoShapeIDRef="0" textVerticalWidthHead="0" masterPageCnt="{}">"#,
        text_direction,
        section_def.column_spacing,
        section_def.default_tab_spacing,
        section_def.outline_numbering_id,
        section_def.master_pages.len(),
    );
    let page_starts_on = match section_def.page_num_type {
        1 => "ODD",
        2 => "EVEN",
        _ => "BOTH",
    };
    let start_num = format!(
        r#"<hp:startNum pageStartsOn="{}" page="{}" pic="{}" tbl="{}" equation="{}"/>"#,
        page_starts_on,
        section_def.page_num,
        section_def.picture_num,
        section_def.table_num,
        section_def.equation_num,
    );
    let visibility = format!(
        r#"<hp:visibility hideFirstHeader="{}" hideFirstFooter="{}" hideFirstMasterPage="{}" border="{}" fill="{}" hideFirstPageNum="0" hideFirstEmptyLine="{}" showLineNumber="0"/>"#,
        bool01(section_def.hide_header),
        bool01(section_def.hide_footer),
        bool01(section_def.hide_master_page),
        if section_def.hide_border {
            "HIDE_ALL"
        } else {
            "SHOW_ALL"
        },
        if section_def.hide_fill {
            "HIDE_ALL"
        } else {
            "SHOW_ALL"
        },
        bool01(section_def.hide_empty_line),
    );

    section_xml
        .replacen(TEMPLATE_SEC_PR_OPEN, &sec_pr_open, 1)
        .replacen(TEMPLATE_START_NUM, &start_num, 1)
        .replacen(TEMPLATE_VISIBILITY, &visibility, 1)
}

fn replace_template_sec_pr(section_xml: &str, sec_pr: &str) -> Result<String, SerializeError> {
    let start = section_xml.find(TEMPLATE_SEC_PR_OPEN).ok_or_else(|| {
        SerializeError::XmlError("section template secPr 시작 요소를 찾을 수 없습니다".to_string())
    })?;
    let relative_end = section_xml[start..].find("</hp:secPr>").ok_or_else(|| {
        SerializeError::XmlError("section template secPr 종료 요소를 찾을 수 없습니다".to_string())
    })?;
    let end = start + relative_end + "</hp:secPr>".len();
    let mut output = section_xml.to_string();
    output.replace_range(start..end, sec_pr);
    Ok(output)
}

fn rewrite_preserved_sec_pr(
    raw_xml: &str,
    section_def: &crate::model::document::SectionDef,
) -> Result<String, SerializeError> {
    let mut reader = Reader::from_str(raw_xml);
    let mut writer = Writer::new(Vec::new());
    let mut buf = Vec::new();
    let mut ancestors = Vec::<String>::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(element)) => {
                let local = xml_local_name(element.name().as_ref());
                let parent = ancestors.last().map(String::as_str);
                let rewritten =
                    rewrite_sec_pr_element(&element, &reader, &local, parent, section_def)?;
                writer
                    .write_event(Event::Start(rewritten))
                    .map_err(|error| SerializeError::XmlError(error.to_string()))?;
                ancestors.push(local);
            }
            Ok(Event::Empty(element)) => {
                let local = xml_local_name(element.name().as_ref());
                let parent = ancestors.last().map(String::as_str);
                let rewritten =
                    rewrite_sec_pr_element(&element, &reader, &local, parent, section_def)?;
                writer
                    .write_event(Event::Empty(rewritten))
                    .map_err(|error| SerializeError::XmlError(error.to_string()))?;
            }
            Ok(Event::End(element)) => {
                writer
                    .write_event(Event::End(element))
                    .map_err(|error| SerializeError::XmlError(error.to_string()))?;
                ancestors.pop();
            }
            Ok(Event::Eof) => break,
            Ok(event) => writer
                .write_event(event)
                .map_err(|error| SerializeError::XmlError(error.to_string()))?,
            Err(error) => return Err(SerializeError::XmlError(error.to_string())),
        }
        buf.clear();
    }

    String::from_utf8(writer.into_inner())
        .map_err(|error| SerializeError::XmlError(error.to_string()))
}

fn rewrite_sec_pr_element(
    element: &BytesStart<'_>,
    reader: &Reader<&[u8]>,
    local: &str,
    parent: Option<&str>,
    section_def: &crate::model::document::SectionDef,
) -> Result<BytesStart<'static>, SerializeError> {
    let updates = match (local, parent) {
        ("secPr", _) => vec![
            (
                "textDirection",
                if section_def.text_direction == 1 {
                    "VERTICAL".to_string()
                } else {
                    "HORIZONTAL".to_string()
                },
            ),
            ("spaceColumns", section_def.column_spacing.to_string()),
            ("tabStop", section_def.default_tab_spacing.to_string()),
            (
                "outlineShapeIDRef",
                section_def.outline_numbering_id.to_string(),
            ),
        ],
        ("startNum", Some("secPr")) => vec![
            (
                "pageStartsOn",
                match section_def.page_num_type {
                    1 => "ODD",
                    2 => "EVEN",
                    _ => "BOTH",
                }
                .to_string(),
            ),
            ("page", section_def.page_num.to_string()),
            ("pic", section_def.picture_num.to_string()),
            ("tbl", section_def.table_num.to_string()),
            ("equation", section_def.equation_num.to_string()),
        ],
        ("visibility", Some("secPr")) => vec![
            (
                "hideFirstHeader",
                bool01(section_def.hide_header).to_string(),
            ),
            (
                "hideFirstFooter",
                bool01(section_def.hide_footer).to_string(),
            ),
            (
                "hideFirstMasterPage",
                bool01(section_def.hide_master_page).to_string(),
            ),
            (
                "border",
                if section_def.hide_border {
                    "HIDE_FIRST"
                } else {
                    "SHOW_ALL"
                }
                .to_string(),
            ),
            (
                "fill",
                if section_def.hide_fill {
                    "HIDE_FIRST"
                } else {
                    "SHOW_ALL"
                }
                .to_string(),
            ),
            (
                "hideFirstEmptyLine",
                bool01(section_def.hide_empty_line).to_string(),
            ),
        ],
        ("pagePr", Some("secPr"))
            if section_def.page_def.width != 0 && section_def.page_def.height != 0 =>
        {
            vec![
                ("width", section_def.page_def.width.to_string()),
                ("height", section_def.page_def.height.to_string()),
            ]
        }
        ("margin", Some("pagePr")) => vec![
            ("header", section_def.page_def.margin_header.to_string()),
            ("footer", section_def.page_def.margin_footer.to_string()),
            ("gutter", section_def.page_def.margin_gutter.to_string()),
            ("left", section_def.page_def.margin_left.to_string()),
            ("right", section_def.page_def.margin_right.to_string()),
            ("top", section_def.page_def.margin_top.to_string()),
            ("bottom", section_def.page_def.margin_bottom.to_string()),
        ],
        _ => Vec::new(),
    };
    merge_xml_attributes(element, reader, &updates)
}

fn merge_xml_attributes(
    element: &BytesStart<'_>,
    reader: &Reader<&[u8]>,
    updates: &[(&str, String)],
) -> Result<BytesStart<'static>, SerializeError> {
    let name = String::from_utf8(element.name().as_ref().to_vec())
        .map_err(|error| SerializeError::XmlError(error.to_string()))?;
    let mut attributes = Vec::<(String, String)>::new();
    for attribute in element.attributes() {
        let attribute = attribute.map_err(|error| SerializeError::XmlError(error.to_string()))?;
        let key = String::from_utf8(attribute.key.as_ref().to_vec())
            .map_err(|error| SerializeError::XmlError(error.to_string()))?;
        let replacement = updates
            .iter()
            .find_map(|(candidate, value)| (candidate == &key).then_some(value.clone()));
        let value = match replacement {
            Some(value) => value,
            None => attribute
                .decode_and_unescape_value(reader.decoder())
                .map_err(|error| SerializeError::XmlError(error.to_string()))?
                .into_owned(),
        };
        attributes.push((key, value));
    }
    for (key, value) in updates {
        if !attributes.iter().any(|(candidate, _)| candidate == key) {
            attributes.push((key.to_string(), value.clone()));
        }
    }

    let mut rewritten = BytesStart::new(name);
    for (key, value) in attributes {
        rewritten.push_attribute((key.as_str(), value.as_str()));
    }
    Ok(rewritten.into_owned())
}

fn xml_local_name(name: &[u8]) -> String {
    String::from_utf8_lossy(name)
        .rsplit(':')
        .next()
        .unwrap_or_default()
        .to_string()
}

fn validate_preserved_section_def_edits(
    section_def: &crate::model::document::SectionDef,
) -> Result<(), SerializeError> {
    if section_def.footnote_shape != FootnoteShape::default()
        || section_def.endnote_shape != FootnoteShape::default()
        || section_def.page_border_fill != PageBorderFill::default()
        || !section_def.extra_page_border_fills.is_empty()
        || !section_def.raw_ctrl_extra.is_empty()
        || !section_def.extra_child_records.is_empty()
        || !section_def.master_pages.is_empty()
    {
        return Err(SerializeError::UnsupportedInput(
            "원본 secPr로 보존되는 각주·미주·쪽 테두리·바탕쪽 설정을 모델에서 별도로 수정해 저장할 수 없습니다"
                .to_string(),
        ));
    }
    Ok(())
}

fn validate_generated_section_def(
    section_def: &crate::model::document::SectionDef,
) -> Result<(), SerializeError> {
    if section_def.page_def.attr != 0
        || section_def.page_def.landscape
        || section_def.page_def.binding != BindingMethod::SingleSided
    {
        return Err(SerializeError::UnsupportedInput(
            "HWP 원본의 용지 방향·제책 설정은 현재 HWPX로 손실 없이 변환할 수 없습니다".to_string(),
        ));
    }
    if !section_def.raw_ctrl_extra.iter().all(|byte| *byte == 0)
        || !section_def.extra_child_records.is_empty()
        || !section_def.master_pages.is_empty()
    {
        return Err(SerializeError::UnsupportedInput(
            "HWP 원본의 구역 확장 레코드나 바탕쪽은 현재 HWPX로 손실 없이 변환할 수 없습니다"
                .to_string(),
        ));
    }

    let footnote_supported = section_def.footnote_shape == FootnoteShape::default()
        || section_def.footnote_shape == canonical_blank_footnote_shape();
    let endnote_supported = section_def.endnote_shape == FootnoteShape::default()
        || section_def.endnote_shape == canonical_blank_endnote_shape();
    let page_border_supported = section_def.page_border_fill == PageBorderFill::default()
        || section_def.page_border_fill == canonical_blank_page_border_fill(158_923_201);
    let extra_page_borders_supported = section_def.extra_page_border_fills.is_empty()
        || section_def.extra_page_border_fills
            == vec![
                canonical_blank_page_border_fill(656_083_841),
                canonical_blank_page_border_fill(1),
            ];
    if !footnote_supported
        || !endnote_supported
        || !page_border_supported
        || !extra_page_borders_supported
    {
        return Err(SerializeError::UnsupportedInput(
            "HWP 원본의 사용자 지정 각주·미주 모양이나 쪽 테두리는 현재 HWPX로 손실 없이 변환할 수 없습니다"
                .to_string(),
        ));
    }
    Ok(())
}

fn canonical_blank_footnote_shape() -> FootnoteShape {
    FootnoteShape {
        attr: 0,
        number_format: NumberFormat::Digit,
        user_char: '\0',
        prefix_char: '\0',
        suffix_char: ')',
        start_number: 1,
        separator_length: -1,
        separator_margin_top: -1,
        separator_margin_bottom: 850,
        note_spacing: 567,
        separator_line_type: 1,
        separator_line_width: 1,
        separator_color: 0,
        numbering: FootnoteNumbering::Continue,
        placement: FootnotePlacement::EachColumn,
        raw_unknown: 283,
    }
}

fn canonical_blank_endnote_shape() -> FootnoteShape {
    FootnoteShape {
        attr: 0,
        number_format: NumberFormat::Digit,
        user_char: '\0',
        prefix_char: '\0',
        suffix_char: ')',
        start_number: 1,
        separator_length: 12_280,
        separator_margin_top: 224,
        separator_margin_bottom: 850,
        note_spacing: 567,
        separator_line_type: 1,
        separator_line_width: 1,
        separator_color: 0,
        numbering: FootnoteNumbering::Continue,
        placement: FootnotePlacement::EachColumn,
        raw_unknown: 0,
    }
}

fn canonical_blank_page_border_fill(attr: u32) -> PageBorderFill {
    PageBorderFill {
        attr,
        spacing_left: 1417,
        spacing_right: 1417,
        spacing_top: 1417,
        spacing_bottom: 1417,
        border_fill_id: 1,
    }
}

fn validate_section_def_aliases(section: &Section) -> Result<(), SerializeError> {
    for (paragraph_index, paragraph) in section.paragraphs.iter().enumerate() {
        for (control_index, control) in paragraph.controls.iter().enumerate() {
            let Control::SectionDef(alias) = control else {
                continue;
            };
            let diff = super::roundtrip::diff_section_defs(&section.section_def, alias);
            if let Some(first) = diff.differences.first() {
                return Err(SerializeError::UnsupportedInput(format!(
                    "문단 controls의 SectionDef가 실제 구역 정의와 달라 저장하지 않았어요: paragraphs[{paragraph_index}].controls[{control_index}].{}",
                    first.path
                )));
            }
        }
    }
    Ok(())
}

fn add_preserved_namespace_declarations(mut section_xml: String, section: &Section) -> String {
    let mut declarations = Vec::new();
    collect_raw_namespaces(section.section_def.raw_hwpx.as_ref(), &mut declarations);
    for paragraph in &section.paragraphs {
        collect_paragraph_raw_namespaces(paragraph, &mut declarations);
    }
    let Some(root_start) = section_xml.find("<hs:sec") else {
        return section_xml;
    };
    let Some(relative_end) = section_xml[root_start..].find('>') else {
        return section_xml;
    };
    let root_end = root_start + relative_end;
    let root_open = &section_xml[root_start..root_end];
    let mut missing = String::new();
    for (name, value) in declarations {
        if !root_open.contains(&format!(" {name}=")) && !missing.contains(&format!(" {name}=")) {
            missing.push_str(&format!(r#" {name}="{value}""#));
        }
    }
    section_xml.insert_str(root_end, &missing);
    section_xml
}

fn collect_paragraph_raw_namespaces(
    paragraph: &Paragraph,
    declarations: &mut Vec<(String, String)>,
) {
    for control in &paragraph.controls {
        collect_control_raw_namespaces(control, declarations);
    }
}

fn collect_raw_namespaces(raw: Option<&HwpxRawFragment>, declarations: &mut Vec<(String, String)>) {
    if let Some(raw) = raw {
        declarations.extend(raw.namespace_declarations.iter().cloned());
    }
}

fn collect_control_raw_namespaces(control: &Control, declarations: &mut Vec<(String, String)>) {
    match control {
        Control::Picture(picture) => {
            collect_raw_namespaces(picture.common.raw_hwpx.as_ref(), declarations)
        }
        Control::Shape(shape) => {
            collect_raw_namespaces(shape.common().raw_hwpx.as_ref(), declarations)
        }
        Control::ColumnDef(column) => {
            collect_raw_namespaces(column.raw_hwpx.as_ref(), declarations)
        }
        Control::Unknown(unknown) => {
            collect_raw_namespaces(unknown.raw_hwpx.as_ref(), declarations)
        }
        Control::Table(table) => {
            for cell in &table.cells {
                for paragraph in &cell.paragraphs {
                    collect_paragraph_raw_namespaces(paragraph, declarations);
                }
            }
            if let Some(caption) = &table.caption {
                for paragraph in &caption.paragraphs {
                    collect_paragraph_raw_namespaces(paragraph, declarations);
                }
            }
        }
        Control::Header(header) => {
            collect_raw_namespaces(header.raw_hwpx.as_ref(), declarations);
            for paragraph in &header.paragraphs {
                collect_paragraph_raw_namespaces(paragraph, declarations);
            }
        }
        Control::Footer(footer) => {
            collect_raw_namespaces(footer.raw_hwpx.as_ref(), declarations);
            for paragraph in &footer.paragraphs {
                collect_paragraph_raw_namespaces(paragraph, declarations);
            }
        }
        Control::Footnote(note) => {
            for paragraph in &note.paragraphs {
                collect_paragraph_raw_namespaces(paragraph, declarations);
            }
        }
        Control::Endnote(note) => {
            for paragraph in &note.paragraphs {
                collect_paragraph_raw_namespaces(paragraph, declarations);
            }
        }
        Control::HiddenComment(comment) => {
            for paragraph in &comment.paragraphs {
                collect_paragraph_raw_namespaces(paragraph, declarations);
            }
        }
        _ => {}
    }
}

fn replace_section_page_pr(section_xml: &str, page_def: &PageDef) -> String {
    if page_def.width == 0 || page_def.height == 0 {
        return section_xml.to_string();
    }
    section_xml.replacen(TEMPLATE_PAGE_PR, &render_page_pr(page_def), 1)
}

fn render_page_pr(page_def: &PageDef) -> String {
    format!(
        r#"<hp:pagePr landscape="WIDELY" width="{}" height="{}" gutterType="LEFT_ONLY"><hp:margin header="{}" footer="{}" gutter="{}" left="{}" right="{}" top="{}" bottom="{}"/></hp:pagePr>"#,
        page_def.width,
        page_def.height,
        page_def.margin_header,
        page_def.margin_footer,
        page_def.margin_gutter,
        page_def.margin_left,
        page_def.margin_right,
        page_def.margin_top,
        page_def.margin_bottom,
    )
}

/// IR의 Paragraph를 기반으로 `<hp:p>` 시작 태그를 생성.
///
/// `id` 는 문단 순서 기반(0, 1, 2, ...)로 할당한다. 한컴 샘플은 랜덤 해시도 쓰지만
/// 파서는 id 를 무시하므로 순차값으로 충분.
fn render_hp_p_open(p: &Paragraph, id: u32) -> String {
    let page_break = if matches!(p.column_type, ColumnBreakType::Page) {
        1
    } else {
        0
    };
    let column_break = if matches!(p.column_type, ColumnBreakType::Column) {
        1
    } else {
        0
    };
    format!(
        r#"<hp:p id="{}" paraPrIDRef="{}" styleIDRef="{}" pageBreak="{}" columnBreak="{}" merged="0">"#,
        id, p.para_shape_id, p.style_id, page_break, column_break,
    )
}

/// Paragraph 하나를 (`<hp:run>` XML, lineseg XML, 다음 vert_cursor)로 변환.
///
/// `<hp:lineseg>` 출력 원칙 (#177):
/// - `para.line_segs` 가 비어있지 않으면 **IR 값 그대로 출력**
/// - 비어있을 때만 텍스트 내 `\n` 기반으로 fallback 생성 (빈 문단·`Document::default()` 호환)
fn render_paragraph_parts(
    para: &Paragraph,
    vert_start: u32,
    ctx: &mut SerializeContext,
) -> Result<(String, String, u32), SerializeError> {
    let runs_xml = render_paragraph_runs(para, ctx)?;

    if !para.line_segs.is_empty() {
        // IR 기반 출력 — 원본 lineseg 값 보존 (#177)
        let storage_gap = if para.line_segs_from_source {
            0
        } else {
            para.hwpx_section_def_text_gap
        };
        let linesegs = render_lineseg_array_from_ir(&para.line_segs, storage_gap);
        let vert_end = next_vert_cursor_from_ir(&para.line_segs, vert_start);
        Ok((runs_xml, linesegs, vert_end))
    } else {
        // Fallback — IR에 line_segs 가 없으면 기존 생성 로직 유지
        let (linesegs, vert_end) =
            render_lineseg_array_fallback(&para.text, vert_start, para.hwpx_section_def_text_gap);
        Ok((runs_xml, linesegs, vert_end))
    }
}

/// IR 없이 텍스트만 있을 때 `<hp:run>` 과 fallback lineseg 생성.
/// `write_section` 이 `first_para == None` 인 경우를 위해 유지.
fn render_paragraph_parts_for_text(text: &str, vert_start: u32) -> (String, String, u32) {
    let runs_xml = format!(
        r#"<hp:run charPrIDRef="0">{}</hp:run>"#,
        text_runs::render_hp_t_content(text)
    );
    let (linesegs, vert_end) = render_lineseg_array_fallback(text, vert_start, 0);
    (runs_xml, linesegs, vert_end)
}

pub(crate) fn render_paragraph_runs(
    para: &Paragraph,
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    text_runs::reference_explicit_char_shapes(para, ctx);
    if para.controls.is_empty() {
        return Ok(text_runs::render_text_runs(para));
    }
    render_control_aware_runs(para, ctx)
}

/// 글자모양 경계와 인라인 컨트롤 슬롯을 함께 반영해 `<hp:run>`을 직렬화한다.
fn render_control_aware_runs(
    para: &Paragraph,
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    let mut standalone_controls = Vec::new();
    let mut inline_control_indices: Vec<usize> = para
        .controls
        .iter()
        .enumerate()
        .filter_map(|(index, control)| is_hwpx_inline_slot(control).then_some(index))
        .collect();

    if !inline_control_indices
        .iter()
        .any(|&index| is_rendered_control_slot(&para.controls[index]))
        && standalone_controls.is_empty()
    {
        return Ok(text_runs::render_text_runs(para));
    }

    let text_chars: Vec<char> = para.text.chars().collect();
    let text_len = text_chars.len();
    let mut field_ends_at = vec![Vec::new(); text_len + 1];
    for field_range in &para.field_ranges {
        field_ends_at[field_range.end_char_idx.min(text_len)].push(field_range);
    }
    let inline_control_positions = match resolve_inline_control_positions(
        para,
        &field_ends_at,
        inline_control_indices.len(),
    ) {
        Ok(positions) => positions,
        Err(error) => {
            let header_footer_indices: Vec<usize> = inline_control_indices
                .iter()
                .copied()
                .filter(|index| {
                    matches!(
                        para.controls[*index],
                        Control::Header(_) | Control::Footer(_)
                    )
                })
                .collect();
            if header_footer_indices.is_empty() {
                return Err(error);
            }
            inline_control_indices.retain(|index| !header_footer_indices.contains(index));
            standalone_controls.extend(
                header_footer_indices
                    .iter()
                    .map(|index| &para.controls[*index]),
            );
            resolve_inline_control_positions(para, &field_ends_at, inline_control_indices.len())?
        }
    };

    let mut out = String::new();
    let mut run_content = String::new();
    let mut text_buf = String::new();
    let mut current_style = None;
    let mut inline_cursor = 0usize;

    for boundary in 0..=text_len {
        let boundary_pos = para
            .char_offsets
            .get(boundary)
            .copied()
            .unwrap_or_else(|| para.char_count.saturating_sub(1));

        for field_range in &field_ends_at[boundary] {
            while inline_cursor < inline_control_indices.len() {
                let control_index = inline_control_indices[inline_cursor];
                let control_position = inline_control_positions[inline_cursor];
                if control_position > boundary || control_index > field_range.control_idx {
                    break;
                }
                let style = text_runs::active_char_shape_id(para, boundary_pos.saturating_sub(1));
                switch_styled_run(
                    &mut out,
                    &mut run_content,
                    &mut text_buf,
                    &mut current_style,
                    style,
                );
                flush_text_fragment(&mut run_content, &mut text_buf);
                render_control_slot(&mut run_content, &para.controls[control_index], ctx)?;
                inline_cursor += 1;
            }

            let style = text_runs::active_char_shape_id(para, boundary_pos.saturating_sub(1));
            switch_styled_run(
                &mut out,
                &mut run_content,
                &mut text_buf,
                &mut current_style,
                style,
            );
            flush_text_fragment(&mut run_content, &mut text_buf);
            render_field_end_slot(&mut run_content, para, field_range.control_idx)?;
        }

        while inline_cursor < inline_control_indices.len() {
            let control_index = inline_control_indices[inline_cursor];
            let control_position = inline_control_positions[inline_cursor];
            if control_position > boundary {
                break;
            }
            let style = text_runs::active_char_shape_id(para, boundary_pos.saturating_sub(1));
            switch_styled_run(
                &mut out,
                &mut run_content,
                &mut text_buf,
                &mut current_style,
                style,
            );
            flush_text_fragment(&mut run_content, &mut text_buf);
            render_control_slot(&mut run_content, &para.controls[control_index], ctx)?;
            inline_cursor += 1;
        }

        if let Some(&c) = text_chars.get(boundary) {
            let char_pos = para
                .char_offsets
                .get(boundary)
                .copied()
                .unwrap_or(boundary_pos);
            let style = text_runs::active_char_shape_id(para, char_pos);
            switch_styled_run(
                &mut out,
                &mut run_content,
                &mut text_buf,
                &mut current_style,
                style,
            );
            text_buf.push(c);
        }
    }

    flush_styled_run(
        &mut out,
        &mut run_content,
        &mut text_buf,
        &mut current_style,
    );

    let end_style = text_runs::active_char_shape_id(para, para.char_count.saturating_sub(1));
    for control in standalone_controls {
        let mut content = String::new();
        render_control_slot(&mut content, control, ctx)?;
        append_styled_run(&mut out, end_style, &content);
    }

    append_styled_run(&mut out, end_style, &text_runs::render_hp_t_content(""));

    Ok(out)
}

fn resolve_inline_control_positions(
    para: &Paragraph,
    field_ends_at: &[Vec<&crate::model::paragraph::FieldRange>],
    expected_control_count: usize,
) -> Result<Vec<usize>, SerializeError> {
    if expected_control_count == 0 {
        return Ok(Vec::new());
    }

    let chars: Vec<char> = para.text.chars().collect();
    let text_len = chars.len();
    let mut positions = Vec::new();

    if text_len == 0 {
        // 텍스트가 없으면 모든 인라인 컨트롤의 문자 경계는 0으로 유일하다.
        // char_count에는 HWP 원본의 비가시 슬롯이 남을 수 있으므로 개수 추정에 쓰지 않는다.
        positions.extend(std::iter::repeat_n(0, expected_control_count));
    } else {
        if para.char_offsets.len() != text_len {
            return Err(SerializeError::XmlError(format!(
                "paragraph has {} characters but {} character offsets",
                text_len,
                para.char_offsets.len()
            )));
        }

        let first_offset = para.char_offsets[0];
        let leading_slots = (first_offset / 8) as usize;
        positions.extend(std::iter::repeat_n(
            0,
            leading_slots.saturating_sub(field_ends_at[0].len()),
        ));

        for boundary in 1..text_len {
            let previous_offset = para.char_offsets[boundary - 1];
            let next_offset = para.char_offsets[boundary];
            let gap_units = next_offset.saturating_sub(
                previous_offset.saturating_add(char_storage_width(chars[boundary - 1])),
            );
            let slots = (gap_units / 8) as usize;
            positions.extend(std::iter::repeat_n(
                boundary,
                slots.saturating_sub(field_ends_at[boundary].len()),
            ));
        }

        let last_offset = para.char_offsets[text_len - 1];
        let text_end = last_offset.saturating_add(char_storage_width(chars[text_len - 1]));
        let trailing_units = para.char_count.saturating_sub(1).saturating_sub(text_end);
        let trailing_slots = (trailing_units / 8) as usize;
        positions.extend(std::iter::repeat_n(
            text_len,
            trailing_slots.saturating_sub(field_ends_at[text_len].len()),
        ));
    }

    if positions.len() != expected_control_count {
        return Err(SerializeError::XmlError(format!(
            "paragraph storage exposes {} inline control slots for {} controls",
            positions.len(),
            expected_control_count
        )));
    }

    Ok(positions)
}

fn char_storage_width(c: char) -> u32 {
    if c == '\t' {
        8
    } else if (c as u32) > 0xFFFF {
        2
    } else {
        1
    }
}

fn switch_styled_run(
    out: &mut String,
    run_content: &mut String,
    text_buf: &mut String,
    current_style: &mut Option<u32>,
    style: u32,
) {
    if current_style.is_some_and(|current| current != style) {
        flush_styled_run(out, run_content, text_buf, current_style);
    }
    if current_style.is_none() {
        *current_style = Some(style);
    }
}

fn flush_styled_run(
    out: &mut String,
    run_content: &mut String,
    text_buf: &mut String,
    current_style: &mut Option<u32>,
) {
    flush_text_fragment(run_content, text_buf);
    if let Some(style) = current_style.take() {
        append_styled_run(out, style, run_content);
    }
    run_content.clear();
}

fn append_styled_run(out: &mut String, style: u32, content: &str) {
    if content.is_empty() {
        return;
    }
    out.push_str(&format!(
        r#"<hp:run charPrIDRef="{}">{}</hp:run>"#,
        style, content
    ));
}

fn is_hwpx_inline_slot(control: &Control) -> bool {
    matches!(
        control,
        Control::Table(_)
            | Control::Shape(_)
            | Control::Picture(_)
            | Control::ColumnDef(_)
            | Control::Footnote(_)
            | Control::Endnote(_)
            | Control::AutoNumber(_)
            | Control::NewNumber(_)
            | Control::PageNumberPos(_)
            | Control::Bookmark(_)
            | Control::Hyperlink(_)
            | Control::CharOverlap(_)
            | Control::Ruby(_)
            | Control::PageHide(_)
            | Control::HiddenComment(_)
            | Control::Header(_)
            | Control::Footer(_)
            | Control::Equation(_)
            | Control::Field(_)
            | Control::Form(_)
            | Control::Unknown(_)
    )
}

fn is_rendered_control_slot(control: &Control) -> bool {
    matches!(
        control,
        Control::Table(_)
            | Control::Equation(_)
            | Control::Field(_)
            | Control::ColumnDef(_)
            | Control::Footnote(_)
            | Control::Endnote(_)
            | Control::AutoNumber(_)
            | Control::NewNumber(_)
            | Control::PageNumberPos(_)
            | Control::Bookmark(_)
            | Control::Hyperlink(_)
            | Control::Ruby(_)
            | Control::CharOverlap(_)
            | Control::PageHide(_)
            | Control::HiddenComment(_)
            | Control::Header(_)
            | Control::Footer(_)
            | Control::Form(_)
            | Control::Picture(_)
            | Control::Shape(_)
            | Control::Unknown(_)
    )
}

fn flush_text_fragment(out: &mut String, text_buf: &mut String) {
    if !text_buf.is_empty() {
        out.push_str(&text_runs::render_hp_t_content(text_buf));
        text_buf.clear();
    }
}

fn render_control_slot(
    out: &mut String,
    control: &Control,
    ctx: &mut SerializeContext,
) -> Result<(), SerializeError> {
    match control {
        Control::Equation(eq) => out.push_str(&render_equation(eq)),
        Control::Table(table) => {
            let mut writer: Writer<Vec<u8>> = Writer::new(Vec::new());
            super::table::write_table(&mut writer, table, ctx)?;
            let table_xml = String::from_utf8(writer.into_inner())
                .map_err(|e| SerializeError::XmlError(e.to_string()))?;
            out.push_str(&table_xml);
        }
        Control::Field(field) => {
            out.push_str("<hp:ctrl>");
            let mut writer: Writer<Vec<u8>> = Writer::new(Vec::new());
            super::field::write_field_begin(&mut writer, field)?;
            let field_xml = String::from_utf8(writer.into_inner())
                .map_err(|e| SerializeError::XmlError(e.to_string()))?;
            out.push_str(&field_xml);
            out.push_str("</hp:ctrl>");
        }
        Control::ColumnDef(column) => out.push_str(&render_column_def(column)?),
        Control::Footnote(note) => out.push_str(&render_footnote(note, ctx)?),
        Control::Endnote(note) => out.push_str(&render_endnote(note, ctx)?),
        Control::AutoNumber(number) => out.push_str(&render_auto_number(number)),
        Control::NewNumber(number) => out.push_str(&render_new_number(number)),
        Control::PageNumberPos(position) => out.push_str(&render_page_number(position)),
        Control::Bookmark(bookmark) => out.push_str(&format!(
            r#"<hp:ctrl><hp:bookmark name="{}"/></hp:ctrl>"#,
            xml_escape(&bookmark.name)
        )),
        Control::Hyperlink(link) => out.push_str(&render_hyperlink(link)),
        Control::Ruby(ruby) => out.push_str(&render_ruby(ruby)),
        Control::CharOverlap(overlap) => out.push_str(&render_char_overlap(overlap)),
        Control::PageHide(page_hide) => out.push_str(&render_page_hide(page_hide)),
        Control::HiddenComment(comment) => {
            out.push_str(&render_hidden_comment(&comment.paragraphs, ctx)?)
        }
        Control::Header(header) => out.push_str(&render_header_control(header, ctx)?),
        Control::Footer(footer) => out.push_str(&render_footer_control(footer, ctx)?),
        Control::Form(form) => out.push_str(&super::form::render_form(form)?),
        Control::Picture(picture) => out.push_str(preserved_picture_xml(picture)?),
        Control::Shape(shape) => out.push_str(preserved_shape_xml(shape)?),
        Control::Unknown(unknown) => out.push_str(preserved_unknown_xml(unknown)?),
        Control::SectionDef(_) => {
            return Err(SerializeError::UnsupportedInput(
                "HWPX section run 내부의 별도 SectionDef 직렬화는 지원하지 않음".to_string(),
            ));
        }
    }
    Ok(())
}

fn preserved_picture_xml(picture: &crate::model::image::Picture) -> Result<&str, SerializeError> {
    let raw = picture.common.raw_hwpx.as_ref().ok_or_else(|| {
        SerializeError::UnsupportedInput(
            "원본 HWPX XML이 없는 신규/변환 Picture는 손실 없이 저장할 수 없음".to_string(),
        )
    })?;
    let mut snapshot = picture.clone();
    snapshot.common.raw_hwpx = None;
    if format!("{snapshot:?}") != raw.model_snapshot {
        return Err(SerializeError::UnsupportedInput(
            "편집된 Picture는 현재 HWPX 모델로 손실 없이 저장할 수 없음".to_string(),
        ));
    }
    Ok(&raw.xml)
}

fn preserved_shape_xml(shape: &crate::model::shape::ShapeObject) -> Result<&str, SerializeError> {
    let raw = shape.common().raw_hwpx.as_ref().ok_or_else(|| {
        SerializeError::UnsupportedInput(format!(
            "원본 HWPX XML이 없는 신규/변환 {} Shape는 손실 없이 저장할 수 없음",
            shape_kind(shape)
        ))
    })?;
    let mut snapshot = shape.clone();
    snapshot.common_mut().raw_hwpx = None;
    if format!("{snapshot:?}") != raw.model_snapshot {
        return Err(SerializeError::UnsupportedInput(format!(
            "편집된 {} Shape는 현재 HWPX 모델로 손실 없이 저장할 수 없음",
            shape_kind(shape)
        )));
    }
    Ok(&raw.xml)
}

fn preserved_unknown_xml(
    unknown: &crate::model::control::UnknownControl,
) -> Result<&str, SerializeError> {
    let raw = unknown.raw_hwpx.as_ref().ok_or_else(|| {
        SerializeError::UnsupportedInput(format!(
            "원본 HWPX XML이 없는 Unknown control(ctrl_id=0x{:08X})은 저장할 수 없음",
            unknown.ctrl_id
        ))
    })?;
    if format!("ctrl_id={}", unknown.ctrl_id) != raw.model_snapshot {
        return Err(SerializeError::UnsupportedInput(
            "편집된 Unknown HWPX control은 손실 없이 저장할 수 없음".to_string(),
        ));
    }
    Ok(&raw.xml)
}

fn shape_kind(shape: &crate::model::shape::ShapeObject) -> &'static str {
    use crate::model::shape::ShapeObject;
    match shape {
        ShapeObject::Line(_) => "Line",
        ShapeObject::Rectangle(_) => "Rectangle",
        ShapeObject::Ellipse(_) => "Ellipse",
        ShapeObject::Arc(_) => "Arc",
        ShapeObject::Polygon(_) => "Polygon",
        ShapeObject::Curve(_) => "Curve",
        ShapeObject::Group(_) => "Group",
        ShapeObject::Picture(_) => "Picture",
        ShapeObject::Chart(_) => "Chart",
        ShapeObject::Ole(_) => "OLE",
    }
}

fn render_field_end_slot(
    out: &mut String,
    para: &Paragraph,
    control_index: usize,
) -> Result<(), SerializeError> {
    let field = match para.controls.get(control_index) {
        Some(Control::Field(field)) => field,
        _ => {
            return Err(SerializeError::XmlError(format!(
                "field range references non-field control index {}",
                control_index
            )));
        }
    };
    out.push_str("<hp:ctrl>");
    let mut writer: Writer<Vec<u8>> = Writer::new(Vec::new());
    super::field::write_field_end(&mut writer, field.field_id)?;
    let field_xml = String::from_utf8(writer.into_inner())
        .map_err(|e| SerializeError::XmlError(e.to_string()))?;
    out.push_str(&field_xml);
    out.push_str("</hp:ctrl>");
    Ok(())
}

fn render_column_def(column: &ColumnDef) -> Result<String, SerializeError> {
    if let Some(raw) = column.raw_hwpx.as_ref() {
        let mut snapshot = column.clone();
        snapshot.raw_hwpx = None;
        if format!("{snapshot:?}") != raw.model_snapshot {
            return Err(SerializeError::UnsupportedInput(
                "원문으로 보존한 단 정의는 세부 속성을 편집할 수 없습니다".to_string(),
            ));
        }
        return Ok(raw.xml.clone());
    }
    if !column.widths.is_empty()
        || !column.gaps.is_empty()
        || column.proportional_widths
        || column.separator_type != 0
        || column.separator_width != 0
        || column.separator_color != 0
    {
        return Err(SerializeError::UnsupportedInput(
            "단별 너비·간격 또는 구분선이 있는 HWP 단 정의는 손실 없이 HWPX로 저장할 수 없습니다"
                .to_string(),
        ));
    }
    Ok(format!(
        r#"<hp:ctrl><hp:colPr id="" type="{}" layout="{}" colCount="{}" sameSz="{}" sameGap="{}"/></hp:ctrl>"#,
        column_type_to_hwpx(column.column_type),
        column_direction_to_hwpx(column.direction),
        column.column_count,
        bool01(column.same_width),
        column.spacing,
    ))
}

fn column_type_to_hwpx(column_type: ColumnType) -> &'static str {
    match column_type {
        ColumnType::Normal => "NEWSPAPER",
        ColumnType::Distribute => "BalancedNewspaper",
        ColumnType::Parallel => "Parallel",
    }
}

fn column_direction_to_hwpx(direction: ColumnDirection) -> &'static str {
    match direction {
        ColumnDirection::LeftToRight => "LEFT",
        ColumnDirection::RightToLeft => "RIGHT",
    }
}

fn render_footnote(note: &Footnote, ctx: &mut SerializeContext) -> Result<String, SerializeError> {
    render_note_control("hp:footNote", note.number, &note.paragraphs, ctx)
}

fn render_endnote(note: &Endnote, ctx: &mut SerializeContext) -> Result<String, SerializeError> {
    render_note_control("hp:endNote", note.number, &note.paragraphs, ctx)
}

fn render_note_control(
    tag: &str,
    number: u16,
    paragraphs: &[Paragraph],
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    let mut out = format!(r#"<hp:ctrl><{tag} number="{number}" suffixChar="" instId="0">"#);
    out.push_str(&render_generic_sublist(paragraphs, ctx)?);
    out.push_str(&format!("</{tag}></hp:ctrl>"));
    Ok(out)
}

fn render_auto_number(number: &AutoNumber) -> String {
    let resolved_number = if number.number == 0 {
        number.assigned_number
    } else {
        number.number
    };
    format!(
        r#"<hp:ctrl><hp:autoNum num="{}" numType="{}"><hp:autoNumFormat type="{}" userChar="{}" prefixChar="{}" suffixChar="{}" supscript="{}"/></hp:autoNum></hp:ctrl>"#,
        resolved_number,
        auto_number_type_to_hwpx(number.number_type),
        number_format_to_hwpx(number.format),
        xml_escape(&char_to_xml_attr(number.user_symbol)),
        xml_escape(&char_to_xml_attr(number.prefix_char)),
        xml_escape(&char_to_xml_attr(number.suffix_char)),
        bool01(number.superscript),
    )
}

fn render_new_number(number: &NewNumber) -> String {
    format!(
        r#"<hp:ctrl><hp:newNum num="{}" numType="{}"/></hp:ctrl>"#,
        number.number,
        auto_number_type_to_hwpx(number.number_type),
    )
}

fn auto_number_type_to_hwpx(number_type: AutoNumberType) -> &'static str {
    match number_type {
        AutoNumberType::Page => "PAGE",
        AutoNumberType::Footnote => "FOOTNOTE",
        AutoNumberType::Endnote => "ENDNOTE",
        AutoNumberType::Picture => "FIGURE",
        AutoNumberType::Table => "TABLE",
        AutoNumberType::Equation => "EQUATION",
    }
}

fn number_format_to_hwpx(format: u8) -> &'static str {
    match format {
        0 => "DIGIT",
        1 => "CIRCLE_DIGIT",
        2 => "ROMAN_CAPITAL",
        3 => "ROMAN_SMALL",
        4 => "LATIN_CAPITAL",
        5 => "LATIN_SMALL",
        6 => "HANGUL",
        7 => "HANJA",
        _ => "DIGIT",
    }
}

fn render_page_number(position: &PageNumberPos) -> String {
    format!(
        r#"<hp:ctrl><hp:pageNum pos="{}" formatType="{}" sideChar="{}"/></hp:ctrl>"#,
        page_number_position_to_hwpx(position.position),
        number_format_to_hwpx(position.format),
        xml_escape(&char_to_xml_attr(position.dash_char)),
    )
}

fn page_number_position_to_hwpx(position: u8) -> &'static str {
    match position {
        1 => "TOP_LEFT",
        2 => "TOP_CENTER",
        3 => "TOP_RIGHT",
        4 => "BOTTOM_LEFT",
        5 => "BOTTOM_CENTER",
        6 => "BOTTOM_RIGHT",
        7 => "OUTSIDE_TOP",
        8 => "OUTSIDE_BOTTOM",
        9 => "INSIDE_TOP",
        10 => "INSIDE_BOTTOM",
        _ => "NONE",
    }
}

fn render_hyperlink(link: &Hyperlink) -> String {
    let field_id = hyperlink_field_id(link);
    format!(
        r#"<hp:ctrl><hp:fieldBegin id="{field_id}" type="HYPERLINK" name="" editable="0"><hp:parameters cnt="2" name=""><hp:integerParam name="Prop">0</hp:integerParam><hp:stringParam name="Command" xml:space="preserve">{}</hp:stringParam></hp:parameters></hp:fieldBegin></hp:ctrl><hp:t>{}</hp:t><hp:ctrl><hp:fieldEnd beginIDRef="{field_id}"/></hp:ctrl>"#,
        xml_escape(&link.url),
        xml_escape(&link.text),
    )
}

fn hyperlink_field_id(link: &Hyperlink) -> u32 {
    // HWP의 Hyperlink 전용 IR에는 field id가 없으므로 내용 기반의 결정적 id를 만든다.
    let mut hash = 2_166_136_261u32;
    for byte in link.url.bytes().chain([0]).chain(link.text.bytes()) {
        hash ^= u32::from(byte);
        hash = hash.wrapping_mul(16_777_619);
    }
    hash.max(1)
}

fn render_ruby(ruby: &Ruby) -> String {
    format!(
        r#"<hp:dutmal posType="TOP" align="{}"><hp:mainText></hp:mainText><hp:subText>{}</hp:subText></hp:dutmal>"#,
        ruby_alignment_to_hwpx(ruby.alignment),
        xml_escape(&ruby.ruby_text),
    )
}

fn ruby_alignment_to_hwpx(alignment: u8) -> &'static str {
    match alignment {
        1 => "RIGHT",
        2 => "CENTER",
        _ => "LEFT",
    }
}

fn render_char_overlap(overlap: &CharOverlap) -> String {
    let mut out = format!(
        r#"<hp:compose circleType="{}" charSz="{}" composeType="{}"><hp:composeText>{}</hp:composeText>"#,
        overlap_border_to_hwpx(overlap.border_type),
        overlap.inner_char_size,
        if overlap.expansion == 1 {
            "OVERLAP"
        } else {
            "SPREAD"
        },
        xml_escape(&overlap.chars.iter().collect::<String>()),
    );
    for char_shape_id in &overlap.char_shape_ids {
        out.push_str(&format!(r#"<hp:charPr prIDRef="{char_shape_id}"/>"#));
    }
    out.push_str("</hp:compose>");
    out
}

fn overlap_border_to_hwpx(border_type: u8) -> &'static str {
    match border_type {
        1 => "SHAPE_CIRCLE",
        2 => "SHAPE_REVERSAL_CIRCLE",
        3 => "SHAPE_RECTANGLE",
        4 => "SHAPE_REVERSAL_RECTANGLE",
        5 => "SHAPE_TRIANGLE",
        6 => "SHAPE_REVERSAL_TIRANGLE",
        _ => "CHAR",
    }
}

fn render_page_hide(page_hide: &PageHide) -> String {
    format!(
        r#"<hp:ctrl><hp:pageHiding hideHeader="{}" hideFooter="{}" hideMasterPage="{}" hideBorder="{}" hideFill="{}" hidePageNum="{}"/></hp:ctrl>"#,
        bool01(page_hide.hide_header),
        bool01(page_hide.hide_footer),
        bool01(page_hide.hide_master_page),
        bool01(page_hide.hide_border),
        bool01(page_hide.hide_fill),
        bool01(page_hide.hide_page_num),
    )
}

fn render_hidden_comment(
    paragraphs: &[Paragraph],
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    let mut out = String::from("<hp:ctrl><hp:hiddenComment>");
    out.push_str(&render_generic_sublist(paragraphs, ctx)?);
    out.push_str("</hp:hiddenComment></hp:ctrl>");
    Ok(out)
}

fn render_generic_sublist(
    paragraphs: &[Paragraph],
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    let mut out = String::from(
        r#"<hp:subList id="" textDirection="HORIZONTAL" lineWrap="BREAK" vertAlign="TOP" linkListIDRef="0" linkListNextIDRef="0" textWidth="0" textHeight="0" hasTextRef="0" hasNumRef="0">"#,
    );
    for (index, paragraph) in paragraphs.iter().enumerate() {
        let mut materialized_paragraph = paragraph.clone();
        materialized_paragraph
            .controls
            .retain(|control| !matches!(control, Control::Unknown(_)));
        let (runs, linesegs, _) = render_paragraph_parts(&materialized_paragraph, 0, ctx)?;
        out.push_str(&render_hp_p_open(paragraph, index as u32));
        out.push_str(&runs);
        out.push_str("<hp:linesegarray>");
        out.push_str(&linesegs);
        out.push_str("</hp:linesegarray></hp:p>");
    }
    out.push_str("</hp:subList>");
    Ok(out)
}

fn char_to_xml_attr(value: char) -> String {
    if value == '\0' {
        String::new()
    } else {
        value.to_string()
    }
}

fn render_header_control(
    header: &Header,
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    if let Some(raw) = header.raw_hwpx.as_ref() {
        if !header.edited_paragraph_paths.is_empty() {
            return materialize_header_footer_paragraphs(
                raw,
                &header.paragraphs,
                &header.edited_paragraph_paths,
                ctx,
            );
        }
        let mut snapshot = header.clone();
        snapshot.raw_hwpx = None;
        snapshot.edited_paragraph_paths.clear();
        if format!("{snapshot:?}") == raw.model_snapshot {
            return Ok(raw.xml.clone());
        }
    }
    render_header_footer_control(
        "hp:header",
        &header.control_id,
        header.apply_to,
        &header.sublist_id,
        &header.text_direction,
        &header.line_wrap,
        &header.vertical_align,
        &header.link_list_id_ref,
        &header.link_list_next_id_ref,
        header.text_width,
        header.text_height,
        header.has_text_ref,
        header.has_num_ref,
        &header.paragraphs,
        ctx,
    )
}

fn render_footer_control(
    footer: &Footer,
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    if let Some(raw) = footer.raw_hwpx.as_ref() {
        if !footer.edited_paragraph_paths.is_empty() {
            return materialize_header_footer_paragraphs(
                raw,
                &footer.paragraphs,
                &footer.edited_paragraph_paths,
                ctx,
            );
        }
        let mut snapshot = footer.clone();
        snapshot.raw_hwpx = None;
        snapshot.edited_paragraph_paths.clear();
        if format!("{snapshot:?}") == raw.model_snapshot {
            return Ok(raw.xml.clone());
        }
    }
    render_header_footer_control(
        "hp:footer",
        &footer.control_id,
        footer.apply_to,
        &footer.sublist_id,
        &footer.text_direction,
        &footer.line_wrap,
        &footer.vertical_align,
        &footer.link_list_id_ref,
        &footer.link_list_next_id_ref,
        footer.text_width,
        footer.text_height,
        footer.has_text_ref,
        footer.has_num_ref,
        &footer.paragraphs,
        ctx,
    )
}

#[derive(Debug)]
struct RawXmlNode {
    local_name: String,
    start: usize,
    end: usize,
    children: Vec<RawXmlNode>,
}

fn materialize_header_footer_paragraphs(
    raw: &HwpxRawFragment,
    paragraphs: &[Paragraph],
    edited_paths: &[HeaderFooterParagraphPath],
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    let root = parse_raw_xml_tree(&raw.xml)?;
    let control_root = root
        .children
        .iter()
        .find(|node| node.local_name == "ctrl")
        .ok_or_else(|| {
            SerializeError::UnsupportedInput(
                "보존된 머리말/꼬리말 XML에서 control root를 찾을 수 없음".to_string(),
            )
        })?;
    let header_or_footer = control_root
        .children
        .iter()
        .find(|node| node.local_name == "header" || node.local_name == "footer")
        .ok_or_else(|| {
            SerializeError::UnsupportedInput(
                "보존된 머리말/꼬리말 XML에서 header/footer를 찾을 수 없음".to_string(),
            )
        })?;
    let sublist = direct_child(header_or_footer, "subList")?;
    let header_paragraph_nodes = direct_children(sublist, "p");
    let mut replacements = Vec::new();

    for path in edited_paths {
        let paragraph = paragraph_at_header_footer_path(paragraphs, path)?;
        let mut node = *header_paragraph_nodes
            .get(path.header_footer_paragraph_index)
            .ok_or_else(|| invalid_materialization_path(path, "머리말/꼬리말 문단"))?;
        for &(control_index, cell_index, cell_paragraph_index) in &path.cell_path {
            let controls = paragraph_control_nodes(node);
            let table = *controls
                .get(control_index)
                .filter(|candidate| candidate.local_name == "tbl")
                .ok_or_else(|| invalid_materialization_path(path, "표 control"))?;
            let cells = table_cell_nodes(table);
            let cell = *cells
                .get(cell_index)
                .ok_or_else(|| invalid_materialization_path(path, "표 cell"))?;
            let cell_sublist = direct_child(cell, "subList")?;
            node = *direct_children(cell_sublist, "p")
                .get(cell_paragraph_index)
                .ok_or_else(|| invalid_materialization_path(path, "cell 문단"))?;
        }
        let mut materialized_paragraph = paragraph.clone();
        materialized_paragraph
            .controls
            .retain(|control| !matches!(control, Control::Unknown(_)));
        let (runs, linesegs, _) = render_paragraph_parts(&materialized_paragraph, 0, ctx)?;
        let run_nodes = direct_children(node, "run");
        let rendered_tree = parse_raw_xml_tree(&runs)?;
        let rendered_run_nodes = direct_children(&rendered_tree, "run");
        if run_nodes.len() == 1 && !rendered_run_nodes.is_empty() {
            // 원본 run이 하나면 부분 서식으로 생긴 run 분할을 같은 raw 슬롯 안에서
            // 확장해도 형제 vendor 노드의 상대 순서는 바뀌지 않는다.
            replacements.push((run_nodes[0].start, run_nodes[0].end, runs));
        } else if run_nodes.len() == rendered_run_nodes.len() {
            for (raw_run, rendered_run) in run_nodes.iter().zip(rendered_run_nodes) {
                replacements.push((
                    raw_run.start,
                    raw_run.end,
                    runs[rendered_run.start..rendered_run.end].to_string(),
                ));
            }
        } else {
            return Err(SerializeError::UnsupportedInput(format!(
                "머리말/꼬리말 편집으로 hp:run 수가 바뀌어 원본 확장 노드 순서를 보존할 수 없음: {path:?} ({} -> {})",
                run_nodes.len(),
                rendered_run_nodes.len(),
            )));
        }
        let linesegarray_xml = format!("<hp:linesegarray>{linesegs}</hp:linesegarray>");
        if let Some(linesegarray) = node
            .children
            .iter()
            .find(|child| child.local_name == "linesegarray")
        {
            replacements.push((linesegarray.start, linesegarray.end, linesegarray_xml));
        } else {
            // HWPX allows paragraphs without line layout data. The parser supplies
            // an IR line segment, so an edited preserved paragraph must materialize
            // that data immediately before its closing tag.
            let paragraph_xml = raw.xml.get(node.start..node.end).ok_or_else(|| {
                SerializeError::XmlError(
                    "보존된 머리말/꼬리말 문단 XML 범위가 올바르지 않음".to_string(),
                )
            })?;
            let closing_tag_offset = paragraph_xml.rfind("</").ok_or_else(|| {
                SerializeError::UnsupportedInput(
                    "보존된 머리말/꼬리말 문단의 종료 요소를 찾을 수 없음".to_string(),
                )
            })?;
            let insert_at = node.start + closing_tag_offset;
            replacements.push((insert_at, insert_at, linesegarray_xml));
        }
    }

    replacements.sort_by_key(|(start, _, _)| std::cmp::Reverse(*start));
    for adjacent in replacements.windows(2) {
        if adjacent[0].0 < adjacent[1].1 {
            return Err(SerializeError::UnsupportedInput(
                "겹치는 머리말/꼬리말 편집 경로는 저장할 수 없음".to_string(),
            ));
        }
    }
    let mut xml = raw.xml.clone();
    for (start, end, replacement) in replacements {
        xml.replace_range(start..end, &replacement);
    }
    Ok(xml)
}

fn paragraph_at_header_footer_path<'a>(
    paragraphs: &'a [Paragraph],
    path: &HeaderFooterParagraphPath,
) -> Result<&'a Paragraph, SerializeError> {
    let mut paragraph = paragraphs
        .get(path.header_footer_paragraph_index)
        .ok_or_else(|| invalid_materialization_path(path, "IR 머리말/꼬리말 문단"))?;
    for &(control_index, cell_index, cell_paragraph_index) in &path.cell_path {
        let table = match paragraph.controls.get(control_index) {
            Some(Control::Table(table)) => table,
            _ => return Err(invalid_materialization_path(path, "IR 표 control")),
        };
        paragraph = table
            .cells
            .get(cell_index)
            .and_then(|cell| cell.paragraphs.get(cell_paragraph_index))
            .ok_or_else(|| invalid_materialization_path(path, "IR cell 문단"))?;
    }
    Ok(paragraph)
}

fn invalid_materialization_path(path: &HeaderFooterParagraphPath, target: &str) -> SerializeError {
    SerializeError::UnsupportedInput(format!(
        "머리말/꼬리말 편집 경로가 원본 {target}과 일치하지 않음: {path:?}"
    ))
}

fn direct_child<'a>(
    node: &'a RawXmlNode,
    local_name: &str,
) -> Result<&'a RawXmlNode, SerializeError> {
    node.children
        .iter()
        .find(|child| child.local_name == local_name)
        .ok_or_else(|| {
            SerializeError::UnsupportedInput(format!(
                "보존된 머리말/꼬리말 XML에서 {local_name} 요소를 찾을 수 없음"
            ))
        })
}

fn direct_children<'a>(node: &'a RawXmlNode, local_name: &str) -> Vec<&'a RawXmlNode> {
    node.children
        .iter()
        .filter(|child| child.local_name == local_name)
        .collect()
}

fn paragraph_control_nodes(node: &RawXmlNode) -> Vec<&RawXmlNode> {
    fn visit<'a>(node: &'a RawXmlNode, controls: &mut Vec<&'a RawXmlNode>) {
        if matches!(
            node.local_name.as_str(),
            "tbl"
                | "pic"
                | "container"
                | "rect"
                | "ellipse"
                | "line"
                | "arc"
                | "polygon"
                | "curve"
                | "equation"
                | "ctrl"
        ) {
            controls.push(node);
            return;
        }
        for child in &node.children {
            visit(child, controls);
        }
    }
    let mut controls = Vec::new();
    for child in &node.children {
        visit(child, &mut controls);
    }
    controls
}

fn table_cell_nodes(table: &RawXmlNode) -> Vec<&RawXmlNode> {
    table
        .children
        .iter()
        .filter(|child| child.local_name == "tr")
        .flat_map(|row| direct_children(row, "tc"))
        .collect()
}

fn parse_raw_xml_tree(xml: &str) -> Result<RawXmlNode, SerializeError> {
    let mut reader = Reader::from_str(xml);
    let mut stack = vec![RawXmlNode {
        local_name: "#document".to_string(),
        start: 0,
        end: xml.len(),
        children: Vec::new(),
    }];
    let mut buffer = Vec::new();
    loop {
        match reader.read_event_into(&mut buffer) {
            Ok(Event::Start(element)) => {
                let end = reader.buffer_position() as usize;
                let start = end.saturating_sub(element.len() + 2);
                stack.push(RawXmlNode {
                    local_name: raw_local_name(element.name().as_ref()),
                    start,
                    end: 0,
                    children: Vec::new(),
                });
            }
            Ok(Event::Empty(element)) => {
                let end = reader.buffer_position() as usize;
                let start = end.saturating_sub(element.len() + 2);
                stack
                    .last_mut()
                    .expect("xml root")
                    .children
                    .push(RawXmlNode {
                        local_name: raw_local_name(element.name().as_ref()),
                        start,
                        end,
                        children: Vec::new(),
                    });
            }
            Ok(Event::End(_)) => {
                let mut completed = stack.pop().ok_or_else(|| {
                    SerializeError::XmlError("머리말/꼬리말 XML stack underflow".to_string())
                })?;
                completed.end = reader.buffer_position() as usize;
                stack
                    .last_mut()
                    .ok_or_else(|| {
                        SerializeError::XmlError("머리말/꼬리말 XML root 누락".to_string())
                    })?
                    .children
                    .push(completed);
            }
            Ok(Event::Eof) => break,
            Err(error) => return Err(SerializeError::XmlError(error.to_string())),
            _ => {}
        }
        buffer.clear();
    }
    if stack.len() != 1 {
        return Err(SerializeError::XmlError(
            "머리말/꼬리말 XML 요소가 닫히지 않음".to_string(),
        ));
    }
    Ok(stack.pop().expect("xml document root"))
}

fn raw_local_name(name: &[u8]) -> String {
    String::from_utf8_lossy(name.rsplit(|byte| *byte == b':').next().unwrap_or(name)).to_string()
}

fn render_header_footer_control(
    tag: &str,
    control_id: &str,
    apply_to: HeaderFooterApply,
    sublist_id: &str,
    text_direction: &str,
    line_wrap: &str,
    vertical_align: &str,
    link_list_id_ref: &str,
    link_list_next_id_ref: &str,
    text_width: u32,
    text_height: u32,
    has_text_ref: bool,
    has_num_ref: bool,
    paragraphs: &[Paragraph],
    ctx: &mut SerializeContext,
) -> Result<String, SerializeError> {
    let mut out = String::from("<hp:ctrl>");
    out.push_str(&format!(
        r#"<{} id="{}" applyPageType="{}">"#,
        tag,
        xml_escape(if control_id.is_empty() {
            "1"
        } else {
            control_id
        }),
        header_footer_apply_str(apply_to)
    ));
    out.push_str(&format!(
        r#"<hp:subList id="{}" textDirection="{}" lineWrap="{}" vertAlign="{}" linkListIDRef="{}" linkListNextIDRef="{}" textWidth="{}" textHeight="{}" hasTextRef="{}" hasNumRef="{}">"#,
        xml_escape(sublist_id),
        xml_escape(if text_direction.is_empty() { "HORIZONTAL" } else { text_direction }),
        xml_escape(if line_wrap.is_empty() { "BREAK" } else { line_wrap }),
        xml_escape(if vertical_align.is_empty() { "TOP" } else { vertical_align }),
        xml_escape(if link_list_id_ref.is_empty() { "0" } else { link_list_id_ref }),
        xml_escape(if link_list_next_id_ref.is_empty() { "0" } else { link_list_next_id_ref }),
        text_width,
        text_height,
        bool01(has_text_ref),
        bool01(has_num_ref),
    ));

    for (idx, para) in paragraphs.iter().enumerate() {
        let (runs, linesegs, _advance) = render_paragraph_parts(para, 0, ctx)?;
        out.push_str(&render_hp_p_open(para, idx as u32));
        out.push_str(&runs);
        out.push_str("<hp:linesegarray>");
        out.push_str(&linesegs);
        out.push_str("</hp:linesegarray></hp:p>");
    }

    out.push_str("</hp:subList>");
    out.push_str(&format!("</{}></hp:ctrl>", tag));
    Ok(out)
}

fn header_footer_apply_str(apply_to: HeaderFooterApply) -> &'static str {
    match apply_to {
        HeaderFooterApply::Both => "BOTH",
        HeaderFooterApply::Even => "EVEN",
        HeaderFooterApply::Odd => "ODD",
    }
}

fn bool01(b: bool) -> &'static str {
    if b {
        "1"
    } else {
        "0"
    }
}

fn render_equation(eq: &Equation) -> String {
    let c = &eq.common;
    let id = c.instance_id.to_string();
    let z_order = c.z_order.to_string();
    let version = xml_escape(&eq.version_info);
    let baseline = eq.baseline.to_string();
    let text_color = color_ref_to_hwpx(eq.color);
    let base_unit = eq.font_size.to_string();
    let font = xml_escape(&eq.font_name);
    let script = xml_escape(&eq.script);
    let width = c.width.to_string();
    let height = c.height.to_string();
    let treat = if c.treat_as_char { "1" } else { "0" };
    let vert_offset = c.vertical_offset.to_string();
    let horz_offset = c.horizontal_offset.to_string();
    let margin_left = c.margin.left.to_string();
    let margin_right = c.margin.right.to_string();
    let margin_top = c.margin.top.to_string();
    let margin_bottom = c.margin.bottom.to_string();

    format!(
        r#"<hp:equation id="{id}" zOrder="{z_order}" numberingType="EQUATION" textWrap="{}" textFlow="BOTH_SIDES" lock="0" dropcapstyle="None" instid="{id}" version="{version}" baseLine="{baseline}" textColor="{text_color}" baseUnit="{base_unit}" font="{font}"><hp:script>{script}</hp:script><hp:sz width="{width}" widthRelTo="ABSOLUTE" height="{height}" heightRelTo="ABSOLUTE"/><hp:pos treatAsChar="{treat}" affectLSpacing="0" flowWithText="1" allowOverlap="0" holdAnchorAndSO="0" vertRelTo="{}" horzRelTo="{}" vertAlign="{}" horzAlign="{}" vertOffset="{vert_offset}" horzOffset="{horz_offset}"/><hp:outMargin left="{margin_left}" right="{margin_right}" top="{margin_top}" bottom="{margin_bottom}"/></hp:equation>"#,
        text_wrap_to_hwpx(c.text_wrap),
        vert_rel_to_hwpx(c.vert_rel_to),
        horz_rel_to_hwpx(c.horz_rel_to),
        vert_align_to_hwpx(c.vert_align),
        horz_align_to_hwpx(c.horz_align),
    )
}

fn color_ref_to_hwpx(color: u32) -> String {
    if color == 0xFFFFFFFF {
        return "none".to_string();
    }

    let r = color & 0xFF;
    let g = (color >> 8) & 0xFF;
    let b = (color >> 16) & 0xFF;
    format!("#{r:02X}{g:02X}{b:02X}")
}

fn text_wrap_to_hwpx(wrap: TextWrap) -> &'static str {
    match wrap {
        TextWrap::Square => "SQUARE",
        TextWrap::Tight => "TIGHT",
        TextWrap::Through => "THROUGH",
        TextWrap::TopAndBottom => "TOP_AND_BOTTOM",
        TextWrap::BehindText => "BEHIND_TEXT",
        TextWrap::InFrontOfText => "IN_FRONT_OF_TEXT",
    }
}

fn vert_rel_to_hwpx(rel: VertRelTo) -> &'static str {
    match rel {
        VertRelTo::Paper => "PAPER",
        VertRelTo::Page => "PAGE",
        VertRelTo::Para => "PARA",
    }
}

fn horz_rel_to_hwpx(rel: HorzRelTo) -> &'static str {
    match rel {
        HorzRelTo::Paper => "PAPER",
        HorzRelTo::Page => "PAGE",
        HorzRelTo::Column => "COLUMN",
        HorzRelTo::Para => "PARA",
    }
}

fn vert_align_to_hwpx(align: VertAlign) -> &'static str {
    match align {
        VertAlign::Top => "TOP",
        VertAlign::Center => "CENTER",
        VertAlign::Bottom => "BOTTOM",
        VertAlign::Inside => "INSIDE",
        VertAlign::Outside => "OUTSIDE",
    }
}

fn horz_align_to_hwpx(align: HorzAlign) -> &'static str {
    match align {
        HorzAlign::Left => "LEFT",
        HorzAlign::Center => "CENTER",
        HorzAlign::Right => "RIGHT",
        HorzAlign::Inside => "INSIDE",
        HorzAlign::Outside => "OUTSIDE",
    }
}

/// IR의 `line_segs` 를 그대로 XML로 직렬화 (6개 필드 전부 IR 값 사용).
///
/// rhwp 는 자신의 문서에서 비표준 lineseg 를 **새로 생산하지 않는다**.
/// 원본 한컴 파일의 lineseg 값이 파서에 의해 `Paragraph.line_segs` 에 담겼다면,
/// 저장 시 그 값을 훼손 없이 보존한다.
fn render_lineseg_array_from_ir(segs: &[LineSeg], storage_gap: u32) -> String {
    let mut out = String::new();
    for seg in segs {
        let text_start = if seg.text_start > 0 {
            seg.text_start.saturating_add(storage_gap)
        } else {
            0
        };
        out.push_str(&format!(
            r#"<hp:lineseg textpos="{}" vertpos="{}" vertsize="{}" textheight="{}" baseline="{}" spacing="{}" horzpos="{}" horzsize="{}" flags="{}"/>"#,
            text_start,
            seg.vertical_pos,
            seg.line_height,
            seg.text_height,
            seg.baseline_distance,
            seg.line_spacing,
            seg.column_start,
            seg.segment_width,
            seg.tag,
        ));
    }
    out
}

/// IR 기반 다음 문단의 vert_start 계산 — 마지막 lineseg 의 vpos + lh 사용.
fn next_vert_cursor_from_ir(segs: &[LineSeg], vert_start: u32) -> u32 {
    if let Some(last) = segs.last() {
        // vertical_pos 는 섹션 시작 기준 절대값일 수도, 문단 기준 상대값일 수도 있음.
        // 현재 rhwp 는 섹션 절대값이므로 그대로 + lh 로 다음 커서 산출.
        let next = (last.vertical_pos as i64) + (last.line_height.max(0) as i64);
        if next > vert_start as i64 {
            next as u32
        } else {
            vert_start + VERT_STEP
        }
    } else {
        vert_start + VERT_STEP
    }
}

/// Fallback — IR 에 line_segs 가 없는 경우에만 사용 (예: `Document::default()`).
/// 과거 동작을 보존하기 위해 기존 정적값으로 lineseg 생성.
fn render_lineseg_array_fallback(text: &str, vert_start: u32, storage_gap: u32) -> (String, u32) {
    let mut linesegs = String::new();
    push_lineseg_static(&mut linesegs, 0, vert_start);
    let mut utf16_pos: u32 = 0;
    let mut lines_in_para: u32 = 0;
    for c in text.chars() {
        let u16_len = c.len_utf16() as u32;
        match c {
            '\t' | '\n' => {
                utf16_pos += u16_len;
                if c == '\n' {
                    lines_in_para += 1;
                    push_lineseg_static(
                        &mut linesegs,
                        utf16_pos.saturating_add(storage_gap),
                        vert_start + lines_in_para * VERT_STEP,
                    );
                }
            }
            c if (c as u32) < 0x20 => {}
            _ => utf16_pos += u16_len,
        }
    }
    let vert_end = vert_start + (lines_in_para + 1) * VERT_STEP;
    (linesegs, vert_end)
}

/// Fallback 전용 static lineseg 생성기 — IR에 값이 없을 때만 사용.
/// 주: 이 함수의 출력은 "명세 상 정확한 값" 이 아닌 정적 자리표이므로,
/// 호출 후 문서는 `DocumentCore::from_bytes` 의 `reflow_zero_height_paragraphs`
/// 또는 사용자의 `reflow_linesegs_on_demand` 로 재계산되어야 한다.
fn push_lineseg_static(out: &mut String, textpos: u32, vertpos: u32) {
    out.push_str(&format!(
        r#"<hp:lineseg textpos="{}" vertpos="{}" vertsize="1000" textheight="1000" baseline="850" spacing="600" horzpos="0" horzsize="{}" flags="{}"/>"#,
        textpos, vertpos, HORZ_SIZE, LINE_FLAGS,
    ));
}

fn replace_first_linesegs(xml: &str, new_inner: &str) -> String {
    let open = xml
        .find(LINESEG_SLOT_OPEN)
        .expect("template has linesegarray");
    let inner_start = open + LINESEG_SLOT_OPEN.len();
    let close_rel = xml[inner_start..]
        .find(LINESEG_SLOT_CLOSE)
        .expect("template has closing linesegarray");
    let inner_end = inner_start + close_rel;
    let mut out = String::with_capacity(xml.len() + new_inner.len());
    out.push_str(&xml[..inner_start]);
    out.push_str(new_inner);
    out.push_str(&xml[inner_end..]);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::paragraph::{CharShapeRef, Paragraph};

    fn make_doc_with_paragraph(para: Paragraph) -> (Document, Section) {
        let mut section = Section::default();
        section.paragraphs.push(para);
        let mut doc = Document::default();
        doc.sections.push(section.clone());
        (doc, section)
    }

    #[test]
    fn hp_p_attrs_reflect_para_shape_id_and_style_id() {
        let mut para = Paragraph::default();
        para.para_shape_id = 7;
        para.style_id = 3;
        para.text = "hi".to_string();
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let bytes = write_section(&section, &doc, 0, &mut ctx).unwrap();
        let xml = std::str::from_utf8(&bytes).unwrap();
        assert!(
            xml.contains(r#"paraPrIDRef="7""#),
            "<hp:p> must reflect para_shape_id=7: {}",
            &xml[..200.min(xml.len())]
        );
        assert!(
            xml.contains(r#"styleIDRef="3""#),
            "<hp:p> must reflect style_id=3"
        );
    }

    #[test]
    fn hp_run_reflects_first_char_shape_id() {
        let mut para = Paragraph::default();
        para.text = "hello".to_string();
        para.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 42,
        });
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let bytes = write_section(&section, &doc, 0, &mut ctx).unwrap();
        let xml = std::str::from_utf8(&bytes).unwrap();
        assert!(
            xml.contains(r#"<hp:run charPrIDRef="42"><hp:t>hello</hp:t>"#),
            "first run must use char_shape_id 42, xml excerpt around <hp:t>: {:?}",
            xml.find("<hp:t>")
                .map(|i| &xml[i.saturating_sub(50)..(i + 50).min(xml.len())])
        );
    }

    #[test]
    fn hp_runs_preserve_char_shapes_across_soft_line_break() {
        let mut para = Paragraph::default();
        para.text = "AA\nBB".to_string();
        para.char_offsets = vec![0, 1, 2, 3, 4];
        para.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 5,
        });
        para.char_shapes.push(CharShapeRef {
            start_pos: 3,
            char_shape_id: 6,
        });

        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();

        assert!(
            xml.contains(r#"<hp:run charPrIDRef="5"><hp:t>AA<hp:lineBreak/></hp:t></hp:run><hp:run charPrIDRef="6"><hp:t>BB</hp:t></hp:run>"#),
            "soft line break must not collapse all text into the first char shape: {}",
            xml
        );
    }

    #[test]
    fn header_text_runs_are_not_nested_after_char_shape_serialization() {
        let mut para = Paragraph::default();
        para.text = "머리말A\n머리말B".to_string();
        para.char_offsets = vec![0, 1, 2, 3, 4, 5, 6, 7, 8];
        para.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 5,
        });
        para.char_shapes.push(CharShapeRef {
            start_pos: 5,
            char_shape_id: 6,
        });

        let mut header = Header::default();
        header.paragraphs.push(para);
        let mut ctx = SerializeContext::default();
        let xml = render_header_control(&header, &mut ctx).unwrap();

        assert!(
            xml.contains(
                r#"<hp:run charPrIDRef="5"><hp:t>머리말A<hp:lineBreak/></hp:t></hp:run><hp:run charPrIDRef="6"><hp:t>머리말B</hp:t></hp:run>"#
            ),
            "header text must preserve adjacent char-shape runs: {xml}"
        );
        assert!(
            !xml.contains(r#"<hp:run charPrIDRef="5"><hp:run"#),
            "header text runs must not be nested: {xml}"
        );
    }

    #[test]
    fn page_break_paragraph_emits_attr() {
        let mut para = Paragraph::default();
        para.text = "p1".to_string();
        para.column_type = crate::model::paragraph::ColumnBreakType::Page;
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let bytes = write_section(&section, &doc, 0, &mut ctx).unwrap();
        let xml = std::str::from_utf8(&bytes).unwrap();
        assert!(
            xml.contains(r#"pageBreak="1""#),
            "pageBreak must be 1 for Page column_type"
        );
        assert!(xml.contains(r#"columnBreak="0""#));
    }

    #[test]
    fn default_paragraph_keeps_zero_attrs() {
        let mut para = Paragraph::default();
        para.text = "x".to_string();
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let bytes = write_section(&section, &doc, 0, &mut ctx).unwrap();
        let xml = std::str::from_utf8(&bytes).unwrap();
        assert!(xml.contains(r#"paraPrIDRef="0""#));
        assert!(xml.contains(r#"styleIDRef="0""#));
        // char_shapes 가 비어있으면 fallback 0
        assert!(xml.contains(r#"<hp:run charPrIDRef="0">"#));
    }

    #[test]
    fn additional_paragraphs_use_their_own_char_shape() {
        let mut p1 = Paragraph::default();
        p1.text = "first".to_string();
        p1.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 5,
        });
        let mut p2 = Paragraph::default();
        p2.text = "second".to_string();
        p2.para_shape_id = 2;
        p2.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 6,
        });
        let mut section = Section::default();
        section.paragraphs.push(p1);
        section.paragraphs.push(p2);
        let mut doc = Document::default();
        doc.sections.push(section.clone());
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();
        // 두 번째 문단: paraPrIDRef=2, charPrIDRef=6
        assert!(xml.contains(r#"paraPrIDRef="2""#));
        assert!(
            xml.matches(r#"charPrIDRef="6""#).count() >= 1,
            "second paragraph must emit charPrIDRef=6"
        );
    }

    // ---------- #177 Stage 2: IR 기반 lineseg 출력 ----------

    use crate::model::paragraph::LineSeg;

    #[test]
    fn task177_lineseg_reflects_ir_values() {
        // IR에 담긴 lineseg 값이 XML 속성에 그대로 반영되는지 확인.
        let mut para = Paragraph::default();
        para.text = "hello".to_string();
        para.line_segs.push(LineSeg {
            text_start: 0,
            vertical_pos: 5000,
            line_height: 1200,
            text_height: 1100,
            baseline_distance: 900,
            line_spacing: 700,
            column_start: 100,
            segment_width: 50000,
            tag: 999,
            ..Default::default()
        });
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();
        assert!(xml.contains(r#"<hp:lineseg textpos="0" vertpos="5000" vertsize="1200" textheight="1100" baseline="900" spacing="700" horzpos="100" horzsize="50000" flags="999"/>"#),
            "lineseg must reflect IR values exactly, got XML: {}",
            &xml[xml.find("<hp:lineseg").unwrap_or(0)..(xml.find("<hp:lineseg").unwrap_or(0) + 200).min(xml.len())]);
    }

    #[test]
    fn hwpx_section_gap_is_added_only_to_reflowed_linesegs() {
        let mut source_para = Paragraph::default();
        source_para.text = "AAAAAAAAAAAAAAAAAAAA.".to_string();
        source_para.line_segs_from_source = true;
        source_para.hwpx_section_def_text_gap = 8;
        source_para.line_segs = vec![
            LineSeg {
                text_start: 0,
                ..Default::default()
            },
            LineSeg {
                text_start: 36,
                ..Default::default()
            },
        ];

        let (source_runs, source_linesegs, _) =
            render_paragraph_parts(&source_para, 0, &mut SerializeContext::default()).unwrap();
        assert!(source_runs.contains("AAAAAAAAAAAAAAAAAAAA."));
        assert!(source_linesegs.contains(r#"textpos="36""#));

        let mut reflowed_para = source_para.clone();
        reflowed_para.line_segs_from_source = false;
        reflowed_para.line_segs[1].text_start = 28;
        let (_, reflowed_linesegs, _) =
            render_paragraph_parts(&reflowed_para, 0, &mut SerializeContext::default()).unwrap();

        assert!(reflowed_linesegs.contains(r#"textpos="36""#));
        assert!(!reflowed_linesegs.contains(r#"textpos="44""#));
    }

    #[test]
    fn task177_multiple_linesegs_preserved_in_order() {
        let mut para = Paragraph::default();
        para.text = "three\nlines\nhere".to_string();
        for (i, (tp, vp, lh)) in [(0u32, 0i32, 1000), (6, 1500, 1200), (12, 3100, 1100)]
            .iter()
            .enumerate()
        {
            let _ = i;
            para.line_segs.push(LineSeg {
                text_start: *tp,
                vertical_pos: *vp,
                line_height: *lh,
                text_height: *lh,
                baseline_distance: 850,
                line_spacing: 600,
                column_start: 0,
                segment_width: 42520,
                tag: 393216,
                ..Default::default()
            });
        }
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();
        // 3개 lineseg 모두 출력되고 각각의 vertsize 값이 IR 값과 일치
        assert_eq!(xml.matches("<hp:lineseg ").count(), 3);
        assert!(xml.contains(r#"textpos="0" vertpos="0" vertsize="1000""#));
        assert!(xml.contains(r#"textpos="6" vertpos="1500" vertsize="1200""#));
        assert!(xml.contains(r#"textpos="12" vertpos="3100" vertsize="1100""#));
    }

    #[test]
    fn task177_fallback_used_when_ir_empty() {
        // IR 의 line_segs 가 비어있으면 fallback 경로로 정적 값 출력.
        let mut para = Paragraph::default();
        para.text = "a\nb".to_string(); // 소프트브레이크 1개 → fallback 은 lineseg 2개 생성
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();
        // 정적 fallback: vertsize=1000, textheight=1000, baseline=850, spacing=600
        assert!(xml.contains(r#"vertsize="1000""#));
        assert!(xml.contains(r#"baseline="850""#));
    }

    #[test]
    fn task177_ir_lineseg_takes_precedence_over_text() {
        // text 의 \n 개수가 2개(lineseg 3개 기대)이지만 IR의 line_segs 는 1개만 있음.
        // IR 기반 출력이 우선 — 1개만 출력돼야 함.
        let mut para = Paragraph::default();
        para.text = "a\nb\nc".to_string(); // 3줄
        para.line_segs.push(LineSeg {
            text_start: 0,
            vertical_pos: 0,
            line_height: 2000, // IR 값
            text_height: 2000,
            baseline_distance: 1700,
            line_spacing: 300,
            column_start: 0,
            segment_width: 40000,
            tag: 0,
            ..Default::default()
        });
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();
        // IR 에 1개만 있으므로 lineseg 도 1개만 출력 (rhwp 는 원본 보존)
        assert_eq!(xml.matches("<hp:lineseg ").count(), 1);
        assert!(
            xml.contains(r#"vertsize="2000""#),
            "IR value 2000 must be used, not fallback 1000"
        );
    }

    #[test]
    fn table_control_slot_emits_hp_tbl() {
        use crate::model::control::Control;
        use crate::model::table::{Cell, Table};

        let mut table = Table::default();
        table.row_count = 1;
        table.col_count = 1;
        table.common.width = 1000;
        table.common.height = 500;
        let mut cell = Cell::new_empty(0, 0, 1000, 500, 0);
        cell.paragraphs[0].text = "셀 내용".to_string();
        table.cells.push(cell);
        table.rebuild_grid();

        let mut para = Paragraph::default();
        para.text = "앞뒤".to_string();
        para.char_offsets = vec![0, 9];
        para.char_count = 11;
        para.controls.push(Control::Table(Box::new(table)));
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);

        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();

        assert!(xml.contains("<hp:tbl "), "table XML missing: {}", xml);
        assert!(xml.contains("<hp:tr>"));
        assert!(xml.contains("<hp:tc "));
        assert!(xml.contains("<hp:t>셀 내용</hp:t>"));
    }

    #[test]
    fn control_only_paragraph_uses_the_single_text_boundary() {
        use crate::model::control::Control;
        use crate::model::table::Table;

        let para = Paragraph {
            char_count: 25,
            controls: vec![Control::Table(Box::new(Table::default()))],
            has_para_text: true,
            ..Default::default()
        };
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);

        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();

        assert!(xml.contains("<hp:tbl "));
    }

    #[test]
    fn header_control_emits_nested_table() {
        use crate::model::control::Control;
        use crate::model::header_footer::{Header, HeaderFooterApply};
        use crate::model::table::{Cell, Table};

        let mut table = Table::default();
        table.row_count = 1;
        table.col_count = 1;
        table.common.width = 2400;
        table.common.height = 600;
        let mut cell = Cell::new_empty(0, 0, 2400, 600, 0);
        cell.paragraphs[0].text = "부서명".to_string();
        table.cells.push(cell);
        table.rebuild_grid();

        let mut header_para = Paragraph::default();
        header_para.controls.push(Control::Table(Box::new(table)));
        header_para.char_count = 9;
        header_para.has_para_text = true;

        let mut header = Header {
            apply_to: HeaderFooterApply::Odd,
            text_width: 2400,
            text_height: 600,
            paragraphs: vec![header_para],
            ..Default::default()
        };
        header.has_text_ref = false;
        header.has_num_ref = false;

        let mut para = Paragraph::default();
        para.controls.push(Control::Header(Box::new(header)));
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);

        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();

        assert!(xml.contains("<hp:header "), "header XML missing: {}", xml);
        assert!(xml.contains(r#"applyPageType="ODD""#));
        assert!(
            xml.contains("<hp:tbl "),
            "nested table XML missing: {}",
            xml
        );
        assert!(xml.contains("<hp:t>부서명</hp:t>"));
    }

    #[test]
    fn header_control_preserves_paragraph_linesegs() {
        use crate::model::control::Control;
        use crate::model::header_footer::{Header, HeaderFooterApply};

        let mut header_para = Paragraph {
            text: "머리말".to_string(),
            ..Default::default()
        };
        header_para.line_segs.push(LineSeg {
            text_start: 0,
            vertical_pos: 321,
            line_height: 1234,
            text_height: 1111,
            baseline_distance: 987,
            line_spacing: 654,
            column_start: 33,
            segment_width: 22222,
            tag: 444,
            ..Default::default()
        });

        let header = Header {
            apply_to: HeaderFooterApply::Both,
            text_width: 2400,
            text_height: 600,
            paragraphs: vec![header_para],
            ..Default::default()
        };

        let mut para = Paragraph::default();
        para.controls.push(Control::Header(Box::new(header)));
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);

        let xml = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();

        assert!(xml.contains("<hp:header "), "header XML missing: {}", xml);
        assert!(xml.contains(r#"<hp:lineseg textpos="0" vertpos="321" vertsize="1234" textheight="1111" baseline="987" spacing="654" horzpos="33" horzsize="22222" flags="444"/>"#),
            "header paragraph lineseg must preserve IR values exactly: {}",
            xml);
    }

    #[test]
    fn edited_preserved_header_paragraph_adds_missing_linesegarray() {
        let raw = HwpxRawFragment {
            xml: r#"<hp:ctrl><hp:header><hp:subList><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:t>수정 전</hp:t></hp:run><hp:vendorData value="keep"/></hp:p></hp:subList></hp:header></hp:ctrl>"#.to_string(),
            ..Default::default()
        };
        let paragraph = Paragraph {
            text: "수정 후".to_string(),
            line_segs: vec![LineSeg {
                line_height: 1200,
                text_height: 1000,
                baseline_distance: 850,
                line_spacing: 600,
                segment_width: 24000,
                tag: 393216,
                ..Default::default()
            }],
            ..Default::default()
        };
        let path = HeaderFooterParagraphPath {
            header_footer_paragraph_index: 0,
            cell_path: Vec::new(),
        };
        let (document, _) = make_doc_with_paragraph(paragraph.clone());
        let mut ctx = SerializeContext::collect_from_document(&document);

        let xml = materialize_header_footer_paragraphs(&raw, &[paragraph], &[path], &mut ctx)
            .expect("materialize edited header paragraph without source linesegarray");

        assert!(xml.contains("<hp:t>수정 후</hp:t>"));
        assert!(xml.contains("<hp:vendorData value=\"keep\"/>"));
        assert!(xml.contains("<hp:linesegarray><hp:lineseg "));
        assert!(
            xml.find("<hp:vendorData").unwrap() < xml.find("<hp:linesegarray>").unwrap(),
            "the synthesized linesegarray must be appended without reordering preserved children: {xml}"
        );
    }

    fn parse_serialize_parse_section(xml: &str) -> (Section, String, Section) {
        let first = crate::parser::hwpx::section::parse_hwpx_section(xml).expect("parse source");
        let mut doc = Document::default();
        doc.sections.push(first.clone());
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let serialized =
            String::from_utf8(write_section(&first, &doc, 0, &mut ctx).expect("serialize"))
                .expect("utf-8 section");
        let second = crate::parser::hwpx::section::parse_hwpx_section(&serialized)
            .expect("parse serialized");
        (first, serialized, second)
    }

    #[test]
    fn opaque_column_details_are_preserved_and_edits_fail_closed() {
        let source = r##"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:ctrl><hp:colPr id="" type="NEWSPAPER" layout="LEFT" colCount="2" sameSz="0" sameGap="720"><hp:colSz width="12000" gap="720"/><hp:colSz width="18000" gap="0"/><hp:colLine type="DASH" width="0.12 mm" color="#123456"/></hp:colPr></hp:ctrl></hp:run></hp:p></hs:sec>"##;
        let first = crate::parser::hwpx::section::parse_hwpx_section(source).expect("parse");
        let Control::ColumnDef(column) = &first.paragraphs[0].controls[0] else {
            panic!("column def")
        };
        assert!(column.raw_hwpx.is_some());

        let mut doc = Document::default();
        doc.sections.push(first.clone());
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let serialized = String::from_utf8(write_section(&first, &doc, 0, &mut ctx).unwrap())
            .expect("utf-8 section");
        assert!(serialized.contains(r#"<hp:colSz width="12000" gap="720"/>"#));
        assert!(
            serialized.contains(r##"<hp:colLine type="DASH" width="0.12 mm" color="#123456"/>"##)
        );

        let mut edited = first;
        let Control::ColumnDef(column) = &mut edited.paragraphs[0].controls[0] else {
            panic!("column def")
        };
        column.spacing = 900;
        let mut edited_doc = Document::default();
        edited_doc.sections.push(edited.clone());
        let mut edited_ctx = SerializeContext::collect_from_document(&edited_doc);
        let error = write_section(&edited, &edited_doc, 0, &mut edited_ctx).unwrap_err();
        assert!(error.to_string().contains("단 정의"));
    }

    #[test]
    fn preserved_secpr_keeps_extensions_while_merging_supported_margins() {
        let source = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:secPr textDirection="HORIZONTAL" spaceColumns="1134" tabStop="8000" outlineShapeIDRef="1" vendorFlag="keep"><hp:startNum pageStartsOn="BOTH" page="0" pic="0" tbl="0" equation="0"/><hp:visibility hideFirstHeader="0" hideFirstFooter="0" hideFirstMasterPage="0" border="SHOW_ALL" fill="SHOW_ALL" hideFirstEmptyLine="0"/><hp:pagePr width="59528" height="84186"><hp:margin header="4252" footer="4252" gutter="0" left="8504" right="8504" top="5668" bottom="4252"/></hp:pagePr><hp:future value="preserve"/></hp:secPr></hp:run></hp:p></hs:sec>"#;
        let mut section = crate::parser::hwpx::section::parse_hwpx_section(source).expect("parse");
        section.section_def.page_def.margin_left = 9000;
        let mut doc = Document::default();
        doc.sections.push(section.clone());
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let serialized = String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap())
            .expect("utf-8 section");

        assert!(serialized.contains(r#"vendorFlag="keep""#));
        assert!(serialized.contains(r#"<hp:future value="preserve"/>"#));
        assert!(serialized.contains(r#"left="9000""#));
    }

    #[test]
    fn structural_ctrls_parse_serialize_parse_preserve_supported_payloads_and_text() {
        let source = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:t>앞</hp:t><hp:ctrl><hp:colPr id="" type="Parallel" layout="RIGHT" colCount="2" sameSz="0" sameGap="720"/></hp:ctrl><hp:t>중</hp:t></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:autoNum num="12" numType="TABLE"><hp:autoNumFormat type="ROMAN_SMALL" userChar="※" prefixChar="(" suffixChar=")" supscript="1"/></hp:autoNum></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:newNum num="7" numType="FIGURE"/></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:pageNum pos="INSIDE_BOTTOM" formatType="LATIN_SMALL" sideChar="-"/></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:bookmark name="책갈피 &amp; 위치"/></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:pageHiding hideHeader="1" hideFooter="0" hideMasterPage="1" hideBorder="0" hideFill="1" hidePageNum="1"/></hp:ctrl><hp:t>뒤</hp:t></hp:run>
  </hp:p>
</hs:sec>"#;
        let (first, serialized, second) = parse_serialize_parse_section(source);
        let first_para = &first.paragraphs[0];
        let second_para = &second.paragraphs[0];

        assert_eq!(first_para.text, "앞중뒤");
        assert_eq!(second_para.text, first_para.text);
        assert_eq!(second_para.controls.len(), first_para.controls.len());
        assert_eq!(serialized.matches("<hp:colPr ").count(), 1);

        let Control::ColumnDef(column) = &second_para.controls[0] else {
            panic!("column def")
        };
        assert_eq!(column.column_type, ColumnType::Parallel);
        assert_eq!(column.direction, ColumnDirection::RightToLeft);
        assert_eq!(column.column_count, 2);
        assert!(!column.same_width);
        assert_eq!(column.spacing, 720);

        let Control::AutoNumber(auto_number) = &second_para.controls[1] else {
            panic!("auto number")
        };
        assert_eq!(auto_number.number_type, AutoNumberType::Table);
        assert_eq!(auto_number.number, 12);
        assert_eq!(auto_number.assigned_number, 12);
        assert_eq!(auto_number.format, 3);
        assert!(auto_number.superscript);
        assert_eq!(auto_number.user_symbol, '※');
        assert_eq!(auto_number.prefix_char, '(');
        assert_eq!(auto_number.suffix_char, ')');

        let Control::NewNumber(new_number) = &second_para.controls[2] else {
            panic!("new number")
        };
        assert_eq!(new_number.number_type, AutoNumberType::Picture);
        assert_eq!(new_number.number, 7);

        let Control::PageNumberPos(page_number) = &second_para.controls[3] else {
            panic!("page number")
        };
        assert_eq!(page_number.position, 10);
        assert_eq!(page_number.format, 5);
        assert_eq!(page_number.dash_char, '-');

        let Control::Bookmark(bookmark) = &second_para.controls[4] else {
            panic!("bookmark")
        };
        assert_eq!(bookmark.name, "책갈피 & 위치");

        let Control::PageHide(page_hide) = &second_para.controls[5] else {
            panic!("page hide")
        };
        assert!(page_hide.hide_header);
        assert!(page_hide.hide_master_page);
        assert!(page_hide.hide_fill);
        assert!(page_hide.hide_page_num);
        assert!(!page_hide.hide_footer);
        assert!(!page_hide.hide_border);
    }

    #[test]
    fn notes_and_hidden_comment_roundtrip_nested_paragraphs() {
        let source = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:ctrl><hp:footNote number="3" suffixChar=")" instId="31"><hp:subList><hp:p paraPrIDRef="2" styleIDRef="1"><hp:run charPrIDRef="4"><hp:t>각주 &amp; 내용</hp:t></hp:run></hp:p></hp:subList></hp:footNote></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:endNote number="5" suffixChar=")" instId="51"><hp:subList><hp:p paraPrIDRef="3" styleIDRef="2"><hp:run charPrIDRef="6"><hp:t>미주 내용</hp:t></hp:run></hp:p></hp:subList></hp:endNote></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:hiddenComment><hp:subList><hp:p paraPrIDRef="7" styleIDRef="3"><hp:run charPrIDRef="8"><hp:t>숨은 설명</hp:t></hp:run></hp:p></hp:subList></hp:hiddenComment></hp:ctrl></hp:run>
  </hp:p>
</hs:sec>"#;
        let (first, serialized, second) = parse_serialize_parse_section(source);
        assert_eq!(second.paragraphs[0].text, first.paragraphs[0].text);
        assert!(serialized.contains("<hp:footNote "));
        assert!(serialized.contains("<hp:endNote "));
        assert!(serialized.contains("<hp:hiddenComment>"));

        let footnote = second.paragraphs[0]
            .controls
            .iter()
            .find_map(|control| match control {
                Control::Footnote(note) => Some(note),
                _ => None,
            })
            .expect("footnote");
        assert_eq!(footnote.number, 3);
        assert_eq!(footnote.paragraphs[0].text, "각주 & 내용");
        assert_eq!(footnote.paragraphs[0].para_shape_id, 2);
        assert_eq!(footnote.paragraphs[0].style_id, 1);

        let endnote = second.paragraphs[0]
            .controls
            .iter()
            .find_map(|control| match control {
                Control::Endnote(note) => Some(note),
                _ => None,
            })
            .expect("endnote");
        assert_eq!(endnote.number, 5);
        assert_eq!(endnote.paragraphs[0].text, "미주 내용");

        let comment = second.paragraphs[0]
            .controls
            .iter()
            .find_map(|control| match control {
                Control::HiddenComment(comment) => Some(comment),
                _ => None,
            })
            .expect("hidden comment");
        assert_eq!(comment.paragraphs[0].text, "숨은 설명");
        assert_eq!(comment.paragraphs[0].para_shape_id, 7);
    }

    #[test]
    fn ruby_and_char_overlap_roundtrip_supported_payloads() {
        let source = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:t>앞</hp:t><hp:dutmal posType="TOP" align="CENTER"><hp:mainText>漢</hp:mainText><hp:subText>한</hp:subText></hp:dutmal><hp:compose circleType="SHAPE_RECTANGLE" charSz="87" composeType="OVERLAP"><hp:composeText>가나</hp:composeText><hp:charPr prIDRef="4"/><hp:charPr prIDRef="9"/></hp:compose><hp:t>뒤</hp:t></hp:run>
  </hp:p>
</hs:sec>"#;
        let (first, serialized, second) = parse_serialize_parse_section(source);
        assert_eq!(second.paragraphs[0].text, first.paragraphs[0].text);
        assert!(serialized.contains("<hp:dutmal "));
        assert!(serialized.contains("<hp:compose "));

        let ruby = second.paragraphs[0]
            .controls
            .iter()
            .find_map(|control| match control {
                Control::Ruby(ruby) => Some(ruby),
                _ => None,
            })
            .expect("ruby");
        assert_eq!(ruby.ruby_text, "한");
        assert_eq!(ruby.alignment, 2);

        let overlap = second.paragraphs[0]
            .controls
            .iter()
            .find_map(|control| match control {
                Control::CharOverlap(overlap) => Some(overlap),
                _ => None,
            })
            .expect("char overlap");
        assert_eq!(overlap.chars, vec!['가', '나']);
        assert_eq!(overlap.border_type, 3);
        assert_eq!(overlap.inner_char_size, 87);
        assert_eq!(overlap.expansion, 1);
        assert_eq!(overlap.char_shape_ids, vec![4, 9]);
    }

    #[test]
    fn hyperlink_control_is_exported_as_standard_hwpx_hyperlink_field() {
        use crate::model::control::{FieldType, Hyperlink};

        let mut paragraph = Paragraph::default();
        paragraph.controls.push(Control::Hyperlink(Hyperlink {
            url: "https://example.invalid/a?x=1&y=2".to_string(),
            text: "링크 <열기>".to_string(),
        }));
        let (doc, section) = make_doc_with_paragraph(paragraph);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let serialized =
            String::from_utf8(write_section(&section, &doc, 0, &mut ctx).unwrap()).unwrap();
        let reparsed = crate::parser::hwpx::section::parse_hwpx_section(&serialized).unwrap();

        assert!(serialized.contains(r#"type="HYPERLINK""#));
        assert!(serialized.contains("https://example.invalid/a?x=1&amp;y=2"));
        assert_eq!(reparsed.paragraphs[0].text, "링크 <열기>");
        let field = reparsed.paragraphs[0]
            .controls
            .iter()
            .find_map(|control| match control {
                Control::Field(field) => Some(field),
                _ => None,
            })
            .expect("HWPX hyperlinks normalize to field controls");
        assert_eq!(field.field_type, FieldType::Hyperlink);
        assert_eq!(field.command, "https://example.invalid/a?x=1&y=2");
    }

    #[test]
    fn form_controls_parse_serialize_parse_without_losing_payloads() {
        use crate::model::control::FormType;

        let source = r##"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0">
    <hp:btn name="버튼" caption="실행&lt;&amp;" foreColor="#112233" backColor="#445566" enabled="1" command="run"><hp:formCharPr charPrIDRef="1" followContext="0" autoSz="0" wordWrap="0"/><hp:sz width="1000" height="500" widthRelTo="ABSOLUTE" heightRelTo="ABSOLUTE" protect="0"/><hp:pos treatAsChar="1"/><hp:outMargin left="0" right="0" top="0" bottom="0"/></hp:btn>
    <hp:checkBtn name="체크" caption="선택" value="CHECKED" foreColor="#000000" backColor="#FFFFFF" enabled="1" triState="1"><hp:formCharPr charPrIDRef="2"/><hp:sz width="1100" height="600"/><hp:pos treatAsChar="1"/><hp:outMargin left="1" right="2" top="3" bottom="4"/></hp:checkBtn>
    <hp:radioBtn name="라디오" caption="항목" value="UNCHECKED" foreColor="#000000" backColor="#FFFFFF" enabled="0" radioGroupName="그룹"><hp:formCharPr charPrIDRef="3"/><hp:sz width="1200" height="700"/><hp:pos treatAsChar="0"/><hp:outMargin left="0" right="0" top="0" bottom="0"/></hp:radioBtn>
    <hp:comboBox name="목록" selectedValue="둘&lt;&amp;" foreColor="#000000" backColor="#FFFFFF" enabled="1" editable="1"><hp:formCharPr charPrIDRef="4"/><hp:sz width="1300" height="800"/><hp:pos treatAsChar="1"/><hp:outMargin left="0" right="0" top="0" bottom="0"/><hp:listItem value="하나"/><hp:listItem value="둘&lt;&amp;"/></hp:comboBox>
    <hp:edit name="입력" foreColor="#000000" backColor="#FFFFFF" enabled="1" multiline="1"><hp:formCharPr charPrIDRef="5"/><hp:sz width="1400" height="900"/><hp:pos treatAsChar="1"/><hp:outMargin left="0" right="0" top="0" bottom="0"/><hp:text xml:space="preserve">입력 &lt;&amp; 값</hp:text></hp:edit>
  </hp:run></hp:p>
</hs:sec>"##;

        let (first, serialized, second) = parse_serialize_parse_section(source);
        assert_eq!(serialized.matches("<hp:btn ").count(), 1);
        assert_eq!(serialized.matches("<hp:checkBtn ").count(), 1);
        assert_eq!(serialized.matches("<hp:radioBtn ").count(), 1);
        assert_eq!(serialized.matches("<hp:comboBox ").count(), 1);
        assert_eq!(serialized.matches("<hp:edit ").count(), 1);

        let first_forms = first.paragraphs[0]
            .controls
            .iter()
            .filter_map(|control| match control {
                Control::Form(form) => Some(form),
                _ => None,
            })
            .collect::<Vec<_>>();
        let second_forms = second.paragraphs[0]
            .controls
            .iter()
            .filter_map(|control| match control {
                Control::Form(form) => Some(form),
                _ => None,
            })
            .collect::<Vec<_>>();
        assert_eq!(first_forms.len(), 5);
        assert_eq!(second_forms.len(), first_forms.len());
        assert_eq!(
            second_forms
                .iter()
                .map(|form| form.form_type)
                .collect::<Vec<_>>(),
            vec![
                FormType::PushButton,
                FormType::CheckBox,
                FormType::RadioButton,
                FormType::ComboBox,
                FormType::Edit,
            ]
        );
        for (expected, actual) in first_forms.into_iter().zip(second_forms) {
            assert_eq!(actual.name, expected.name);
            assert_eq!(actual.caption, expected.caption);
            assert_eq!(actual.text, expected.text);
            assert_eq!(actual.width, expected.width);
            assert_eq!(actual.height, expected.height);
            assert_eq!(actual.fore_color, expected.fore_color);
            assert_eq!(actual.back_color, expected.back_color);
            assert_eq!(actual.value, expected.value);
            assert_eq!(actual.enabled, expected.enabled);
            assert_eq!(actual.properties, expected.properties);
        }
    }

    #[test]
    fn hwpx_origin_picture_shapes_and_switch_keep_exact_raw_fragments() {
        let picture = r#"<hp:pic id="11" zOrder="2" textWrap="SQUARE" instid="11" ext:label="A&amp;B"><hp:offset x="10" y="20"/><hp:curSz width="3000" height="2000"/><hp:sz width="3000" height="2000"/><hp:pos treatAsChar="1"/><hp:imgClip left="0" right="0" top="0" bottom="0"/><hp:inMargin left="1" right="2" top="3" bottom="4"/><hc:img binaryItemIDRef="image1" bright="0" contrast="0" effect="REAL_PIC"/><ext:meta><![CDATA[picture<opaque>]]></ext:meta></hp:pic>"#;
        let rectangle = r#"<hp:rect id="22" zOrder="3" textWrap="TOP_AND_BOTTOM" instid="22" ext:mode="keep"><hp:curSz width="4000" height="1000"/><hp:pos treatAsChar="0" vertOffset="7" horzOffset="8"/><ext:shapeData value="x&amp;y"/></hp:rect>"#;
        let switch = r#"<hp:switch ext:choice="chart"><hp:case hp:required-namespace="http://www.hancom.co.kr/hwpml/2016/ooxmlchart"><hp:chart chartIDRef="Chart/chart3.xml" zOrder="4" instid="33"><hp:sz width="5000" height="2500"/><hp:pos treatAsChar="0"/></hp:chart></hp:case><hp:default><hp:ole binaryItemIDRef="ole9" zOrder="4" instid="33"><hp:sz width="5000" height="2500"/></hp:ole></hp:default></hp:switch>"#;
        let source = format!(
            r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" xmlns:hc="http://www.hancom.co.kr/hwpml/2011/core" xmlns:ext="urn:rhwp:test"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0">{picture}{rectangle}{switch}</hp:run></hp:p></hs:sec>"#
        );

        let (first, serialized, second) = parse_serialize_parse_section(&source);
        assert_eq!(first.paragraphs[0].controls.len(), 3);
        assert!(matches!(
            first.paragraphs[0].controls[0],
            Control::Picture(_)
        ));
        assert!(matches!(first.paragraphs[0].controls[1], Control::Shape(_)));
        assert!(matches!(first.paragraphs[0].controls[2], Control::Shape(_)));
        assert!(serialized.contains(picture), "{serialized}");
        assert!(serialized.contains(rectangle), "{serialized}");
        assert!(serialized.contains(switch), "{serialized}");
        assert!(serialized.contains(r#"xmlns:ext="urn:rhwp:test""#));
        let second_opaque_objects = second.paragraphs[0]
            .controls
            .iter()
            .filter(|control| matches!(control, Control::Picture(_) | Control::Shape(_)))
            .collect::<Vec<_>>();
        assert_eq!(second_opaque_objects.len(), 3);
        assert!(matches!(second_opaque_objects[0], Control::Picture(_)));
        assert!(matches!(second_opaque_objects[1], Control::Shape(_)));
        assert!(matches!(second_opaque_objects[2], Control::Shape(_)));
    }

    #[test]
    fn every_parsed_hwpx_shape_family_uses_the_lossless_raw_path() {
        let fragments = [
            r#"<hp:line id="1"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:line>"#,
            r#"<hp:rect id="2"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:rect>"#,
            r#"<hp:ellipse id="3"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:ellipse>"#,
            r#"<hp:arc id="4"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:arc>"#,
            r#"<hp:polygon id="5"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:polygon>"#,
            r#"<hp:curve id="6"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:curve>"#,
            r#"<hp:container id="7"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/><hp:rect id="71"><hp:sz width="5" height="5"/></hp:rect></hp:container>"#,
            r#"<hp:chart chartIDRef="Chart/chart8.xml" id="8"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:chart>"#,
            r#"<hp:ole binaryItemIDRef="ole9" id="9"><hp:sz width="10" height="10"/><hp:pos treatAsChar="1"/></hp:ole>"#,
            r#"<hp:switch><hp:case><hp:chart chartIDRef="Chart/chart10.xml"><hp:sz width="10" height="10"/></hp:chart></hp:case><hp:default><hp:ole binaryItemIDRef="ole10"><hp:sz width="10" height="10"/></hp:ole></hp:default></hp:switch>"#,
        ];
        let source = format!(
            r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0">{}</hp:run></hp:p></hs:sec>"#,
            fragments.concat()
        );

        let (first, serialized, second) = parse_serialize_parse_section(&source);
        assert_eq!(
            first.paragraphs[0]
                .controls
                .iter()
                .filter(|control| matches!(control, Control::Shape(_)))
                .count(),
            fragments.len()
        );
        for fragment in fragments {
            assert!(
                serialized.contains(fragment),
                "missing exact fragment: {fragment}"
            );
        }
        assert_eq!(
            second.paragraphs[0]
                .controls
                .iter()
                .filter(|control| matches!(control, Control::Shape(_)))
                .count(),
            fragments.len()
        );
    }

    #[test]
    fn unknown_run_level_extension_keeps_entities_cdata_and_root_namespace() {
        let opaque = r#"<ext:opaque ext:flag="A&amp;B"><ext:value xml:space="preserve"><![CDATA[raw <value> & data]]></ext:value></ext:opaque>"#;
        let empty_opaque = r#"<ext:empty ext:flag='single' />"#;
        let source = format!(
            r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" xmlns:ext="urn:rhwp:opaque"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:t>앞</hp:t>{opaque}{empty_opaque}<hp:t>뒤</hp:t></hp:run></hp:p></hs:sec>"#
        );

        let (first, serialized, second) = parse_serialize_parse_section(&source);
        assert_eq!(first.paragraphs[0].text, "앞뒤");
        assert_eq!(
            first.paragraphs[0]
                .controls
                .iter()
                .filter(|control| matches!(control, Control::Unknown(_)))
                .count(),
            2
        );
        assert!(serialized.contains(opaque), "{serialized}");
        assert!(serialized.contains(empty_opaque), "{serialized}");
        assert!(serialized.contains(r#"xmlns:ext="urn:rhwp:opaque""#));
        assert_eq!(second.paragraphs[0].text, "앞뒤");
        assert_eq!(
            second.paragraphs[0]
                .controls
                .iter()
                .filter(|control| matches!(control, Control::Unknown(_)))
                .count(),
            2
        );
    }

    #[test]
    fn new_or_edited_shape_without_lossless_model_serializer_fails_closed() {
        use crate::model::shape::{RectangleShape, ShapeObject};

        let mut para = Paragraph::default();
        para.controls
            .push(Control::Shape(Box::new(ShapeObject::Rectangle(
                RectangleShape::default(),
            ))));
        para.char_count = 9;
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let error = write_section(&section, &doc, 0, &mut ctx).unwrap_err();
        assert!(
            error
                .to_string()
                .contains("원본 HWPX XML이 없는 신규/변환 Rectangle Shape"),
            "{error}"
        );

        let source = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:rect id="1" zOrder="0"><hp:sz width="100" height="200"/><hp:pos treatAsChar="1"/></hp:rect></hp:run></hp:p></hs:sec>"#;
        let mut parsed = crate::parser::hwpx::section::parse_hwpx_section(source).unwrap();
        let Control::Shape(shape) = &mut parsed.paragraphs[0].controls[0] else {
            panic!("expected shape")
        };
        shape.common_mut().width += 1;
        let mut doc = Document::default();
        doc.sections.push(parsed.clone());
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let error = write_section(&parsed, &doc, 0, &mut ctx).unwrap_err();
        assert!(
            error.to_string().contains("편집된 Rectangle Shape"),
            "{error}"
        );
    }

    #[test]
    fn new_or_edited_picture_without_lossless_model_serializer_fails_closed() {
        let mut para = Paragraph::default();
        para.controls.push(Control::Picture(Box::default()));
        para.char_count = 9;
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let error = write_section(&section, &doc, 0, &mut ctx).unwrap_err();
        assert!(
            error
                .to_string()
                .contains("원본 HWPX XML이 없는 신규/변환 Picture"),
            "{error}"
        );

        let source = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" xmlns:hc="http://www.hancom.co.kr/hwpml/2011/core"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:pic id="1"><hp:sz width="100" height="200"/><hp:pos treatAsChar="1"/><hc:img binaryItemIDRef="image1"/></hp:pic></hp:run></hp:p></hs:sec>"#;
        let mut parsed = crate::parser::hwpx::section::parse_hwpx_section(source).unwrap();
        let Control::Picture(picture) = &mut parsed.paragraphs[0].controls[0] else {
            panic!("expected picture")
        };
        picture.common.width += 1;
        let mut doc = Document::default();
        doc.sections.push(parsed.clone());
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let error = write_section(&parsed, &doc, 0, &mut ctx).unwrap_err();
        assert!(error.to_string().contains("편집된 Picture"), "{error}");
    }

    #[test]
    fn unsupported_switch_is_preserved_and_section_def_alias_is_validated() {
        let switch = r#"<hp:switch><hp:case><ext:future value="1"/></hp:case></hp:switch>"#;
        let source = format!(
            r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" xmlns:ext="urn:rhwp:future"><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0">{switch}</hp:run></hp:p></hs:sec>"#
        );
        let (first, serialized, second) = parse_serialize_parse_section(&source);
        assert!(matches!(
            first.paragraphs[0].controls[0],
            Control::Unknown(_)
        ));
        assert!(serialized.contains(switch));
        assert!(second.paragraphs[0]
            .controls
            .iter()
            .any(|control| matches!(control, Control::Unknown(_))));

        let mut para = Paragraph::default();
        para.controls.push(Control::SectionDef(Box::default()));
        let (doc, section) = make_doc_with_paragraph(para);
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let serialized = write_section(&section, &doc, 0, &mut ctx).unwrap();
        assert_eq!(
            String::from_utf8(serialized)
                .unwrap()
                .matches("<hp:secPr")
                .count(),
            1,
            "matching HWP alias must use the single HWPX secPr"
        );

        let mut divergent = section.clone();
        let Control::SectionDef(alias) = &mut divergent.paragraphs[0].controls[0] else {
            panic!("section def")
        };
        alias.page_def.margin_left = 1;
        let mut divergent_doc = doc.clone();
        divergent_doc.sections[0] = divergent.clone();
        let mut ctx = SerializeContext::collect_from_document(&divergent_doc);
        let error = write_section(&divergent, &divergent_doc, 0, &mut ctx).unwrap_err();
        assert!(
            error.to_string().contains("실제 구역 정의와 달라"),
            "{error}"
        );
    }
}
