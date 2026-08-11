//! section*.xml 파싱 — HWPX 섹션 본문을 Section 모델로 변환
//!
//! 섹션 XML의 문단(<hp:p>), 텍스트 런(<hp:run>), 표(<hp:tbl>),
//! 이미지(<hp:pic>) 등을 기존 Document 모델로 변환한다.

use quick_xml::escape::unescape;
use quick_xml::events::Event;
use quick_xml::Reader;

use crate::model::control::{
    AutoNumber, AutoNumberType, Bookmark, CharOverlap, Control, Equation, Field, FieldType,
    FormObject, FormType, HiddenComment, NewNumber, PageHide, PageNumberPos, Ruby, UnknownControl,
};
use crate::model::document::{Section, SectionDef};
use crate::model::footnote::{Endnote, Footnote};
use crate::model::header_footer::{Footer, Header, HeaderFooterApply};
use crate::model::image::{CropInfo, ImageAttr, ImageEffect};
use crate::model::page::{ColumnDef, ColumnDirection, ColumnType, PageDef};
use crate::model::paragraph::{CharShapeRef, FieldRange, LineSeg, Paragraph};
use crate::model::shape::{
    ArcShape, CommonObjAttr, CurveShape, DrawingObjAttr, EllipseShape, GroupShape, HorzAlign,
    HorzRelTo, LineShape, PolygonShape, RectangleShape, ShapeComponentAttr, ShapeObject, TextBox,
    TextWrap, VertAlign, VertRelTo,
};
use crate::model::style::{Fill, ShapeBorderLine};
use crate::model::table::{Cell, Table, TablePageBreak, VerticalAlign};
use crate::model::HwpUnit16;
use crate::model::HwpxRawFragment;

use super::utils::{
    attr_str, local_name, parse_bool, parse_color, parse_color_str, parse_i16, parse_i32, parse_i8,
    parse_u16, parse_u32, parse_u8, skip_element,
};
use super::HwpxError;

fn capture_raw_element(
    e: &quick_xml::events::BytesStart,
    reader: &Reader<&[u8]>,
    empty: bool,
) -> Result<String, HwpxError> {
    let mut raw = Vec::with_capacity(e.len() + 2);
    raw.push(b'<');
    raw.extend_from_slice(e.as_ref());
    if empty {
        raw.extend_from_slice(b"/>");
    } else {
        raw.push(b'>');
        // Reader<&[u8]>의 get_ref()는 원본 전체가 아니라 아직 읽지 않은 suffix다.
        // 별도 reader로 해당 suffix의 대응 종료 태그까지만 선행 탐색하면 byte offset을
        // 역산하지 않고도 내부 공백·엔터티·CDATA를 원문 그대로 복사할 수 있다.
        let remaining: &[u8] = reader.get_ref();
        let end = raw_element_suffix_end(remaining).ok_or_else(|| {
            HwpxError::XmlError(format!(
                "HWPX 원본 <{}> 요소가 닫히지 않음",
                String::from_utf8_lossy(e.name().as_ref())
            ))
        })?;
        raw.extend_from_slice(&remaining[..end]);
    }
    String::from_utf8(raw)
        .map_err(|error| HwpxError::ConversionError(format!("HWPX 원본 XML UTF-8: {error}")))
}

/// 이미 시작 태그를 읽은 시점의 input suffix에서 대응 종료 태그 끝을 찾는다.
///
/// `quick_xml::Reader<&[u8]>::get_ref()`는 unread suffix를 반환하므로 별도 Reader로
/// 읽으면 현재 시작 태그가 스택에 없어 정상 종료 태그를 오류로 본다. 이 스캐너는 XML
/// 이름을 추정하지 않고 well-formed 중첩 깊이만 세며, 인용 속성·주석·CDATA·PI 안의
/// `<`/`>`는 구조로 세지 않는다.
fn raw_element_suffix_end(source: &[u8]) -> Option<usize> {
    let mut cursor = 0usize;
    let mut depth = 1u32;
    while cursor < source.len() {
        let relative = source[cursor..].iter().position(|byte| *byte == b'<')?;
        let start = cursor + relative;

        if source[start..].starts_with(b"<!--") {
            cursor = find_bytes(source, start + 4, b"-->")? + 3;
            continue;
        }
        if source[start..].starts_with(b"<![CDATA[") {
            cursor = find_bytes(source, start + 9, b"]]>")? + 3;
            continue;
        }
        if source[start..].starts_with(b"<?") {
            cursor = find_bytes(source, start + 2, b"?>")? + 2;
            continue;
        }

        let tag_end = find_xml_tag_end(source, start + 1)?;
        if source.get(start + 1) == Some(&b'/') {
            depth = depth.checked_sub(1)?;
            if depth == 0 {
                return Some(tag_end + 1);
            }
        } else if source.get(start + 1) != Some(&b'!') {
            let self_closing = source[start + 1..tag_end]
                .iter()
                .rev()
                .find(|byte| !byte.is_ascii_whitespace())
                .is_some_and(|byte| *byte == b'/');
            if !self_closing {
                depth += 1;
            }
        }
        cursor = tag_end + 1;
    }
    None
}

fn find_xml_tag_end(source: &[u8], mut cursor: usize) -> Option<usize> {
    let mut quote = None;
    while cursor < source.len() {
        match (quote, source[cursor]) {
            (Some(active), byte) if byte == active => quote = None,
            (None, b'\'' | b'"') => quote = Some(source[cursor]),
            (None, b'>') => return Some(cursor),
            _ => {}
        }
        cursor += 1;
    }
    None
}

fn find_bytes(source: &[u8], start: usize, needle: &[u8]) -> Option<usize> {
    source
        .get(start..)?
        .windows(needle.len())
        .position(|window| window == needle)
        .map(|position| start + position)
}

fn make_raw_fragment(xml: String, model_snapshot: String) -> HwpxRawFragment {
    HwpxRawFragment {
        xml,
        namespace_declarations: Vec::new(),
        model_snapshot,
    }
}

fn namespace_declarations(e: &quick_xml::events::BytesStart) -> Vec<(String, String)> {
    e.attributes()
        .flatten()
        .filter_map(|attribute| {
            let key = String::from_utf8_lossy(attribute.key.as_ref()).to_string();
            key.starts_with("xmlns").then(|| {
                (
                    key,
                    String::from_utf8_lossy(attribute.value.as_ref()).to_string(),
                )
            })
        })
        .collect()
}

fn attach_root_namespaces(section: &mut Section, declarations: &[(String, String)]) {
    if let Some(raw) = section.section_def.raw_hwpx.as_mut() {
        raw.namespace_declarations = declarations.to_vec();
    }
    for paragraph in &mut section.paragraphs {
        attach_paragraph_namespaces(paragraph, declarations);
    }
}

fn attach_paragraph_namespaces(paragraph: &mut Paragraph, declarations: &[(String, String)]) {
    for control in &mut paragraph.controls {
        match control {
            Control::Picture(picture) => {
                if let Some(raw) = picture.common.raw_hwpx.as_mut() {
                    raw.namespace_declarations = declarations.to_vec();
                }
            }
            Control::Shape(shape) => {
                if let Some(raw) = shape.common_mut().raw_hwpx.as_mut() {
                    raw.namespace_declarations = declarations.to_vec();
                }
            }
            Control::ColumnDef(column) => {
                if let Some(raw) = column.raw_hwpx.as_mut() {
                    raw.namespace_declarations = declarations.to_vec();
                }
            }
            Control::Unknown(unknown) => {
                if let Some(raw) = unknown.raw_hwpx.as_mut() {
                    raw.namespace_declarations = declarations.to_vec();
                }
            }
            Control::Table(table) => {
                for cell in &mut table.cells {
                    for paragraph in &mut cell.paragraphs {
                        attach_paragraph_namespaces(paragraph, declarations);
                    }
                }
                if let Some(caption) = table.caption.as_mut() {
                    for paragraph in &mut caption.paragraphs {
                        attach_paragraph_namespaces(paragraph, declarations);
                    }
                }
            }
            Control::Header(header) => {
                if let Some(raw) = header.raw_hwpx.as_mut() {
                    raw.namespace_declarations = declarations.to_vec();
                }
                for paragraph in &mut header.paragraphs {
                    attach_paragraph_namespaces(paragraph, declarations);
                }
                let mut snapshot = header.clone();
                snapshot.raw_hwpx = None;
                if let Some(raw) = header.raw_hwpx.as_mut() {
                    raw.model_snapshot = format!("{snapshot:?}");
                }
            }
            Control::Footer(footer) => {
                if let Some(raw) = footer.raw_hwpx.as_mut() {
                    raw.namespace_declarations = declarations.to_vec();
                }
                for paragraph in &mut footer.paragraphs {
                    attach_paragraph_namespaces(paragraph, declarations);
                }
                let mut snapshot = footer.clone();
                snapshot.raw_hwpx = None;
                if let Some(raw) = footer.raw_hwpx.as_mut() {
                    raw.model_snapshot = format!("{snapshot:?}");
                }
            }
            Control::Footnote(note) => {
                for paragraph in &mut note.paragraphs {
                    attach_paragraph_namespaces(paragraph, declarations);
                }
            }
            Control::Endnote(note) => {
                for paragraph in &mut note.paragraphs {
                    attach_paragraph_namespaces(paragraph, declarations);
                }
            }
            Control::HiddenComment(comment) => {
                for paragraph in &mut comment.paragraphs {
                    attach_paragraph_namespaces(paragraph, declarations);
                }
            }
            _ => {}
        }
    }
}

fn attach_picture_raw(control: &mut Control, raw_xml: String) -> Result<(), HwpxError> {
    let Control::Picture(picture) = control else {
        return Err(HwpxError::ConversionError(
            "HWPX picture 원본을 Picture 모델에 연결할 수 없음".to_string(),
        ));
    };
    picture.common.raw_hwpx = None;
    let snapshot = format!("{picture:?}");
    picture.common.raw_hwpx = Some(make_raw_fragment(raw_xml, snapshot));
    Ok(())
}

fn attach_shape_raw(control: &mut Control, raw_xml: String) -> Result<(), HwpxError> {
    let Control::Shape(shape) = control else {
        return Err(HwpxError::ConversionError(
            "HWPX shape 원본을 Shape 모델에 연결할 수 없음".to_string(),
        ));
    };
    shape.common_mut().raw_hwpx = None;
    let snapshot = format!("{shape:?}");
    shape.common_mut().raw_hwpx = Some(make_raw_fragment(raw_xml, snapshot));
    Ok(())
}

fn opaque_control_from_raw(raw_xml: String) -> Control {
    let ctrl_id = 0;
    Control::Unknown(UnknownControl {
        ctrl_id,
        raw_hwpx: Some(make_raw_fragment(raw_xml, format!("ctrl_id={ctrl_id}"))),
    })
}

/// section*.xml을 파싱하여 Section 모델로 변환한다.
pub fn parse_hwpx_section(xml: &str) -> Result<Section, HwpxError> {
    let mut section = Section::default();
    let mut root_namespaces = Vec::new();
    let mut reader = Reader::from_str(xml);
    let mut buf = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let ename = e.name();
                let local = local_name(ename.as_ref());
                match local {
                    b"sec" => root_namespaces = namespace_declarations(e),
                    b"p" => {
                        // 최상위 문단
                        let (para, sec_def_opt) = parse_paragraph(e, &mut reader)?;
                        if let Some(sec_def) = sec_def_opt {
                            section.section_def = sec_def;
                        }
                        section.paragraphs.push(para);
                    }
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("section: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    attach_root_namespaces(&mut section, &root_namespaces);
    Ok(section)
}

// ─── SectionDef / PageDef ───

fn parse_section_def_start(e: &quick_xml::events::BytesStart, sec_def: &mut SectionDef) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"textDirection" => {
                let val = attr_str(&attr);
                sec_def.text_direction = if val == "VERTICAL" { 1 } else { 0 };
            }
            b"tabStop" => {
                sec_def.default_tab_spacing = parse_u32(&attr);
            }
            b"spaceColumns" => sec_def.column_spacing = parse_i16(&attr),
            b"outlineShapeIDRef" => sec_def.outline_numbering_id = parse_u16(&attr),
            _ => {}
        }
    }
}

fn parse_page_pr(e: &quick_xml::events::BytesStart, page: &mut PageDef) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"width" => page.width = parse_u32(&attr),
            b"height" => page.height = parse_u32(&attr),
            // HWPX에서는 landscape 플래그를 false로 유지한다.
            // HWPX의 width/height는 이미 실제 용지 방향대로 저장되어 있어
            // 렌더러가 추가로 교환(swap)할 필요가 없다.
            // HWP 바이너리는 항상 짧은변=width, 긴변=height로 저장하고
            // landscape=true일 때 렌더러가 교환하지만, HWPX는 다른 규약을 따른다.
            b"landscape" => { /* 무시: landscape = false 유지 */ }
            _ => {}
        }
    }
}

fn parse_page_margin(e: &quick_xml::events::BytesStart, page: &mut PageDef) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"left" => page.margin_left = parse_u32(&attr),
            b"right" => page.margin_right = parse_u32(&attr),
            b"top" => page.margin_top = parse_u32(&attr),
            b"bottom" => page.margin_bottom = parse_u32(&attr),
            b"header" => page.margin_header = parse_u32(&attr),
            b"footer" => page.margin_footer = parse_u32(&attr),
            b"gutter" => page.margin_gutter = parse_u32(&attr),
            _ => {}
        }
    }
}

// ─── Paragraph ───

fn parse_paragraph(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<(Paragraph, Option<SectionDef>), HwpxError> {
    let mut para = Paragraph::default();
    let mut sec_def: Option<SectionDef> = None;

    // 문단 어트리뷰트
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"paraPrIDRef" => para.para_shape_id = parse_u16(&attr),
            b"styleIDRef" => para.style_id = parse_u8(&attr),
            b"columnBreak" => {
                if parse_u8(&attr) == 1 {
                    para.column_type = crate::model::paragraph::ColumnBreakType::Column;
                }
            }
            b"pageBreak" => {
                if parse_u8(&attr) == 1 {
                    para.column_type = crate::model::paragraph::ColumnBreakType::Page;
                }
            }
            _ => {}
        }
    }

    // 문단 내용 파싱
    let mut buf = Vec::new();
    let mut text_parts: Vec<String> = Vec::new();
    let mut open_fields: Vec<(usize, usize)> = Vec::new();
    let mut current_char_shape_id: u32 = 0;
    let mut char_shape_changes: Vec<(u32, u32)> = Vec::new(); // (utf16_pos, char_shape_id)

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"run" => {
                        // 런 시작: charPrIDRef 읽기
                        for attr in ce.attributes().flatten() {
                            if attr.key.as_ref() == b"charPrIDRef" {
                                current_char_shape_id = parse_u32(&attr);
                            }
                        }
                        // 현재 UTF-16 위치에서 글자모양 변경 기록
                        let utf16_pos = calc_utf16_len_from_parts(&text_parts);
                        char_shape_changes.push((utf16_pos, current_char_shape_id));
                    }
                    b"t" => {
                        // 텍스트 읽기 (탭 확장 데이터 포함)
                        let (text, tab_exts) = read_text_content_with_tabs(reader)?;
                        text_parts.push(text);
                        para.tab_extended.extend(tab_exts);
                    }
                    b"tbl" => {
                        // 표 파싱
                        let table = parse_table(ce, reader)?;
                        // 표 위치에 제어 문자(0x0002) 삽입
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(Control::Table(Box::new(table)));
                    }
                    b"pic" => {
                        // 이미지 파싱
                        let pic = parse_picture(ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(pic);
                    }
                    b"switch" => {
                        // <hp:switch> — OOXML 차트 또는 OLE fallback
                        // 구조: <hp:switch>
                        //         <hp:case hp:required-namespace="...ooxmlchart">
                        //           <hp:chart chartIDRef="Chart/chartN.xml" .../>
                        //         </hp:case>
                        //         <hp:default><hp:ole .../></hp:default>
                        //       </hp:switch>
                        if let Some(ctrl) = parse_switch_chart_or_ole(ce, reader)? {
                            text_parts.push("\u{0002}".to_string());
                            para.controls.push(ctrl);
                        }
                    }
                    b"chart" => {
                        // <hp:chart> 직접 출현 (switch 없이) — 아직 보지 못한 변형. 안전 경로.
                        if let Some(ctrl) = parse_hp_chart_element(ce, reader)? {
                            text_parts.push("\u{0002}".to_string());
                            para.controls.push(ctrl);
                        }
                    }
                    b"ole" => {
                        // <hp:ole> 직접 출현 (switch 없이)
                        if let Some(ctrl) = parse_hp_ole_element(ce, reader)? {
                            text_parts.push("\u{0002}".to_string());
                            para.controls.push(ctrl);
                        }
                    }
                    b"secPr" => {
                        // 문단 내 섹션 정의 파싱
                        let raw_xml = capture_raw_element(ce, reader, false)?;
                        let mut sd = SectionDef::default();
                        parse_section_def_start(ce, &mut sd);
                        let col_def_opt = parse_sec_pr_children(reader, &mut sd)?;
                        let model_snapshot = format!("{sd:?}");
                        sd.raw_hwpx = Some(make_raw_fragment(raw_xml, model_snapshot));
                        sec_def = Some(sd);
                        // 한컴 lineSeg.textpos는 secPr을 8 UTF-16 단위로 세지만,
                        // 모델의 문자 수에는 SectionDef를 중복 포함하지 않는다.
                        para.hwpx_section_def_text_gap = 8;
                        // colPr이 있으면 ColumnDef 컨트롤 추가 (초기 단 정의)
                        if let Some(cd) = col_def_opt {
                            para.controls.push(Control::ColumnDef(cd));
                            text_parts.push("\u{0002}".to_string());
                        }
                    }
                    b"linesegarray" => {
                        // lineseg 배열 파싱
                        parse_lineseg_array(reader, &mut para)?;
                    }
                    b"rect" | b"ellipse" | b"line" | b"arc" | b"polygon" | b"curve" => {
                        // 그리기 객체 파싱
                        let shape = parse_shape_object(local, ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(shape);
                    }
                    b"container" => {
                        // 묶음(그룹) 객체 파싱
                        let group = parse_container(ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(group);
                    }
                    b"ctrl" => {
                        parse_ctrl(
                            ce,
                            reader,
                            &mut para.controls,
                            &mut text_parts,
                            &mut open_fields,
                            &mut para.field_ranges,
                        )?;
                    }
                    b"compose" => {
                        // 글자겹침 (CharOverlap)
                        let ctrl = parse_compose(ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"dutmal" => {
                        // 덧말 (Ruby)
                        let ctrl = parse_dutmal(ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"equation" => {
                        // 수식 — 개체(ShapeObject)로 처리
                        let ctrl = parse_equation(ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"btn" => {
                        let ctrl = parse_form_object(FormType::PushButton, ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"checkBtn" => {
                        let ctrl = parse_form_object(FormType::CheckBox, ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"radioBtn" => {
                        let ctrl = parse_form_object(FormType::RadioButton, ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"comboBox" => {
                        let ctrl = parse_form_object(FormType::ComboBox, ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    b"edit" => {
                        let ctrl = parse_form_object(FormType::Edit, ce, reader)?;
                        text_parts.push("\u{0002}".to_string());
                        para.controls.push(ctrl);
                    }
                    _ => {
                        // 모델에 없는 run-level 확장은 원본 XML을 통째로 보존한다.
                        // 자식 안에 알려진 이름이 있더라도 부분 파싱하지 않아야 재저장 시
                        // 확장 요소의 경계·속성·엔터티가 사라지지 않는다.
                        let raw_xml = capture_raw_element(ce, reader, false)?;
                        let tag = local.to_vec();
                        skip_element(reader, &tag)?;
                        para.controls.push(opaque_control_from_raw(raw_xml));
                        text_parts.push("\u{0002}".to_string());
                    }
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"run" => {
                        for attr in ce.attributes().flatten() {
                            if attr.key.as_ref() == b"charPrIDRef" {
                                current_char_shape_id = parse_u32(&attr);
                            }
                        }
                        let utf16_pos = calc_utf16_len_from_parts(&text_parts);
                        char_shape_changes.push((utf16_pos, current_char_shape_id));
                    }
                    b"t" => {
                        // 빈 텍스트 노드는 문단 구조일 뿐 별도 컨트롤이 아니다.
                    }
                    b"lineBreak" | b"softHyphen" => {
                        text_parts.push("\n".to_string());
                    }
                    b"columnBreak" => {
                        text_parts.push("\n".to_string());
                    }
                    b"tab" => {
                        text_parts.push("\t".to_string());
                        // HWPX 인라인 탭 속성 파싱 → tab_extended에 저장
                        let mut ext = [0u16; 7];
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => ext[0] = parse_u16(&attr),
                                b"leader" => ext[1] = parse_u16(&attr),
                                b"type" => ext[2] = parse_u16(&attr),
                                _ => {}
                            }
                        }
                        para.tab_extended.push(ext);
                    }
                    b"lineseg" => {
                        // 단독 lineseg (linesegarray 밖에 나올 경우)
                        para.line_segs.push(parse_lineseg_element(ce));
                        para.line_segs_from_source = true;
                    }
                    _ => {
                        let raw_xml = capture_raw_element(ce, reader, true)?;
                        para.controls.push(opaque_control_from_raw(raw_xml));
                        text_parts.push("\u{0002}".to_string());
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"p" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("paragraph: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    if !open_fields.is_empty() {
        return Err(HwpxError::XmlError(
            "paragraph ended with an unclosed fieldBegin".to_string(),
        ));
    }

    // 텍스트 조립: 제어 문자(\u{0002}, \u{0003}, \u{0004})는 HWP와 동일하게 텍스트에서 제외
    // HWP에서 컨트롤 위치는 char_offsets의 갭으로 표현되므로 원본 순서를 유지해 계산한다.
    let mut visual_text = String::new();
    let mut char_offsets: Vec<u32> = Vec::new();
    let mut utf16_pos: u32 = 0;

    for part in &text_parts {
        match part.as_str() {
            "\u{0002}" | "\u{0003}" | "\u{0004}" => {
                utf16_pos += 8;
            }
            _ => {
                for c in part.chars() {
                    char_offsets.push(utf16_pos);
                    visual_text.push(c);
                    let width = if c == '\t' {
                        8
                    } else if (c as u32) > 0xFFFF {
                        2
                    } else {
                        1
                    };
                    utf16_pos += width;
                }
            }
        }
    }

    para.text = visual_text;
    para.char_offsets = char_offsets;
    para.char_count = utf16_pos + 1; // +1 for 끝 마커
    para.has_para_text = !para.text.is_empty() || !para.controls.is_empty();

    // char_shapes는 원본 문단 순서(text_parts)를 기준으로 계산한 위치를 그대로 사용한다.
    para.char_shapes = char_shape_changes
        .into_iter()
        .map(|(pos, id)| CharShapeRef {
            start_pos: pos,
            char_shape_id: id,
        })
        .collect();

    // 기본 line_seg (빈 문단이라도 최소 1개)
    if para.line_segs.is_empty() {
        para.line_segs.push(LineSeg {
            text_start: 0,
            tag: 0x00060000,
            ..Default::default()
        });
    }

    Ok((para, sec_def))
}

/// secPr의 자식 요소들 (pagePr, margin, colPr 등) 파싱
/// 반환: 파싱된 ColumnDef (없으면 None)
fn parse_sec_pr_children(
    reader: &mut Reader<&[u8]>,
    sec_def: &mut SectionDef,
) -> Result<Option<ColumnDef>, HwpxError> {
    let mut buf = Vec::new();
    let mut col_def: Option<ColumnDef> = None;
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let ename = e.name();
                let local = local_name(ename.as_ref());
                match local {
                    b"pagePr" => parse_page_pr(e, &mut sec_def.page_def),
                    b"margin" => parse_page_margin(e, &mut sec_def.page_def),
                    b"colPr" => {
                        col_def = Some(parse_col_pr(e));
                    }
                    b"startNum" => parse_start_num(e, sec_def),
                    b"visibility" => parse_visibility(e, sec_def),
                    _ => {}
                }
            }
            Ok(Event::Empty(ref e)) => {
                let ename = e.name();
                let local = local_name(ename.as_ref());
                match local {
                    b"pagePr" => parse_page_pr(e, &mut sec_def.page_def),
                    b"margin" => parse_page_margin(e, &mut sec_def.page_def),
                    b"colPr" => {
                        col_def = Some(parse_col_pr(e));
                    }
                    b"startNum" => parse_start_num(e, sec_def),
                    b"visibility" => parse_visibility(e, sec_def),
                    _ => {}
                }
            }
            Ok(Event::End(ref e)) => {
                let ename = e.name();
                if local_name(ename.as_ref()) == b"secPr" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("secPr: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(col_def)
}

/// <hp:startNum> 요소 파싱
fn parse_start_num(e: &quick_xml::events::BytesStart, sec_def: &mut SectionDef) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"pageStartsOn" => {
                sec_def.page_num_type = match attr_str(&attr).as_str() {
                    "ODD" => 1,
                    "EVEN" => 2,
                    _ => 0,
                };
                sec_def.flags = (sec_def.flags & !(0x03 << 20))
                    | (((sec_def.page_num_type as u32) & 0x03) << 20);
            }
            b"page" => sec_def.page_num = parse_u16(&attr),
            b"pic" => sec_def.picture_num = parse_u16(&attr),
            b"tbl" => sec_def.table_num = parse_u16(&attr),
            b"equation" => sec_def.equation_num = parse_u16(&attr),
            _ => {}
        }
    }
}

/// <hp:visibility> 요소 파싱
fn parse_visibility(e: &quick_xml::events::BytesStart, sec_def: &mut SectionDef) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"hideFirstHeader" => sec_def.hide_header = attr_str(&attr) == "1",
            b"hideFirstFooter" => sec_def.hide_footer = attr_str(&attr) == "1",
            b"hideFirstMasterPage" => sec_def.hide_master_page = attr_str(&attr) == "1",
            b"border" => {
                sec_def.hide_border = matches!(attr_str(&attr).as_str(), "HIDE_FIRST" | "HIDE_ALL")
            }
            b"fill" => {
                sec_def.hide_fill = matches!(attr_str(&attr).as_str(), "HIDE_FIRST" | "HIDE_ALL")
            }
            b"hideFirstEmptyLine" => sec_def.hide_empty_line = attr_str(&attr) == "1",
            _ => {}
        }
    }
    if sec_def.hide_header {
        sec_def.flags |= 0x0100;
    }
    if sec_def.hide_footer {
        sec_def.flags |= 0x0200;
    }
    if sec_def.hide_master_page {
        sec_def.flags |= 0x0004;
    }
    if sec_def.hide_border {
        sec_def.flags |= 0x0800;
    }
    if sec_def.hide_fill {
        sec_def.flags |= 0x1000;
    }
    if sec_def.hide_empty_line {
        sec_def.flags |= 0x0008_0000;
    }
}

/// <hp:colPr> 요소 파싱 → ColumnDef
fn parse_col_pr(e: &quick_xml::events::BytesStart) -> ColumnDef {
    let mut cd = ColumnDef::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"type" => {
                cd.column_type = match attr_str(&attr).as_str() {
                    "NEWSPAPER" => ColumnType::Normal,
                    "BalancedNewspaper" => ColumnType::Distribute,
                    "Parallel" => ColumnType::Parallel,
                    _ => ColumnType::Normal,
                };
            }
            b"layout" => {
                cd.direction = match attr_str(&attr).as_str() {
                    "RIGHT" => ColumnDirection::RightToLeft,
                    _ => ColumnDirection::LeftToRight,
                };
            }
            b"colCount" => cd.column_count = parse_u16(&attr),
            b"sameSz" => cd.same_width = parse_u8(&attr) != 0,
            b"sameGap" => cd.spacing = parse_i16(&attr),
            _ => {}
        }
    }
    cd
}

/// <hp:linesegarray> 내부의 <hp:lineseg> 요소들을 파싱한다.
fn parse_lineseg_array(reader: &mut Reader<&[u8]>, para: &mut Paragraph) -> Result<(), HwpxError> {
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Empty(ref e)) => {
                let ename = e.name();
                let local = local_name(ename.as_ref());
                if local == b"lineseg" {
                    para.line_segs.push(parse_lineseg_element(e));
                    para.line_segs_from_source = true;
                }
            }
            Ok(Event::End(ref e)) => {
                let ename = e.name();
                if local_name(ename.as_ref()) == b"linesegarray" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("linesegarray: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(())
}

/// 단일 <hp:lineseg> 요소의 속성을 LineSeg로 변환한다.
fn parse_lineseg_element(e: &quick_xml::events::BytesStart) -> LineSeg {
    let mut seg = LineSeg::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"textpos" => seg.text_start = parse_u32(&attr),
            b"vertpos" => seg.vertical_pos = parse_i32(&attr),
            b"vertsize" => seg.line_height = parse_i32(&attr),
            b"textheight" => seg.text_height = parse_i32(&attr),
            b"baseline" => seg.baseline_distance = parse_i32(&attr),
            b"spacing" => seg.line_spacing = parse_i32(&attr),
            b"horzpos" => seg.column_start = parse_i32(&attr),
            b"horzsize" => seg.segment_width = parse_i32(&attr),
            b"flags" => seg.tag = parse_u32(&attr),
            _ => {}
        }
    }
    seg
}

/// <hp:t> 텍스트 컨텐츠를 읽는다.
/// 탭 확장 데이터도 함께 반환 (HWPX 인라인 탭의 leader/type/width)
fn read_text_content(reader: &mut Reader<&[u8]>) -> Result<String, HwpxError> {
    let (text, _) = read_text_content_with_tabs(reader)?;
    Ok(text)
}

fn read_text_content_with_tabs(
    reader: &mut Reader<&[u8]>,
) -> Result<(String, Vec<[u16; 7]>), HwpxError> {
    let mut text = String::new();
    let mut tab_ext_buf: Vec<[u16; 7]> = Vec::new();
    let mut buf = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Text(ref t)) => {
                if let Ok(decoded) = t.decode() {
                    match unescape(&decoded) {
                        Ok(unescaped) => text.push_str(&unescaped),
                        Err(_) => text.push_str(&decoded),
                    }
                }
            }
            Ok(Event::GeneralRef(ref r)) => {
                if let Ok(Some(ch)) = r.resolve_char_ref() {
                    text.push(ch);
                } else if let Ok(name) = r.decode() {
                    match name.as_ref() {
                        "lt" => text.push('<'),
                        "gt" => text.push('>'),
                        "amp" => text.push('&'),
                        "quot" => text.push('"'),
                        "apos" => text.push('\''),
                        _ => {}
                    }
                }
            }
            Ok(Event::End(ref e)) => {
                let tn = e.name();
                if local_name(tn.as_ref()) == b"t" {
                    break;
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"lineBreak" | b"columnBreak" => text.push('\n'),
                    b"tab" => {
                        text.push('\t');
                        // HWPX 인라인 탭 속성 → tab_ext_buf에 임시 저장
                        let mut ext = [0u16; 7];
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => ext[0] = parse_u16(&attr),
                                b"leader" => ext[1] = parse_u16(&attr),
                                b"type" => ext[2] = parse_u16(&attr),
                                _ => {}
                            }
                        }
                        tab_ext_buf.push(ext);
                    }
                    b"nbSpace" => text.push('\u{00A0}'),
                    b"fwSpace" => text.push('\u{2007}'),
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("text: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    Ok((text, tab_ext_buf))
}

// ─── Table ───

fn parse_table(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Table, HwpxError> {
    let mut table = Table::default();

    // 표 기본 속성
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"rowCnt" => table.row_count = parse_u16(&attr),
            b"colCnt" => table.col_count = parse_u16(&attr),
            b"cellSpacing" => table.cell_spacing = parse_i16(&attr),
            b"borderFillIDRef" => table.border_fill_id = parse_u16(&attr),
            b"lock" => {
                let value = attr_str(&attr);
                table.locked = value == "1" || value.eq_ignore_ascii_case("true");
            }
            b"data-hwp-pretext-table-role" | b"tableRole" => {
                let value = attr_str(&attr);
                if !value.trim().is_empty() {
                    table.table_role = Some(value);
                }
            }
            b"pageBreak" => {
                let val = attr_str(&attr);
                table.page_break = match val.as_str() {
                    "CELL" | "CELL_BREAK" => TablePageBreak::CellBreak,
                    "TABLE" | "ROW" | "ROW_BREAK" => TablePageBreak::RowBreak,
                    _ => TablePageBreak::None,
                };
            }
            b"repeatHeader" => {
                table.repeat_header = attr_str(&attr) == "1";
            }
            b"textWrap" => {
                table.common.text_wrap = match attr_str(&attr).as_str() {
                    "TOP_AND_BOTTOM" => crate::model::shape::TextWrap::TopAndBottom,
                    "BEHIND_TEXT" => crate::model::shape::TextWrap::BehindText,
                    "IN_FRONT_OF_TEXT" => crate::model::shape::TextWrap::InFrontOfText,
                    _ => crate::model::shape::TextWrap::Square,
                };
            }
            _ => {}
        }
    }

    // 표 내용 파싱 (행/셀)
    let mut buf = Vec::new();
    let mut current_row: u16 = 0;
    let mut row_sizes: Vec<HwpUnit16> = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"tr" => {
                        // 새 행
                    }
                    b"tc" => {
                        // 셀 파싱
                        let cell = parse_table_cell(ce, reader, current_row)?;
                        table.cells.push(cell);
                    }
                    b"caption" => {
                        let caption = parse_table_caption(ce, reader)?;
                        table.caption = Some(caption);
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"sz" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => {
                                    table.common.width = parse_u32(&attr);
                                }
                                b"height" => {
                                    table.common.height = parse_u32(&attr);
                                }
                                _ => {}
                            }
                        }
                    }
                    b"pos" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"treatAsChar" => {
                                    table.common.treat_as_char =
                                        attr_str(&attr) == "1" || attr_str(&attr) == "true";
                                }
                                b"vertRelTo" => {
                                    table.common.vert_rel_to = match attr_str(&attr).as_str() {
                                        "PAPER" => crate::model::shape::VertRelTo::Paper,
                                        "PAGE" => crate::model::shape::VertRelTo::Page,
                                        _ => crate::model::shape::VertRelTo::Para,
                                    };
                                }
                                b"horzRelTo" => {
                                    table.common.horz_rel_to = match attr_str(&attr).as_str() {
                                        "PAPER" => crate::model::shape::HorzRelTo::Paper,
                                        "PAGE" => crate::model::shape::HorzRelTo::Page,
                                        "COLUMN" => crate::model::shape::HorzRelTo::Column,
                                        _ => crate::model::shape::HorzRelTo::Para,
                                    };
                                }
                                b"vertAlign" => {
                                    table.common.vert_align = match attr_str(&attr).as_str() {
                                        "TOP" => crate::model::shape::VertAlign::Top,
                                        "CENTER" => crate::model::shape::VertAlign::Center,
                                        "BOTTOM" => crate::model::shape::VertAlign::Bottom,
                                        "INSIDE" => crate::model::shape::VertAlign::Inside,
                                        "OUTSIDE" => crate::model::shape::VertAlign::Outside,
                                        _ => crate::model::shape::VertAlign::Top,
                                    };
                                }
                                b"horzAlign" => {
                                    table.common.horz_align = match attr_str(&attr).as_str() {
                                        "LEFT" => crate::model::shape::HorzAlign::Left,
                                        "CENTER" => crate::model::shape::HorzAlign::Center,
                                        "RIGHT" => crate::model::shape::HorzAlign::Right,
                                        "INSIDE" => crate::model::shape::HorzAlign::Inside,
                                        "OUTSIDE" => crate::model::shape::HorzAlign::Outside,
                                        _ => crate::model::shape::HorzAlign::Left,
                                    };
                                }
                                b"vertOffset" => {
                                    table.common.vertical_offset = parse_i32(&attr) as u32;
                                }
                                b"horzOffset" => {
                                    table.common.horizontal_offset = parse_i32(&attr) as u32;
                                }
                                _ => {}
                            }
                        }
                    }
                    b"outMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => table.outer_margin_left = parse_i16(&attr),
                                b"right" => table.outer_margin_right = parse_i16(&attr),
                                b"top" => table.outer_margin_top = parse_i16(&attr),
                                b"bottom" => table.outer_margin_bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"inMargin" => {
                        // 표 안쪽 여백 → table.padding
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => table.padding.left = parse_i16(&attr),
                                b"right" => table.padding.right = parse_i16(&attr),
                                b"top" => table.padding.top = parse_i16(&attr),
                                b"bottom" => table.padding.bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"cellzone" => {
                        let mut zone = crate::model::table::TableZone::default();
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"startColAddr" => zone.start_col = parse_u16(&attr),
                                b"startRowAddr" => zone.start_row = parse_u16(&attr),
                                b"endColAddr" => zone.end_col = parse_u16(&attr),
                                b"endRowAddr" => zone.end_row = parse_u16(&attr),
                                b"borderFillIDRef" => zone.border_fill_id = parse_u16(&attr),
                                _ => {}
                            }
                        }
                        table.zones.push(zone);
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                let local = local_name(eename.as_ref());
                match local {
                    b"tr" => current_row += 1,
                    b"tbl" => break,
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("table: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    // row_sizes 설정 (행별 셀 높이의 최대값)
    for r in 0..table.row_count {
        let max_h = table
            .cells
            .iter()
            .filter(|c| c.row == r && c.row_span == 1)
            .map(|c| c.height as i16)
            .max()
            .unwrap_or(0);
        row_sizes.push(max_h);
    }
    table.row_sizes = row_sizes;

    table.rebuild_grid();
    Ok(table)
}

/// 표 캡션 파싱
fn parse_table_caption(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<crate::model::shape::Caption, HwpxError> {
    use crate::model::shape::{Caption, CaptionDirection};

    let mut caption = Caption::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"side" => {
                caption.direction = match attr_str(&attr).as_str() {
                    "LEFT" => CaptionDirection::Left,
                    "RIGHT" => CaptionDirection::Right,
                    "TOP" => CaptionDirection::Top,
                    "BOTTOM" => CaptionDirection::Bottom,
                    _ => CaptionDirection::Bottom,
                };
            }
            b"gap" => caption.spacing = parse_i16(&attr),
            b"width" => caption.width = parse_i32(&attr) as u32,
            b"lastWidth" => caption.max_width = parse_i32(&attr) as u32,
            b"fullSz" => caption.include_margin = attr_str(&attr) == "1",
            _ => {}
        }
    }

    // subList 내 문단 파싱
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"p" {
                    let (para, _) = parse_paragraph(ce, reader)?;
                    caption.paragraphs.push(para);
                }
            }
            Ok(Event::End(ref end)) => {
                if local_name(end.name().as_ref()) == b"caption" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("caption: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(caption)
}

fn parse_table_cell(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    current_row: u16,
) -> Result<Cell, HwpxError> {
    let mut cell = Cell::default();
    cell.row = current_row;
    cell.col_span = 1;
    cell.row_span = 1;

    // <hp:tc> 요소 자체의 속성 파싱
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"borderFillIDRef" => cell.border_fill_id = parse_u16(&attr),
            b"header" => cell.is_header = attr_str(&attr) == "1",
            b"name" => {
                let value = attr_str(&attr);
                if !value.is_empty() {
                    cell.field_name = Some(value);
                }
            }
            b"hasMargin" => {
                let value = attr_str(&attr);
                cell.apply_inner_margin = value == "1" || value.eq_ignore_ascii_case("true");
            }
            b"protect" => cell.protected = parse_bool(&attr),
            b"editable" => cell.editable = parse_bool(&attr),
            _ => {}
        }
    }

    // 셀 자식 요소 파싱
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"cellAddr" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"colAddr" => {
                                    cell.col = parse_u16(&attr);
                                }
                                b"rowAddr" => cell.row = parse_u16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"cellSpan" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"colSpan" => cell.col_span = parse_u16(&attr).max(1),
                                b"rowSpan" => cell.row_span = parse_u16(&attr).max(1),
                                _ => {}
                            }
                        }
                    }
                    b"cellSz" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => cell.width = parse_u32(&attr),
                                b"height" => cell.height = parse_u32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"cellMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => cell.padding.left = parse_i16(&attr),
                                b"right" => cell.padding.right = parse_i16(&attr),
                                b"top" => cell.padding.top = parse_i16(&attr),
                                b"bottom" => cell.padding.bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"tcPr" => {
                        // 셀 속성 (legacy format)
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"borderFillIDRef" => cell.border_fill_id = parse_u16(&attr),
                                b"textDirection" => {
                                    let val = attr_str(&attr);
                                    cell.text_direction = if val == "VERTICAL" { 1 } else { 0 };
                                }
                                b"vAlign" => {
                                    cell.vertical_align = match attr_str(&attr).as_str() {
                                        "CENTER" => VerticalAlign::Center,
                                        "BOTTOM" => VerticalAlign::Bottom,
                                        _ => VerticalAlign::Top,
                                    };
                                }
                                _ => {}
                            }
                        }
                    }
                    b"subList" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"textDirection" => {
                                    cell.text_direction =
                                        if attr_str(&attr) == "VERTICAL" { 1 } else { 0 };
                                }
                                b"vertAlign" => {
                                    cell.vertical_align = match attr_str(&attr).as_str() {
                                        "CENTER" => VerticalAlign::Center,
                                        "BOTTOM" => VerticalAlign::Bottom,
                                        _ => VerticalAlign::Top,
                                    };
                                }
                                _ => {}
                            }
                        }
                    }
                    b"cellPr" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"borderFillIDRef" => cell.border_fill_id = parse_u16(&attr),
                                b"textDirection" => {
                                    let val = attr_str(&attr);
                                    cell.text_direction = if val == "VERTICAL" { 1 } else { 0 };
                                }
                                b"vAlign" => {
                                    cell.vertical_align = match attr_str(&attr).as_str() {
                                        "CENTER" => VerticalAlign::Center,
                                        "BOTTOM" => VerticalAlign::Bottom,
                                        _ => VerticalAlign::Top,
                                    };
                                }
                                _ => {}
                            }
                        }
                    }
                    b"p" => {
                        // 셀 내 문단 (secDef는 무시)
                        let (para, _) = parse_paragraph(ce, reader)?;
                        cell.paragraphs.push(para);
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"cellAddr" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"colAddr" => {
                                    cell.col = parse_u16(&attr);
                                }
                                b"rowAddr" => cell.row = parse_u16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"cellSpan" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"colSpan" => cell.col_span = parse_u16(&attr).max(1),
                                b"rowSpan" => cell.row_span = parse_u16(&attr).max(1),
                                _ => {}
                            }
                        }
                    }
                    b"cellSz" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => cell.width = parse_u32(&attr),
                                b"height" => cell.height = parse_u32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"cellMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => cell.padding.left = parse_i16(&attr),
                                b"right" => cell.padding.right = parse_i16(&attr),
                                b"top" => cell.padding.top = parse_i16(&attr),
                                b"bottom" => cell.padding.bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"tc" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("tc: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    // 셀에 문단이 없으면 빈 문단 추가
    if cell.paragraphs.is_empty() {
        cell.paragraphs.push(Paragraph::new_empty());
    }

    Ok(cell)
}

// ─── Picture ───

fn parse_picture(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let raw_xml = capture_raw_element(e, reader, false)?;
    let mut img_attr = ImageAttr::default();
    let mut common = CommonObjAttr::default();
    let mut shape_attr = ShapeComponentAttr::default();
    let mut crop = CropInfo::default();
    let mut padding = crate::model::Padding::default();

    // <hp:pic> 요소 자체의 속성 파싱
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"zOrder" => common.z_order = parse_i32(&attr),
            b"textWrap" => {
                common.text_wrap = match attr_str(&attr).as_str() {
                    "SQUARE" => TextWrap::Square,
                    "TIGHT" => TextWrap::Tight,
                    "THROUGH" => TextWrap::Through,
                    "TOP_AND_BOTTOM" => TextWrap::TopAndBottom,
                    "BEHIND_TEXT" => TextWrap::BehindText,
                    "IN_FRONT_OF_TEXT" => TextWrap::InFrontOfText,
                    _ => TextWrap::Square,
                };
            }
            b"instid" => common.instance_id = parse_u32(&attr),
            b"groupLevel" => shape_attr.group_level = attr_str(&attr).parse().unwrap_or(0),
            _ => {}
        }
    }

    // 이미지 속성 읽기
    let mut has_pos = false; // <pos> 파싱 여부 — <offset>이 덮어쓰지 않도록 방지
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"sz" => {
                        // 최종 표시 크기 (최우선)
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => {
                                    let v = parse_u32(&attr);
                                    if v > 0 {
                                        common.width = v;
                                    }
                                }
                                b"height" => {
                                    let v = parse_u32(&attr);
                                    if v > 0 {
                                        common.height = v;
                                    }
                                }
                                _ => {}
                            }
                        }
                    }
                    b"curSz" => {
                        // 현재 크기 → common + shape_attr.current_width/height
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => {
                                    let v = parse_u32(&attr);
                                    shape_attr.current_width = v;
                                    if v > 0 {
                                        common.width = v;
                                    }
                                }
                                b"height" => {
                                    let v = parse_u32(&attr);
                                    shape_attr.current_height = v;
                                    if v > 0 {
                                        common.height = v;
                                    }
                                }
                                _ => {}
                            }
                        }
                    }
                    b"orgSz" => {
                        // 원본 크기 → shape_attr.original_width/height (렌더러 이미지 Fill 크기에 사용)
                        // curSz/sz가 없을 때 common.width/height 폴백으로도 사용
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => {
                                    let v = parse_u32(&attr);
                                    shape_attr.original_width = v;
                                    if common.width == 0 {
                                        common.width = v;
                                    }
                                }
                                b"height" => {
                                    let v = parse_u32(&attr);
                                    shape_attr.original_height = v;
                                    if common.height == 0 {
                                        common.height = v;
                                    }
                                }
                                _ => {}
                            }
                        }
                    }
                    b"pos" => {
                        has_pos = true;
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"treatAsChar" => {
                                    common.treat_as_char =
                                        attr_str(&attr) == "1" || attr_str(&attr) == "true";
                                }
                                b"vertRelTo" => {
                                    common.vert_rel_to = match attr_str(&attr).as_str() {
                                        "PAPER" => VertRelTo::Paper,
                                        "PAGE" => VertRelTo::Page,
                                        "PARA" => VertRelTo::Para,
                                        _ => VertRelTo::Para,
                                    };
                                }
                                b"horzRelTo" => {
                                    common.horz_rel_to = match attr_str(&attr).as_str() {
                                        "PAPER" => HorzRelTo::Paper,
                                        "PAGE" => HorzRelTo::Page,
                                        "COLUMN" => HorzRelTo::Column,
                                        "PARA" => HorzRelTo::Para,
                                        _ => HorzRelTo::Para,
                                    };
                                }
                                b"vertAlign" => {
                                    common.vert_align = match attr_str(&attr).as_str() {
                                        "TOP" => VertAlign::Top,
                                        "CENTER" => VertAlign::Center,
                                        "BOTTOM" => VertAlign::Bottom,
                                        "INSIDE" => VertAlign::Inside,
                                        "OUTSIDE" => VertAlign::Outside,
                                        _ => VertAlign::Top,
                                    };
                                }
                                b"horzAlign" => {
                                    common.horz_align = match attr_str(&attr).as_str() {
                                        "LEFT" => HorzAlign::Left,
                                        "CENTER" => HorzAlign::Center,
                                        "RIGHT" => HorzAlign::Right,
                                        "INSIDE" => HorzAlign::Inside,
                                        "OUTSIDE" => HorzAlign::Outside,
                                        _ => HorzAlign::Left,
                                    };
                                }
                                b"vertOffset" => common.vertical_offset = parse_i32(&attr) as u32,
                                b"horzOffset" => common.horizontal_offset = parse_i32(&attr) as u32,
                                _ => {}
                            }
                        }
                    }
                    b"outMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => common.margin.left = parse_i16(&attr),
                                b"right" => common.margin.right = parse_i16(&attr),
                                b"top" => common.margin.top = parse_i16(&attr),
                                b"bottom" => common.margin.bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"inMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => padding.left = parse_i16(&attr),
                                b"right" => padding.right = parse_i16(&attr),
                                b"top" => padding.top = parse_i16(&attr),
                                b"bottom" => padding.bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"imgClip" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => crop.left = parse_i32(&attr),
                                b"right" => crop.right = parse_i32(&attr),
                                b"top" => crop.top = parse_i32(&attr),
                                b"bottom" => crop.bottom = parse_i32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"img" | b"image" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"binaryItemIDRef" => {
                                    // "image1" → BinData ID 1
                                    let val = attr_str(&attr);
                                    let num: String =
                                        val.chars().filter(|c| c.is_ascii_digit()).collect();
                                    img_attr.bin_data_id = num.parse().unwrap_or(0);
                                }
                                b"bright" => img_attr.brightness = parse_i8(&attr),
                                b"contrast" => img_attr.contrast = parse_i8(&attr),
                                b"effect" => {
                                    img_attr.effect = match attr_str(&attr).as_str() {
                                        "REAL_PIC" => ImageEffect::RealPic,
                                        "GRAY_SCALE" => ImageEffect::GrayScale,
                                        "BLACK_WHITE" => ImageEffect::BlackWhite,
                                        _ => ImageEffect::RealPic,
                                    };
                                }
                                _ => {}
                            }
                        }
                    }
                    b"offset" => {
                        // <offset>은 개체 내부의 shape-transform 오프셋이다.
                        // shape_attr.offset_x/offset_y에 항상 저장 (그룹 내부 좌표용).
                        // <pos>가 이미 파싱된 경우 페이지 레벨 좌표(vertOffset/horzOffset)는
                        // 덮어쓰지 않는다. <pos>가 없는 경우에만 폴백으로 적용한다.
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"x" => {
                                    let v = parse_u32(&attr);
                                    shape_attr.offset_x = v as i32;
                                    if !has_pos {
                                        common.horizontal_offset = v;
                                    }
                                }
                                b"y" => {
                                    let v = parse_u32(&attr);
                                    shape_attr.offset_y = v as i32;
                                    if !has_pos {
                                        common.vertical_offset = v;
                                    }
                                }
                                _ => {}
                            }
                        }
                    }
                    b"renderingInfo" => {
                        // 그룹 내 자식의 아핀 변환 행렬 파싱
                        parse_rendering_info(reader, &mut shape_attr)?;
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"pic" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("pic: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    let mut pic = crate::model::image::Picture::default();
    pic.image_attr = img_attr;
    pic.common = common;
    pic.shape_attr = shape_attr;
    pic.crop = crop;
    pic.padding = padding;

    let mut control = Control::Picture(Box::new(pic));
    attach_picture_raw(&mut control, raw_xml)?;
    Ok(control)
}

// ─── 그리기 객체 공통 속성 파싱 ───

/// `<hp:pic>`, `<hp:rect>`, `<hp:container>` 등 개체의 공통 속성을 요소 속성에서 파싱한다.
fn parse_object_element_attrs(
    e: &quick_xml::events::BytesStart,
    common: &mut CommonObjAttr,
    shape_attr: &mut ShapeComponentAttr,
) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"zOrder" => common.z_order = parse_i32(&attr),
            b"textWrap" => {
                common.text_wrap = match attr_str(&attr).as_str() {
                    "SQUARE" => TextWrap::Square,
                    "TIGHT" => TextWrap::Tight,
                    "THROUGH" => TextWrap::Through,
                    "TOP_AND_BOTTOM" => TextWrap::TopAndBottom,
                    "BEHIND_TEXT" => TextWrap::BehindText,
                    "IN_FRONT_OF_TEXT" => TextWrap::InFrontOfText,
                    _ => TextWrap::Square,
                };
            }
            b"instid" => common.instance_id = parse_u32(&attr),
            b"groupLevel" => shape_attr.group_level = attr_str(&attr).parse().unwrap_or(0),
            _ => {}
        }
    }
}

/// 개체 자식 요소에서 공통 레이아웃 속성(pos, sz, curSz, orgSz, offset, outMargin)을 파싱한다.
fn parse_object_layout_child(
    local: &[u8],
    ce: &quick_xml::events::BytesStart,
    common: &mut CommonObjAttr,
    shape_attr: &mut ShapeComponentAttr,
    has_pos: &mut bool,
) {
    match local {
        b"sz" => {
            for attr in ce.attributes().flatten() {
                match attr.key.as_ref() {
                    b"width" => {
                        let v = parse_u32(&attr);
                        if v > 0 {
                            common.width = v;
                        }
                    }
                    b"height" => {
                        let v = parse_u32(&attr);
                        if v > 0 {
                            common.height = v;
                        }
                    }
                    _ => {}
                }
            }
        }
        b"curSz" => {
            for attr in ce.attributes().flatten() {
                match attr.key.as_ref() {
                    b"width" => {
                        let v = parse_u32(&attr);
                        shape_attr.current_width = v;
                        if v > 0 {
                            common.width = v;
                        }
                    }
                    b"height" => {
                        let v = parse_u32(&attr);
                        shape_attr.current_height = v;
                        if v > 0 {
                            common.height = v;
                        }
                    }
                    _ => {}
                }
            }
        }
        b"orgSz" => {
            for attr in ce.attributes().flatten() {
                match attr.key.as_ref() {
                    b"width" => {
                        let v = parse_u32(&attr);
                        shape_attr.original_width = v;
                        if common.width == 0 {
                            common.width = v;
                        }
                    }
                    b"height" => {
                        let v = parse_u32(&attr);
                        shape_attr.original_height = v;
                        if common.height == 0 {
                            common.height = v;
                        }
                    }
                    _ => {}
                }
            }
        }
        b"pos" => {
            *has_pos = true;
            for attr in ce.attributes().flatten() {
                match attr.key.as_ref() {
                    b"treatAsChar" => {
                        common.treat_as_char = attr_str(&attr) == "1" || attr_str(&attr) == "true";
                    }
                    b"vertRelTo" => {
                        common.vert_rel_to = match attr_str(&attr).as_str() {
                            "PAPER" => VertRelTo::Paper,
                            "PAGE" => VertRelTo::Page,
                            "PARA" => VertRelTo::Para,
                            _ => VertRelTo::Para,
                        };
                    }
                    b"horzRelTo" => {
                        common.horz_rel_to = match attr_str(&attr).as_str() {
                            "PAPER" => HorzRelTo::Paper,
                            "PAGE" => HorzRelTo::Page,
                            "COLUMN" => HorzRelTo::Column,
                            "PARA" => HorzRelTo::Para,
                            _ => HorzRelTo::Para,
                        };
                    }
                    b"vertAlign" => {
                        common.vert_align = match attr_str(&attr).as_str() {
                            "TOP" => VertAlign::Top,
                            "CENTER" => VertAlign::Center,
                            "BOTTOM" => VertAlign::Bottom,
                            "INSIDE" => VertAlign::Inside,
                            "OUTSIDE" => VertAlign::Outside,
                            _ => VertAlign::Top,
                        };
                    }
                    b"horzAlign" => {
                        common.horz_align = match attr_str(&attr).as_str() {
                            "LEFT" => HorzAlign::Left,
                            "CENTER" => HorzAlign::Center,
                            "RIGHT" => HorzAlign::Right,
                            "INSIDE" => HorzAlign::Inside,
                            "OUTSIDE" => HorzAlign::Outside,
                            _ => HorzAlign::Left,
                        };
                    }
                    b"vertOffset" => common.vertical_offset = parse_i32(&attr) as u32,
                    b"horzOffset" => common.horizontal_offset = parse_i32(&attr) as u32,
                    _ => {}
                }
            }
        }
        b"offset" => {
            for attr in ce.attributes().flatten() {
                match attr.key.as_ref() {
                    b"x" => {
                        let v = parse_u32(&attr);
                        shape_attr.offset_x = v as i32;
                        if !*has_pos {
                            common.horizontal_offset = v;
                        }
                    }
                    b"y" => {
                        let v = parse_u32(&attr);
                        shape_attr.offset_y = v as i32;
                        if !*has_pos {
                            common.vertical_offset = v;
                        }
                    }
                    _ => {}
                }
            }
        }
        b"outMargin" => {
            for attr in ce.attributes().flatten() {
                match attr.key.as_ref() {
                    b"left" => common.margin.left = parse_i16(&attr),
                    b"right" => common.margin.right = parse_i16(&attr),
                    b"top" => common.margin.top = parse_i16(&attr),
                    b"bottom" => common.margin.bottom = parse_i16(&attr),
                    _ => {}
                }
            }
        }
        _ => {}
    }
}

/// `<hp:renderingInfo>` 파싱: 아핀 변환 행렬 합성 → shape_attr.render_*
///
/// HWPX 구조:
/// ```xml
/// <hp:renderingInfo>
///   <hp:transMatrix e1 e2 e3 e4 e5 e6/>   ← 이동
///   <hp:scaMatrix e1 e2 e3 e4 e5 e6/>     ← 스케일
///   <hp:rotMatrix e1 e2 e3 e4 e5 e6/>     ← 회전
///   ... (sca/rot 쌍이 추가될 수 있음)
/// </hp:renderingInfo>
/// ```
///
/// 행렬 [a, b, tx, c, d, ty] → (x',y') = (a*x+b*y+tx, c*x+d*y+ty)
/// 합성 순서: HWP 바이너리와 동일하게 trans × rot × sca
fn parse_rendering_info(
    reader: &mut Reader<&[u8]>,
    shape_attr: &mut ShapeComponentAttr,
) -> Result<(), HwpxError> {
    // 행렬 값 파싱 헬퍼
    fn read_matrix(ce: &quick_xml::events::BytesStart) -> [f64; 6] {
        let mut m = [0.0f64; 6];
        for attr in ce.attributes().flatten() {
            let val: f64 = attr_str(&attr).parse().unwrap_or(0.0);
            match attr.key.as_ref() {
                b"e1" => m[0] = val,
                b"e2" => m[1] = val,
                b"e3" => m[2] = val,
                b"e4" => m[3] = val,
                b"e5" => m[4] = val,
                b"e6" => m[5] = val,
                _ => {}
            }
        }
        m
    }
    // 아핀 행렬 합성: result = A × B
    fn compose(a: &[f64; 6], b: &[f64; 6]) -> [f64; 6] {
        [
            a[0] * b[0] + a[1] * b[3],        // a
            a[0] * b[1] + a[1] * b[4],        // b
            a[0] * b[2] + a[1] * b[5] + a[2], // tx
            a[3] * b[0] + a[4] * b[3],        // c
            a[3] * b[1] + a[4] * b[4],        // d
            a[3] * b[2] + a[4] * b[5] + a[5], // ty
        ]
    }

    let mut buf = Vec::new();
    let mut trans = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]; // identity
    let mut sca_rot_pairs: Vec<([f64; 6], [f64; 6])> = Vec::new();
    let mut pending_sca: Option<[f64; 6]> = None;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"transMatrix" => trans = read_matrix(ce),
                    b"scaMatrix" => {
                        pending_sca = Some(read_matrix(ce));
                    }
                    b"rotMatrix" => {
                        let rot = read_matrix(ce);
                        let sca = pending_sca.take().unwrap_or([1.0, 0.0, 0.0, 0.0, 1.0, 0.0]);
                        sca_rot_pairs.push((sca, rot));
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                if local_name(ee.name().as_ref()) == b"renderingInfo" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("renderingInfo: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    // sca만 있고 rot이 없는 경우 처리
    if let Some(sca) = pending_sca {
        sca_rot_pairs.push((sca, [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]));
    }

    // HWP 바이너리와 동일한 합성: result = trans, 그 후 각 쌍마다 result = result × rot × sca
    let mut result = trans;
    for (sca, rot) in &sca_rot_pairs {
        result = compose(&result, rot);
        result = compose(&result, sca);
    }

    shape_attr.render_sx = result[0]; // a
    shape_attr.render_b = result[1]; // b (회전/전단)
    shape_attr.render_tx = result[2]; // tx
    shape_attr.render_c = result[3]; // c (회전/전단)
    shape_attr.render_sy = result[4]; // d
    shape_attr.render_ty = result[5]; // ty

    Ok(())
}

/// `<hp:lineShape>` 요소에서 ShapeBorderLine을 파싱한다.
fn parse_line_shape_attr(e: &quick_xml::events::BytesStart) -> ShapeBorderLine {
    let mut bl = ShapeBorderLine::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"color" => {
                let s = attr_str(&attr);
                if let Some(hex) = s.strip_prefix('#') {
                    bl.color = u32::from_str_radix(hex, 16).unwrap_or(0);
                }
            }
            b"width" => bl.width = parse_i32(&attr),
            b"style" => {
                // 선 스타일 → attr 비트 플래그 (하위 바이트)
                let style_val: u8 = match attr_str(&attr).as_str() {
                    "NONE" => 0,
                    "SOLID" => 1,
                    "DASH" => 2,
                    "DOT" => 3,
                    "DASH_DOT" => 4,
                    "DASH_DOT_DOT" => 5,
                    "LONG_DASH" => 6,
                    "CIRCLE" => 7,
                    "DOUBLE_SLIM" => 8,
                    "SLIM_THICK" => 9,
                    "THICK_SLIM" => 10,
                    "SLIM_THICK_SLIM" => 11,
                    _ => 1,
                };
                bl.attr = (bl.attr & !0xFF) | style_val as u32;
            }
            b"outlineStyle" => {
                bl.outline_style = match attr_str(&attr).as_str() {
                    "NORMAL" => 0,
                    "OUTER" => 1,
                    "INNER" => 2,
                    _ => 0,
                };
            }
            _ => {}
        }
    }
    bl
}

/// shape 내부의 `<hp:fillBrush>` 자식 요소를 파싱하여 Fill을 반환한다.
fn parse_shape_fill_brush(reader: &mut Reader<&[u8]>) -> Result<Fill, HwpxError> {
    use crate::model::style::{FillType, GradientFill, ImageFill, ImageFillMode, SolidFill};
    let mut fill = Fill::default();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Empty(ref ce)) | Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"winBrush" => {
                        fill.fill_type = FillType::Solid;
                        let mut solid = SolidFill::default();
                        solid.pattern_type = -1;
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"faceColor" => solid.background_color = parse_color(&attr),
                                b"hatchColor" => solid.pattern_color = parse_color(&attr),
                                b"alpha" => {
                                    let val = attr_str(&attr);
                                    if let Ok(f) = val.parse::<f64>() {
                                        fill.alpha = (f.clamp(0.0, 1.0) * 255.0) as u8;
                                    }
                                }
                                _ => {}
                            }
                        }
                        fill.solid = Some(solid);
                    }
                    b"gradation" => {
                        fill.fill_type = FillType::Gradient;
                        let mut grad = GradientFill::default();
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"type" => grad.gradient_type = parse_i16(&attr),
                                b"angle" => grad.angle = parse_i16(&attr),
                                b"centerX" => grad.center_x = parse_i16(&attr),
                                b"centerY" => grad.center_y = parse_i16(&attr),
                                _ => {}
                            }
                        }
                        fill.gradient = Some(grad);
                    }
                    b"imgBrush" => {
                        fill.fill_type = FillType::Image;
                        let mut img = ImageFill::default();
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"mode" => {
                                    img.fill_mode = match attr_str(&attr).as_str() {
                                        "TILE" | "TILE_ALL" => ImageFillMode::TileAll,
                                        "FIT" | "FIT_TO_SIZE" | "STRETCH" | "TOTAL" => {
                                            ImageFillMode::FitToSize
                                        }
                                        "CENTER" => ImageFillMode::Center,
                                        _ => ImageFillMode::TileAll,
                                    };
                                }
                                _ => {}
                            }
                        }
                        fill.image = Some(img);
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                if local_name(ee.name().as_ref()) == b"fillBrush" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("fillBrush: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(fill)
}

/// `<hp:drawText>` 내부의 `<hp:subList>` → `<hp:p>` 문단을 파싱한다.
fn parse_draw_text(reader: &mut Reader<&[u8]>, text_box: &mut TextBox) -> Result<(), HwpxError> {
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"subList" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"vertAlign" => {
                                    text_box.vertical_align = match attr_str(&attr).as_str() {
                                        "CENTER" => VerticalAlign::Center,
                                        "BOTTOM" => VerticalAlign::Bottom,
                                        _ => VerticalAlign::Top,
                                    };
                                }
                                _ => {}
                            }
                        }
                    }
                    b"p" => {
                        // subList 내 p를 독립 파싱
                        let (para, _) = parse_paragraph(ce, reader)?;
                        text_box.paragraphs.push(para);
                    }
                    b"textMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => text_box.margin_left = parse_i16(&attr),
                                b"right" => text_box.margin_right = parse_i16(&attr),
                                b"top" => text_box.margin_top = parse_i16(&attr),
                                b"bottom" => text_box.margin_bottom = parse_i16(&attr),
                                _ => {}
                            }
                        }
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"drawText" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("drawText: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(())
}

// ─── 그리기 객체 파싱 (rect, ellipse, line, arc, polygon, curve) ───

/// `<hp:rect>`, `<hp:ellipse>` 등 그리기 객체를 파싱하여 `Control::Shape`를 반환한다.
fn parse_shape_object(
    shape_type: &[u8],
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let raw_xml = capture_raw_element(e, reader, false)?;
    let mut common = CommonObjAttr::default();
    let mut shape_attr = ShapeComponentAttr::default();
    let mut border_line = ShapeBorderLine::default();
    let mut fill = Fill::default();
    let mut text_box: Option<TextBox> = None;
    let mut has_pos = false;
    let mut x_coords = [0i32; 4];
    let mut y_coords = [0i32; 4];

    parse_object_element_attrs(e, &mut common, &mut shape_attr);

    let tag_name = String::from_utf8_lossy(shape_type).to_string();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"sz" | b"curSz" | b"orgSz" | b"pos" | b"offset" | b"outMargin" => {
                        parse_object_layout_child(
                            local,
                            ce,
                            &mut common,
                            &mut shape_attr,
                            &mut has_pos,
                        );
                    }
                    b"lineShape" => {
                        border_line = parse_line_shape_attr(ce);
                    }
                    b"drawText" => {
                        let mut tb = TextBox::default();
                        tb.max_width = common.width;
                        parse_draw_text(reader, &mut tb)?;
                        text_box = Some(tb);
                    }
                    b"pt0" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"x" => x_coords[0] = parse_i32(&attr),
                                b"y" => y_coords[0] = parse_i32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"pt1" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"x" => x_coords[1] = parse_i32(&attr),
                                b"y" => y_coords[1] = parse_i32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"pt2" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"x" => x_coords[2] = parse_i32(&attr),
                                b"y" => y_coords[2] = parse_i32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"pt3" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"x" => x_coords[3] = parse_i32(&attr),
                                b"y" => y_coords[3] = parse_i32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"renderingInfo" => {
                        parse_rendering_info(reader, &mut shape_attr)?;
                    }
                    b"fillBrush" => {
                        fill = parse_shape_fill_brush(reader)?;
                    }
                    b"shadow" => {
                        // shadow는 무시 (Start 이벤트인 경우 내부 소비)
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == shape_type {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("{}: {}", tag_name, e))),
            _ => {}
        }
        buf.clear();
    }

    // curSz width=0이면 orgSz 또는 sz에서 폴백
    if shape_attr.current_width == 0 && shape_attr.original_width > 0 {
        shape_attr.current_width = shape_attr.original_width;
        if common.width == 0 {
            common.width = shape_attr.original_width;
        }
    }

    let drawing = DrawingObjAttr {
        shape_attr,
        border_line,
        fill,
        text_box,
        ..Default::default()
    };

    let shape = match shape_type {
        b"rect" => ShapeObject::Rectangle(RectangleShape {
            common,
            drawing,
            round_rate: 0,
            x_coords,
            y_coords,
        }),
        b"ellipse" => ShapeObject::Ellipse(EllipseShape {
            common,
            drawing,
            ..Default::default()
        }),
        b"line" => ShapeObject::Line(LineShape {
            common,
            drawing,
            ..Default::default()
        }),
        b"arc" => ShapeObject::Arc(ArcShape {
            common,
            drawing,
            ..Default::default()
        }),
        b"polygon" => ShapeObject::Polygon(PolygonShape {
            common,
            drawing,
            ..Default::default()
        }),
        b"curve" => ShapeObject::Curve(CurveShape {
            common,
            drawing,
            ..Default::default()
        }),
        _ => ShapeObject::Rectangle(RectangleShape {
            common,
            drawing,
            round_rate: 0,
            x_coords,
            y_coords,
        }),
    };

    let mut control = Control::Shape(Box::new(shape));
    attach_shape_raw(&mut control, raw_xml)?;
    Ok(control)
}

// ─── 묶음(그룹) 객체 파싱 ───

/// `<hp:container>` 요소를 파싱하여 `Control::Shape(GroupShape)`를 반환한다.
fn parse_container(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let raw_xml = capture_raw_element(e, reader, false)?;
    let mut common = CommonObjAttr::default();
    let mut shape_attr = ShapeComponentAttr::default();
    let mut has_pos = false;
    let mut children = Vec::new();

    parse_object_element_attrs(e, &mut common, &mut shape_attr);

    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"sz" | b"curSz" | b"orgSz" | b"pos" | b"offset" | b"outMargin" => {
                        parse_object_layout_child(
                            local,
                            ce,
                            &mut common,
                            &mut shape_attr,
                            &mut has_pos,
                        );
                    }
                    b"pic" => {
                        // 자식 그림 객체
                        let child = parse_picture(ce, reader)?;
                        if let Control::Picture(pic) = child {
                            children.push(ShapeObject::Picture(pic));
                        }
                    }
                    b"rect" | b"ellipse" | b"line" | b"arc" | b"polygon" | b"curve" => {
                        // 자식 그리기 객체
                        let child = parse_shape_object(local, ce, reader)?;
                        if let Control::Shape(shape) = child {
                            children.push(*shape);
                        }
                    }
                    b"container" => {
                        // 중첩 그룹
                        let child = parse_container(ce, reader)?;
                        if let Control::Shape(shape) = child {
                            children.push(*shape);
                        }
                    }
                    b"renderingInfo" => {
                        parse_rendering_info(reader, &mut shape_attr)?;
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"container" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("container: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    let group = GroupShape {
        common,
        shape_attr,
        children,
        caption: None,
    };

    let mut control = Control::Shape(Box::new(ShapeObject::Group(group)));
    attach_shape_raw(&mut control, raw_xml)?;
    Ok(control)
}

// ─── <hp:ctrl> 파싱 ───

/// `<hp:ctrl>` 내부 자식 요소를 파싱하여 해당 컨트롤을 추가한다.
/// ForChars.java 매핑 기준: header, footer, footNote, endNote, autoNum, newNum,
/// pageHiding, pageNum, bookmark, hiddenComment, fieldBegin, fieldEnd, colPr
fn parse_ctrl(
    _e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    controls: &mut Vec<Control>,
    text_parts: &mut Vec<String>,
    open_fields: &mut Vec<(usize, usize)>,
    field_ranges: &mut Vec<FieldRange>,
) -> Result<(), HwpxError> {
    let raw_xml = capture_raw_element(_e, reader, false)?;
    let initial_controls_len = controls.len();
    let initial_text_parts_len = text_parts.len();
    let initial_open_fields = open_fields.clone();
    let initial_field_ranges_len = field_ranges.len();
    let mut had_unknown_child = false;
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"colPr" => {
                        let cd = parse_col_pr(ce);
                        controls.push(Control::ColumnDef(cd));
                        text_parts.push("\u{0002}".to_string());
                        skip_element(reader, b"colPr")?;
                    }
                    b"header" => {
                        let ctrl = parse_ctrl_header(ce, reader)?;
                        controls.push(ctrl);
                    }
                    b"footer" => {
                        let ctrl = parse_ctrl_footer(ce, reader)?;
                        controls.push(ctrl);
                    }
                    b"footNote" => {
                        let ctrl = parse_ctrl_footnote(ce, reader)?;
                        controls.push(ctrl);
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"endNote" => {
                        let ctrl = parse_ctrl_endnote(ce, reader)?;
                        controls.push(ctrl);
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"autoNum" => {
                        let ctrl = parse_ctrl_autonum(ce, reader)?;
                        controls.push(ctrl);
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"hiddenComment" => {
                        let ctrl = parse_ctrl_hidden_comment(reader)?;
                        controls.push(ctrl);
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"fieldBegin" => {
                        let ctrl = parse_ctrl_field_begin(ce, reader)?;
                        let control_idx = controls.len();
                        let start_char_idx = visual_char_count_from_parts(text_parts);
                        controls.push(ctrl);
                        open_fields.push((start_char_idx, control_idx));
                        // FIELD_BEGIN 제어 문자 추가 (Task #11)
                        text_parts.push("\u{0003}".to_string());
                    }
                    b"fieldEnd" => {
                        skip_element(reader, b"fieldEnd")?;
                        let (start_char_idx, control_idx) = open_fields.pop().ok_or_else(|| {
                            HwpxError::XmlError(
                                "fieldEnd does not reference an open fieldBegin".to_string(),
                            )
                        })?;
                        field_ranges.push(FieldRange {
                            start_char_idx,
                            end_char_idx: visual_char_count_from_parts(text_parts),
                            control_idx,
                        });
                        // FIELD_END 제어 문자 추가 (Task #11)
                        text_parts.push("\u{0004}".to_string());
                    }
                    b"pageHiding" => {
                        let ph = parse_page_hiding_attrs(ce);
                        controls.push(Control::PageHide(ph));
                        text_parts.push("\u{0002}".to_string());
                        skip_element(reader, b"pageHiding")?;
                    }
                    b"pageNum" => {
                        let pn = parse_page_num_attrs(ce);
                        controls.push(Control::PageNumberPos(pn));
                        text_parts.push("\u{0002}".to_string());
                        skip_element(reader, b"pageNum")?;
                    }
                    b"bookmark" => {
                        let bm = parse_bookmark_attrs(ce);
                        controls.push(Control::Bookmark(bm));
                        text_parts.push("\u{0002}".to_string());
                        skip_element(reader, b"bookmark")?;
                    }
                    b"newNum" => {
                        let nn = parse_new_num_attrs(ce);
                        controls.push(Control::NewNumber(nn));
                        text_parts.push("\u{0002}".to_string());
                        skip_element(reader, b"newNum")?;
                    }
                    _ => {
                        had_unknown_child = true;
                        let tag = local.to_vec();
                        skip_element(reader, &tag)?;
                    }
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"colPr" => {
                        let cd = parse_col_pr(ce);
                        controls.push(Control::ColumnDef(cd));
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"pageHiding" => {
                        let ph = parse_page_hiding_attrs(ce);
                        controls.push(Control::PageHide(ph));
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"pageNum" => {
                        let pn = parse_page_num_attrs(ce);
                        controls.push(Control::PageNumberPos(pn));
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"bookmark" => {
                        let bm = parse_bookmark_attrs(ce);
                        controls.push(Control::Bookmark(bm));
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"newNum" => {
                        let nn = parse_new_num_attrs(ce);
                        controls.push(Control::NewNumber(nn));
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"autoNum" => {
                        let an = parse_autonum_attrs(ce);
                        controls.push(Control::AutoNumber(an));
                        text_parts.push("\u{0002}".to_string());
                    }
                    b"fieldBegin" => {
                        let f = parse_field_begin_attrs(ce);
                        let control_idx = controls.len();
                        let start_char_idx = visual_char_count_from_parts(text_parts);
                        controls.push(Control::Field(f));
                        open_fields.push((start_char_idx, control_idx));
                        text_parts.push("\u{0003}".to_string());
                    }
                    b"fieldEnd" => {
                        let (start_char_idx, control_idx) = open_fields.pop().ok_or_else(|| {
                            HwpxError::XmlError(
                                "fieldEnd does not reference an open fieldBegin".to_string(),
                            )
                        })?;
                        field_ranges.push(FieldRange {
                            start_char_idx,
                            end_char_idx: visual_char_count_from_parts(text_parts),
                            control_idx,
                        });
                        text_parts.push("\u{0004}".to_string());
                    }
                    b"hiddenComment" => {
                        controls.push(Control::HiddenComment(Box::new(HiddenComment::default())));
                        text_parts.push("\u{0002}".to_string());
                    }
                    _ => had_unknown_child = true,
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"ctrl" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("ctrl: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    let handled_known_child = controls.len() != initial_controls_len
        || text_parts.len() != initial_text_parts_len
        || *open_fields != initial_open_fields
        || field_ranges.len() != initial_field_ranges_len;
    if had_unknown_child || !handled_known_child {
        controls.truncate(initial_controls_len);
        text_parts.truncate(initial_text_parts_len);
        *open_fields = initial_open_fields;
        field_ranges.truncate(initial_field_ranges_len);
        controls.push(opaque_control_from_raw(raw_xml));
        text_parts.push("\u{0002}".to_string());
    } else if controls.len() == initial_controls_len + 1 {
        match controls.last_mut() {
            Some(Control::ColumnDef(column)) => {
                let snapshot = format!("{column:?}");
                column.raw_hwpx = Some(make_raw_fragment(raw_xml, snapshot));
            }
            Some(Control::Header(header)) => {
                header.raw_hwpx = None;
                let snapshot = format!("{header:?}");
                header.raw_hwpx = Some(make_raw_fragment(raw_xml, snapshot));
            }
            Some(Control::Footer(footer)) => {
                footer.raw_hwpx = None;
                let snapshot = format!("{footer:?}");
                footer.raw_hwpx = Some(make_raw_fragment(raw_xml, snapshot));
            }
            _ => {}
        }
    }
    Ok(())
}

// ─── ctrl 자식 요소 속성 파싱 헬퍼 ───

fn parse_bool_attr(attr: &quick_xml::events::attributes::Attribute) -> bool {
    let s = attr_str(attr);
    s == "1" || s == "true"
}

fn decoded_attr(attr: &quick_xml::events::attributes::Attribute) -> String {
    let encoded = attr_str(attr);
    unescape(&encoded)
        .map(|value| value.into_owned())
        .unwrap_or(encoded)
}

fn parse_page_hiding_attrs(e: &quick_xml::events::BytesStart) -> PageHide {
    let mut ph = PageHide::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"hideHeader" => ph.hide_header = parse_bool_attr(&attr),
            b"hideFooter" => ph.hide_footer = parse_bool_attr(&attr),
            b"hideMasterPage" => ph.hide_master_page = parse_bool_attr(&attr),
            b"hideBorder" => ph.hide_border = parse_bool_attr(&attr),
            b"hideFill" => ph.hide_fill = parse_bool_attr(&attr),
            b"hidePageNum" => ph.hide_page_num = parse_bool_attr(&attr),
            _ => {}
        }
    }
    ph
}

fn parse_page_num_attrs(e: &quick_xml::events::BytesStart) -> PageNumberPos {
    let mut pn = PageNumberPos::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"pos" => {
                pn.position = match attr_str(&attr).as_str() {
                    "NONE" => 0,
                    "TOP_LEFT" => 1,
                    "TOP_CENTER" => 2,
                    "TOP_RIGHT" => 3,
                    "BOTTOM_LEFT" => 4,
                    "BOTTOM_CENTER" => 5,
                    "BOTTOM_RIGHT" => 6,
                    "OUTSIDE_TOP" => 7,
                    "OUTSIDE_BOTTOM" => 8,
                    "INSIDE_TOP" => 9,
                    "INSIDE_BOTTOM" => 10,
                    _ => 5, // 기본: 가운데 아래
                };
            }
            b"formatType" => {
                pn.format = match attr_str(&attr).as_str() {
                    "DIGIT" => 0,
                    "CIRCLE_DIGIT" => 1,
                    "ROMAN_CAPITAL" => 2,
                    "ROMAN_SMALL" => 3,
                    "LATIN_CAPITAL" => 4,
                    "LATIN_SMALL" => 5,
                    "HANGUL" => 6,
                    "HANJA" => 7,
                    _ => 0,
                };
            }
            b"sideChar" => {
                let s = decoded_attr(&attr);
                pn.dash_char = s.chars().next().unwrap_or('\0');
            }
            _ => {}
        }
    }
    pn
}

fn parse_bookmark_attrs(e: &quick_xml::events::BytesStart) -> Bookmark {
    let mut bm = Bookmark::default();
    for attr in e.attributes().flatten() {
        if attr.key.as_ref() == b"name" {
            bm.name = decoded_attr(&attr);
        }
    }
    bm
}

fn parse_new_num_attrs(e: &quick_xml::events::BytesStart) -> NewNumber {
    let mut nn = NewNumber::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"num" => nn.number = parse_u16(&attr),
            b"numType" => nn.number_type = parse_num_type(&attr_str(&attr)),
            _ => {}
        }
    }
    nn
}

fn parse_autonum_attrs(e: &quick_xml::events::BytesStart) -> AutoNumber {
    let mut an = AutoNumber::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"num" => {
                an.number = parse_u16(&attr);
                an.assigned_number = an.number;
            }
            b"numType" => an.number_type = parse_num_type(&attr_str(&attr)),
            _ => {}
        }
    }
    an
}

fn parse_field_begin_attrs(e: &quick_xml::events::BytesStart) -> Field {
    let mut f = Field::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"id" => f.field_id = parse_u32(&attr),
            b"type" => f.field_type = parse_field_type(&attr_str(&attr)),
            b"name" => {
                let encoded = attr_str(&attr);
                f.ctrl_data_name = Some(
                    unescape(&encoded)
                        .map(|name| name.into_owned())
                        .unwrap_or(encoded),
                );
            }
            b"editable" => {
                if parse_bool(&attr) {
                    f.properties |= 1;
                } else {
                    f.properties &= !1;
                }
            }
            _ => {}
        }
    }
    f
}

/// numType 문자열 → AutoNumberType 변환
fn parse_num_type(s: &str) -> AutoNumberType {
    match s {
        "PAGE" => AutoNumberType::Page,
        "FOOTNOTE" => AutoNumberType::Footnote,
        "ENDNOTE" => AutoNumberType::Endnote,
        "FIGURE" | "PICTURE" => AutoNumberType::Picture,
        "TABLE" => AutoNumberType::Table,
        "EQUATION" => AutoNumberType::Equation,
        _ => AutoNumberType::Page,
    }
}

fn parse_number_format(s: &str) -> u8 {
    match s {
        "DIGIT" => 0,
        "CIRCLE_DIGIT" => 1,
        "ROMAN_CAPITAL" => 2,
        "ROMAN_SMALL" => 3,
        "LATIN_CAPITAL" => 4,
        "LATIN_SMALL" => 5,
        "HANGUL" => 6,
        "HANJA" => 7,
        _ => s.parse().unwrap_or(0),
    }
}

/// FieldType 문자열 → FieldType 변환
fn parse_field_type(s: &str) -> FieldType {
    match s {
        "DATE" => FieldType::Date,
        "DOC_DATE" | "DOCDATE" => FieldType::DocDate,
        "PATH" => FieldType::Path,
        "BOOKMARK" => FieldType::Bookmark,
        "MAILMERGE" => FieldType::MailMerge,
        "CROSSREF" => FieldType::CrossRef,
        "FORMULA" => FieldType::Formula,
        "CLICK_HERE" | "CLICKHERE" => FieldType::ClickHere,
        "SUMMARY" => FieldType::Summary,
        "USER_INFO" | "USERINFO" => FieldType::UserInfo,
        "HYPERLINK" => FieldType::Hyperlink,
        "MEMO" => FieldType::Memo,
        "PRIVATE_INFO" | "PRIVATEINFO" => FieldType::PrivateInfoSecurity,
        "TOC" | "TABLE_OF_CONTENTS" | "TABLEOFCONTENTS" => FieldType::TableOfContents,
        _ => FieldType::Unknown,
    }
}

/// applyPageType 문자열 → HeaderFooterApply 변환
fn parse_apply_page_type(s: &str) -> HeaderFooterApply {
    match s {
        "EVEN" => HeaderFooterApply::Even,
        "ODD" => HeaderFooterApply::Odd,
        _ => HeaderFooterApply::Both,
    }
}

// ─── ctrl 자식 요소별 파싱 함수 ───

/// `<hp:ctrl>` → `<header applyPageType="..." id="...">` → subList → paragraphs
fn parse_ctrl_header(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut header = Header::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"applyPageType" => header.apply_to = parse_apply_page_type(&attr_str(&attr)),
            b"id" => header.control_id = attr_str(&attr),
            _ => {}
        }
    }
    let sublist = parse_sublist_paragraphs_with_info(reader, b"header")?;
    header.paragraphs = sublist.paragraphs;
    header.text_width = sublist.text_width;
    header.text_height = sublist.text_height;
    header.has_text_ref = sublist.has_text_ref;
    header.has_num_ref = sublist.has_num_ref;
    header.sublist_id = sublist.id;
    header.text_direction = sublist.text_direction;
    header.line_wrap = sublist.line_wrap;
    header.vertical_align = sublist.vertical_align;
    header.link_list_id_ref = sublist.link_list_id_ref;
    header.link_list_next_id_ref = sublist.link_list_next_id_ref;
    Ok(Control::Header(Box::new(header)))
}

/// `<hp:ctrl>` → `<footer applyPageType="..." id="...">` → subList → paragraphs
fn parse_ctrl_footer(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut footer = Footer::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"applyPageType" => footer.apply_to = parse_apply_page_type(&attr_str(&attr)),
            b"id" => footer.control_id = attr_str(&attr),
            _ => {}
        }
    }
    let sublist = parse_sublist_paragraphs_with_info(reader, b"footer")?;
    footer.paragraphs = sublist.paragraphs;
    footer.text_width = sublist.text_width;
    footer.text_height = sublist.text_height;
    footer.has_text_ref = sublist.has_text_ref;
    footer.has_num_ref = sublist.has_num_ref;
    footer.sublist_id = sublist.id;
    footer.text_direction = sublist.text_direction;
    footer.line_wrap = sublist.line_wrap;
    footer.vertical_align = sublist.vertical_align;
    footer.link_list_id_ref = sublist.link_list_id_ref;
    footer.link_list_next_id_ref = sublist.link_list_next_id_ref;
    Ok(Control::Footer(Box::new(footer)))
}

/// `<hp:ctrl>` → `<footNote number="..." suffixChar="..." instId="...">` → subList → paragraphs
fn parse_ctrl_footnote(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut note = Footnote::default();
    for attr in e.attributes().flatten() {
        if attr.key.as_ref() == b"number" {
            note.number = parse_u16(&attr);
        }
    }
    note.paragraphs = parse_sublist_paragraphs(reader, b"footNote")?;
    Ok(Control::Footnote(Box::new(note)))
}

/// `<hp:ctrl>` → `<endNote number="..." suffixChar="..." instId="...">` → subList → paragraphs
fn parse_ctrl_endnote(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut note = Endnote::default();
    for attr in e.attributes().flatten() {
        if attr.key.as_ref() == b"number" {
            note.number = parse_u16(&attr);
        }
    }
    note.paragraphs = parse_sublist_paragraphs(reader, b"endNote")?;
    Ok(Control::Endnote(Box::new(note)))
}

/// `<hp:ctrl>` → `<autoNum num="..." numType="...">` + `<autoNumFormat .../>` 자식
fn parse_ctrl_autonum(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut an = parse_autonum_attrs(e);
    // autoNumFormat 등 자식 요소 파싱
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"autoNumFormat" {
                    for attr in ce.attributes().flatten() {
                        match attr.key.as_ref() {
                            b"type" => an.format = parse_number_format(&attr_str(&attr)),
                            b"userChar" => {
                                let s = decoded_attr(&attr);
                                an.user_symbol = s.chars().next().unwrap_or('\0');
                            }
                            b"prefixChar" => {
                                let s = decoded_attr(&attr);
                                an.prefix_char = s.chars().next().unwrap_or('\0');
                            }
                            b"suffixChar" => {
                                let s = decoded_attr(&attr);
                                an.suffix_char = s.chars().next().unwrap_or('\0');
                            }
                            b"supscript" => an.superscript = parse_bool_attr(&attr),
                            _ => {}
                        }
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"autoNum" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("autoNum: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(Control::AutoNumber(an))
}

/// `<hp:ctrl>` → `<hiddenComment>` → subList → paragraphs
fn parse_ctrl_hidden_comment(reader: &mut Reader<&[u8]>) -> Result<Control, HwpxError> {
    let mut hc = HiddenComment::default();
    hc.paragraphs = parse_sublist_paragraphs(reader, b"hiddenComment")?;
    Ok(Control::HiddenComment(Box::new(hc)))
}

/// `<hp:ctrl>` → `<fieldBegin type="..." name="..." ...>` + `<parameters>` 자식
fn parse_ctrl_field_begin(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut f = parse_field_begin_attrs(e);
    // parameters 자식에서 Command 값 추출
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"parameters" {
                    parse_field_parameters(reader, &mut f)?;
                } else {
                    let tag = local.to_vec();
                    skip_element(reader, &tag)?;
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"fieldBegin" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("fieldBegin: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(Control::Field(f))
}

/// `<parameters>` 내부에서 필드 속성과 Command 문자열 파라미터를 추출한다.
fn parse_field_parameters(reader: &mut Reader<&[u8]>, field: &mut Field) -> Result<(), HwpxError> {
    #[derive(Clone, Copy)]
    enum ParameterKind {
        Properties,
        Command,
    }

    let mut buf = Vec::new();
    let mut current_parameter = None;
    let mut value = String::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"integerParam" || local == b"stringParam" {
                    let mut parameter_name = None;
                    for attr in ce.attributes().flatten() {
                        if attr.key.as_ref() == b"name" {
                            parameter_name = Some(attr_str(&attr));
                        }
                    }
                    current_parameter = match (local, parameter_name.as_deref()) {
                        (b"integerParam", Some("Prop")) => Some(ParameterKind::Properties),
                        (b"stringParam", Some("Command")) => Some(ParameterKind::Command),
                        _ => None,
                    };
                    value.clear();
                }
            }
            Ok(Event::Text(ref t)) => {
                if current_parameter.is_some() {
                    if let Ok(decoded) = t.decode() {
                        match unescape(&decoded) {
                            Ok(unescaped) => value.push_str(&unescaped),
                            Err(_) => value.push_str(&decoded),
                        }
                    }
                }
            }
            Ok(Event::CData(ref cdata)) => {
                if current_parameter.is_some() {
                    value.push_str(&cdata.decode().unwrap_or_default());
                }
            }
            Ok(Event::GeneralRef(ref reference)) => {
                if current_parameter.is_some() {
                    if let Ok(Some(ch)) = reference.resolve_char_ref() {
                        value.push(ch);
                    } else if let Ok(name) = reference.decode() {
                        match name.as_ref() {
                            "lt" => value.push('<'),
                            "gt" => value.push('>'),
                            "amp" => value.push('&'),
                            "quot" => value.push('"'),
                            "apos" => value.push('\''),
                            _ => {}
                        }
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                let local = local_name(eename.as_ref());
                if local == b"integerParam" || local == b"stringParam" {
                    match current_parameter.take() {
                        Some(ParameterKind::Properties) => {
                            if let Ok(properties) = value.trim().parse() {
                                field.properties = properties;
                            }
                        }
                        Some(ParameterKind::Command) => field.command = std::mem::take(&mut value),
                        None => {}
                    }
                    value.clear();
                } else if local == b"parameters" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("parameters: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(())
}

/// 서브리스트(subList) 내의 문단들을 파싱한다.
/// header, footer, footnote, endnote, hiddenComment에서 공통 사용.
fn parse_sublist_paragraphs(
    reader: &mut Reader<&[u8]>,
    end_tag: &[u8],
) -> Result<Vec<Paragraph>, HwpxError> {
    Ok(parse_sublist_paragraphs_with_info(reader, end_tag)?.paragraphs)
}

#[derive(Default)]
struct SubListParagraphs {
    paragraphs: Vec<Paragraph>,
    text_width: u32,
    text_height: u32,
    has_text_ref: bool,
    has_num_ref: bool,
    id: String,
    text_direction: String,
    line_wrap: String,
    vertical_align: String,
    link_list_id_ref: String,
    link_list_next_id_ref: String,
}

fn parse_sublist_paragraphs_with_info(
    reader: &mut Reader<&[u8]>,
    end_tag: &[u8],
) -> Result<SubListParagraphs, HwpxError> {
    let mut sublist = SubListParagraphs::default();
    let mut paragraphs = Vec::new();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"subList" => {
                        read_sublist_attrs(ce, &mut sublist);
                    }
                    b"p" => {
                        let (para, _) = parse_paragraph(ce, reader)?;
                        paragraphs.push(para);
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == end_tag {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => {
                return Err(HwpxError::XmlError(format!(
                    "{}: {}",
                    String::from_utf8_lossy(end_tag),
                    e
                )))
            }
            _ => {}
        }
        buf.clear();
    }
    sublist.paragraphs = paragraphs;
    Ok(sublist)
}

fn read_sublist_attrs(e: &quick_xml::events::BytesStart, sublist: &mut SubListParagraphs) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"id" => sublist.id = attr_str(&attr),
            b"textDirection" => sublist.text_direction = attr_str(&attr),
            b"lineWrap" => sublist.line_wrap = attr_str(&attr),
            b"vertAlign" => sublist.vertical_align = attr_str(&attr),
            b"linkListIDRef" => sublist.link_list_id_ref = attr_str(&attr),
            b"linkListNextIDRef" => sublist.link_list_next_id_ref = attr_str(&attr),
            b"textWidth" => sublist.text_width = parse_u32(&attr),
            b"textHeight" => sublist.text_height = parse_u32(&attr),
            b"hasTextRef" => sublist.has_text_ref = parse_bool_attr(&attr),
            b"hasNumRef" => sublist.has_num_ref = parse_bool_attr(&attr),
            _ => {}
        }
    }
}

// ─── 문단 레벨 컨트롤 파싱 (compose, dutmal, equation) ───

/// `<hp:compose>` 요소 (글자겹침/CharOverlap)를 파싱한다.
fn parse_compose(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut co = CharOverlap::default();
    // 요소 속성 파싱
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"circleType" => {
                co.border_type = match attr_str(&attr).as_str() {
                    "CHAR" => 0,
                    "SHAPE_CIRCLE" => 1,
                    "SHAPE_REVERSAL_CIRCLE" => 2,
                    "SHAPE_RECTANGLE" => 3,
                    "SHAPE_REVERSAL_RECTANGLE" => 4,
                    "SHAPE_TRIANGLE" => 5,
                    "SHAPE_REVERSAL_TIRANGLE" => 6,
                    _ => 0,
                };
            }
            b"charSz" => co.inner_char_size = parse_i8(&attr),
            b"composeType" => {
                co.expansion = match attr_str(&attr).as_str() {
                    "OVERLAP" => 1,
                    _ => 0, // SPREAD
                };
            }
            _ => {}
        }
    }
    // 자식 요소 파싱 (composeText, charPr)
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"composeText" {
                    let text = read_compose_text(reader)?;
                    co.chars = text.chars().collect();
                } else {
                    let tag = local.to_vec();
                    skip_element(reader, &tag)?;
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"charPr" {
                    for attr in ce.attributes().flatten() {
                        if attr.key.as_ref() == b"prIDRef" {
                            co.char_shape_ids.push(parse_u32(&attr));
                        }
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"compose" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("compose: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(Control::CharOverlap(co))
}

/// `<composeText>` 내부 텍스트를 읽는다.
fn read_compose_text(reader: &mut Reader<&[u8]>) -> Result<String, HwpxError> {
    let mut text = String::new();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Text(ref t)) => {
                if let Ok(decoded) = t.decode() {
                    match unescape(&decoded) {
                        Ok(unescaped) => text.push_str(&unescaped),
                        Err(_) => text.push_str(&decoded),
                    }
                }
            }
            Ok(Event::CData(ref cdata)) => {
                text.push_str(&cdata.decode().unwrap_or_default());
            }
            Ok(Event::GeneralRef(ref reference)) => {
                if let Ok(Some(ch)) = reference.resolve_char_ref() {
                    text.push(ch);
                } else if let Ok(name) = reference.decode() {
                    match name.as_ref() {
                        "lt" => text.push('<'),
                        "gt" => text.push('>'),
                        "amp" => text.push('&'),
                        "quot" => text.push('"'),
                        "apos" => text.push('\''),
                        _ => {}
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"composeText" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("composeText: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(text)
}

/// `<hp:dutmal>` 요소 (덧말/Ruby)를 파싱한다.
fn parse_dutmal(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut ruby = Ruby::default();
    // 요소 속성
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"posType" => {
                ruby.alignment = match attr_str(&attr).as_str() {
                    "TOP" => 0,
                    "BOTTOM" => 1,
                    _ => 0,
                };
            }
            b"align" => {
                ruby.alignment = match attr_str(&attr).as_str() {
                    "LEFT" => 0,
                    "RIGHT" => 1,
                    "CENTER" => 2,
                    _ => 0,
                };
            }
            _ => {}
        }
    }
    // 자식 요소 파싱 (subText)
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if local == b"subText" {
                    ruby.ruby_text = read_dutmal_text(reader, b"subText")?;
                } else if local == b"mainText" {
                    // mainText는 이미 문단 텍스트에 포함되므로 스킵
                    skip_element(reader, b"mainText")?;
                } else {
                    let tag = local.to_vec();
                    skip_element(reader, &tag)?;
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == b"dutmal" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("dutmal: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(Control::Ruby(ruby))
}

/// dutmal 내부 텍스트 요소(mainText, subText)의 텍스트를 읽는다.
fn read_dutmal_text(reader: &mut Reader<&[u8]>, end_tag: &[u8]) -> Result<String, HwpxError> {
    let mut text = String::new();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Text(ref t)) => {
                if let Ok(decoded) = t.decode() {
                    match unescape(&decoded) {
                        Ok(unescaped) => text.push_str(&unescaped),
                        Err(_) => text.push_str(&decoded),
                    }
                }
            }
            Ok(Event::CData(ref cdata)) => {
                text.push_str(&cdata.decode().unwrap_or_default());
            }
            Ok(Event::GeneralRef(ref reference)) => {
                if let Ok(Some(ch)) = reference.resolve_char_ref() {
                    text.push(ch);
                } else if let Ok(name) = reference.decode() {
                    match name.as_ref() {
                        "lt" => text.push('<'),
                        "gt" => text.push('>'),
                        "amp" => text.push('&'),
                        "quot" => text.push('"'),
                        "apos" => text.push('\''),
                        _ => {}
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                if local_name(eename.as_ref()) == end_tag {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => {
                return Err(HwpxError::XmlError(format!(
                    "{}: {}",
                    String::from_utf8_lossy(end_tag),
                    e
                )))
            }
            _ => {}
        }
        buf.clear();
    }
    Ok(text)
}

/// `<hp:equation>` 요소 (수식)를 파싱한다.
/// 수식 속성(version, baseLine, textColor, baseUnit, font)과
/// `<hp:script>` 하위 요소에서 수식 스크립트를 추출하여 `Control::Equation`을 생성한다.
fn parse_equation(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut common = CommonObjAttr::default();
    let mut shape_attr = ShapeComponentAttr::default();
    let mut has_pos = false;

    // 수식 전용 속성
    let mut version_info = String::new();
    let mut baseline: i16 = 0;
    let mut color: u32 = 0;
    let mut font_size: u32 = 1000;
    let mut font_name = String::new();

    // 공통 개체 속성 + 수식 속성 파싱
    parse_object_element_attrs(e, &mut common, &mut shape_attr);
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"version" => version_info = attr_str(&attr),
            b"baseLine" => baseline = attr_str(&attr).parse().unwrap_or(0),
            b"textColor" => color = parse_color(&attr),
            b"baseUnit" => font_size = parse_u32(&attr),
            b"font" => font_name = attr_str(&attr),
            _ => {}
        }
    }

    let mut script = String::new();
    let mut in_script = false;

    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"sz" | b"curSz" | b"orgSz" | b"pos" | b"offset" | b"outMargin" => {
                        parse_object_layout_child(
                            local,
                            ce,
                            &mut common,
                            &mut shape_attr,
                            &mut has_pos,
                        );
                    }
                    b"script" => {
                        in_script = true;
                    }
                    _ => {}
                }
            }
            Ok(Event::Text(ref txt)) => {
                if in_script {
                    if let Ok(s) = txt.decode() {
                        script.push_str(&s);
                    }
                }
            }
            Ok(Event::GeneralRef(ref r)) => {
                if in_script {
                    if let Ok(Some(ch)) = r.resolve_char_ref() {
                        script.push(ch);
                    } else if let Ok(name) = r.decode() {
                        match name.as_ref() {
                            "lt" => script.push('<'),
                            "gt" => script.push('>'),
                            "amp" => script.push('&'),
                            "quot" => script.push('"'),
                            "apos" => script.push('\''),
                            _ => {
                                script.push('&');
                                script.push_str(&name);
                                script.push(';');
                            }
                        }
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let eename = ee.name();
                let local = local_name(eename.as_ref());
                if local == b"script" {
                    in_script = false;
                } else if local == b"equation" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("equation: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    let equation = Equation {
        common,
        script,
        font_size,
        color,
        baseline,
        font_name,
        version_info,
        raw_ctrl_data: Vec::new(),
    };
    Ok(Control::Equation(Box::new(equation)))
}

// ─── 유틸리티 (section 전용) ───

/// 텍스트 파트들의 UTF-16 길이 합산
/// 탭 문자는 HWP 바이너리와 동일하게 8 code unit으로 계산
fn calc_utf16_len_from_parts(parts: &[String]) -> u32 {
    parts
        .iter()
        .map(|s| match s.as_str() {
            "\u{0002}" | "\u{0003}" | "\u{0004}" => 8,
            _ => s
                .chars()
                .map(|c| {
                    if c == '\t' {
                        8u32
                    } else if (c as u32) > 0xFFFF {
                        2
                    } else {
                        1
                    }
                })
                .sum(),
        })
        .sum()
}

fn visual_char_count_from_parts(parts: &[String]) -> usize {
    parts
        .iter()
        .filter(|part| !matches!(part.as_str(), "\u{0002}" | "\u{0003}" | "\u{0004}"))
        .map(|part| part.chars().count())
        .sum()
}

// ─── 양식 컨트롤 파싱 ───

/// HWPX 양식 컨트롤 요소(`<hp:btn>`, `<hp:checkBtn>`, `<hp:radioBtn>`,
/// `<hp:comboBox>`, `<hp:edit>`)를 파싱하여 `Control::Form`으로 반환한다.
///
/// 요소는 `<hp:run>` 직접 자식으로 위치하며, `<hp:sz>` / `<hp:listItem>` /
/// `<hp:text>` / `<hp:formCharPr>` 등의 자식 요소를 포함한다.
fn parse_form_object(
    form_type: FormType,
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Control, HwpxError> {
    let mut form = FormObject {
        form_type,
        enabled: true,
        ..Default::default()
    };

    // 요소 속성 파싱 (AbstractFormObjectType + AbstractButtonObjectType).
    // 모델에 전용 필드가 없는 속성은 XML 위치가 드러나는 key로 보존한다.
    for attr in decode_form_attributes(e, reader)? {
        match attr.name.as_str() {
            "name" => form.name = attr.value,
            "caption" => form.caption = attr.value,
            "foreColor" => form.fore_color = parse_color_str(&attr.value),
            "backColor" => form.back_color = parse_color_str(&attr.value),
            "enabled" => form.enabled = attr.value == "1" || attr.value == "true",
            "value" => form.value = parse_form_value(&attr.value)?,
            "selectedValue" => form.text = attr.value,
            _ => {
                form.properties
                    .insert(format!("hwpx.attr.{}", attr.name), attr.value);
            }
        }
    }

    // 자식 요소 순회
    let end_tag = local_name(e.name().as_ref()).to_vec();
    let mut buf = Vec::new();
    let mut list_item_index = 0usize;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"text" => {
                        preserve_form_child_attributes(&mut form, "hwpx.text.", ce, reader)?;
                        form.text.push_str(&read_form_text(reader)?);
                    }
                    b"formCharPr" | b"sz" | b"pos" | b"outMargin" | b"listItem" => {
                        parse_form_empty_child(&mut form, local, ce, reader, &mut list_item_index)?;
                        consume_form_empty_child(reader, local)?;
                    }
                    _ => return Err(unsupported_form_child(local)),
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if matches!(
                    local,
                    b"formCharPr" | b"sz" | b"pos" | b"outMargin" | b"listItem"
                ) {
                    parse_form_empty_child(&mut form, local, ce, reader, &mut list_item_index)?;
                } else if local == b"text" {
                    preserve_form_child_attributes(&mut form, "hwpx.text.", ce, reader)?;
                } else {
                    return Err(unsupported_form_child(local));
                }
            }
            Ok(Event::End(ref ee)) => {
                if local_name(ee.name().as_ref()) == end_tag.as_slice() {
                    break;
                }
            }
            Ok(Event::Text(ref text)) => {
                let decoded = text.decode().unwrap_or_default();
                if !decoded.trim().is_empty() {
                    return Err(HwpxError::ConversionError(
                        "HWPX 양식 요소의 직접 텍스트는 지원하지 않습니다".to_string(),
                    ));
                }
            }
            Ok(Event::CData(ref text)) => {
                let decoded = text.decode().unwrap_or_default();
                if !decoded.trim().is_empty() {
                    return Err(HwpxError::ConversionError(
                        "HWPX 양식 요소의 직접 CDATA는 지원하지 않습니다".to_string(),
                    ));
                }
            }
            Ok(Event::Eof) => {
                return Err(HwpxError::XmlError(
                    "form_object: unexpected EOF".to_string(),
                ));
            }
            Err(e) => return Err(HwpxError::XmlError(format!("form_object: {}", e))),
            Ok(Event::Comment(_) | Event::Decl(_) | Event::PI(_)) => {}
            Ok(_) => {
                return Err(HwpxError::ConversionError(
                    "지원하지 않는 HWPX 양식 XML 이벤트입니다".to_string(),
                ));
            }
        }
        buf.clear();
    }

    Ok(Control::Form(Box::new(form)))
}

struct FormAttribute {
    name: String,
    value: String,
}

fn decode_form_attributes(
    e: &quick_xml::events::BytesStart,
    reader: &Reader<&[u8]>,
) -> Result<Vec<FormAttribute>, HwpxError> {
    let mut decoded = Vec::new();
    for attr in e.attributes() {
        let attr = attr.map_err(|error| HwpxError::XmlError(format!("form attribute: {error}")))?;
        let name = std::str::from_utf8(attr.key.as_ref())
            .map_err(|error| HwpxError::XmlError(format!("form attribute name: {error}")))?
            .to_string();
        let value = attr
            .decode_and_unescape_value(reader.decoder())
            .map_err(|error| HwpxError::XmlError(format!("form attribute value: {error}")))?
            .into_owned();
        decoded.push(FormAttribute { name, value });
    }
    Ok(decoded)
}

fn parse_form_value(value: &str) -> Result<i32, HwpxError> {
    match value {
        "UNCHECKED" => Ok(0),
        "CHECKED" => Ok(1),
        "INDETERMINATE" => Ok(2),
        other => other.parse().map_err(|_| {
            HwpxError::ConversionError(format!("지원하지 않는 HWPX 양식 value: {other}"))
        }),
    }
}

fn parse_form_empty_child(
    form: &mut FormObject,
    local: &[u8],
    e: &quick_xml::events::BytesStart,
    reader: &Reader<&[u8]>,
    list_item_index: &mut usize,
) -> Result<(), HwpxError> {
    match local {
        b"formCharPr" => preserve_form_child_attributes(form, "hwpx.formCharPr.", e, reader),
        b"sz" => {
            let attrs = decode_form_attributes(e, reader)?;
            for attr in attrs {
                match attr.name.as_str() {
                    "width" => {
                        form.width = attr.value.parse().map_err(|_| {
                            HwpxError::ConversionError(format!(
                                "올바르지 않은 HWPX 양식 width: {}",
                                attr.value
                            ))
                        })?;
                    }
                    "height" => {
                        form.height = attr.value.parse().map_err(|_| {
                            HwpxError::ConversionError(format!(
                                "올바르지 않은 HWPX 양식 height: {}",
                                attr.value
                            ))
                        })?;
                    }
                    _ => {
                        form.properties
                            .insert(format!("hwpx.sz.{}", attr.name), attr.value);
                    }
                }
            }
            Ok(())
        }
        b"pos" => preserve_form_child_attributes(form, "hwpx.pos.", e, reader),
        b"outMargin" => preserve_form_child_attributes(form, "hwpx.outMargin.", e, reader),
        b"listItem" => {
            let prefix = format!("hwpx.listItem.{}.", *list_item_index);
            preserve_form_child_attributes(form, &prefix, e, reader)?;
            *list_item_index += 1;
            Ok(())
        }
        _ => Err(unsupported_form_child(local)),
    }
}

fn preserve_form_child_attributes(
    form: &mut FormObject,
    prefix: &str,
    e: &quick_xml::events::BytesStart,
    reader: &Reader<&[u8]>,
) -> Result<(), HwpxError> {
    for attr in decode_form_attributes(e, reader)? {
        form.properties
            .insert(format!("{}{}", prefix, attr.name), attr.value);
    }
    Ok(())
}

fn consume_form_empty_child(reader: &mut Reader<&[u8]>, end_tag: &[u8]) -> Result<(), HwpxError> {
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::End(ref end)) if local_name(end.name().as_ref()) == end_tag => return Ok(()),
            Ok(Event::Text(ref text)) if text.decode().unwrap_or_default().trim().is_empty() => {}
            Ok(Event::Comment(_)) => {}
            Ok(Event::Start(ref child) | Event::Empty(ref child)) => {
                return Err(unsupported_form_child(local_name(child.name().as_ref())));
            }
            Ok(Event::End(ref end)) => {
                return Err(unsupported_form_child(local_name(end.name().as_ref())));
            }
            Ok(Event::Eof) => {
                return Err(HwpxError::XmlError(format!(
                    "HWPX 양식 자식 <{}>: unexpected EOF",
                    String::from_utf8_lossy(end_tag)
                )));
            }
            Ok(_) => return Err(unsupported_form_child(end_tag)),
            Err(error) => {
                return Err(HwpxError::XmlError(format!(
                    "HWPX 양식 자식 <{}>: {error}",
                    String::from_utf8_lossy(end_tag)
                )));
            }
        }
        buf.clear();
    }
}

fn read_form_text(reader: &mut Reader<&[u8]>) -> Result<String, HwpxError> {
    let mut text = String::new();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Text(ref value)) => {
                let decoded = value.decode().unwrap_or_default();
                text.push_str(&unescape(&decoded).unwrap_or_else(|_| decoded.clone()));
            }
            Ok(Event::CData(ref value)) => text.push_str(&value.decode().unwrap_or_default()),
            Ok(Event::GeneralRef(ref reference)) => {
                if let Ok(Some(ch)) = reference.resolve_char_ref() {
                    text.push(ch);
                } else if let Ok(name) = reference.decode() {
                    match name.as_ref() {
                        "lt" => text.push('<'),
                        "gt" => text.push('>'),
                        "amp" => text.push('&'),
                        "quot" => text.push('"'),
                        "apos" => text.push('\''),
                        _ => {
                            return Err(HwpxError::ConversionError(format!(
                                "지원하지 않는 HWPX 양식 text entity: &{};",
                                name
                            )));
                        }
                    }
                }
            }
            Ok(Event::End(ref end)) if local_name(end.name().as_ref()) == b"text" => {
                return Ok(text)
            }
            Ok(Event::Eof) => {
                return Err(HwpxError::XmlError(
                    "HWPX 양식 text: unexpected EOF".to_string(),
                ));
            }
            Ok(_) => return Err(unsupported_form_child(b"text")),
            Err(error) => return Err(HwpxError::XmlError(format!("HWPX 양식 text: {error}"))),
        }
        buf.clear();
    }
}

fn unsupported_form_child(local: &[u8]) -> HwpxError {
    HwpxError::ConversionError(format!(
        "지원하지 않는 HWPX 양식 자식 요소: <{}>",
        String::from_utf8_lossy(local)
    ))
}

// ---------------- HWPX switch / chart / ole 핸들러 ----------------

/// `<hp:switch>`를 열고 내부에서 OOXML 차트(hp:chart)를 우선적으로,
/// 없으면 OLE fallback(hp:ole)을 파싱하여 Control로 반환
fn parse_switch_chart_or_ole(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Option<Control>, HwpxError> {
    let raw_xml = capture_raw_element(e, reader, false)?;
    let mut chart_ctrl: Option<Control> = None;
    let mut ole_ctrl: Option<Control> = None;
    let mut buf = Vec::new();
    let mut in_case = false;
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"case" => {
                        in_case = true;
                    }
                    b"default" => {
                        in_case = false;
                    }
                    b"chart" => {
                        if chart_ctrl.is_none() {
                            chart_ctrl = parse_hp_chart_element(ce, reader)?;
                        } else {
                            skip_element(reader, b"chart")?;
                        }
                    }
                    b"ole" => {
                        if ole_ctrl.is_none() {
                            ole_ctrl = parse_hp_ole_element(ce, reader)?;
                        } else {
                            skip_element(reader, b"ole")?;
                        }
                    }
                    _ => {}
                }
                let _ = in_case;
            }
            Ok(Event::End(ref ee)) => {
                if local_name(ee.name().as_ref()) == b"switch" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("switch: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    if let Some(mut control) = chart_ctrl.or(ole_ctrl) {
        attach_shape_raw(&mut control, raw_xml)?;
        Ok(Some(control))
    } else {
        Ok(Some(opaque_control_from_raw(raw_xml)))
    }
}

/// `<hp:chart chartIDRef="Chart/chartN.xml" zOrder="..." textWrap="..." ...>` 내부를 OLE 모델로 변환
fn parse_hp_chart_element(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Option<Control>, HwpxError> {
    use crate::model::shape::OleShape;

    let raw_xml = capture_raw_element(e, reader, false)?;

    let mut common = CommonObjAttr::default();
    let mut chart_num: u16 = 0;

    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"zOrder" => common.z_order = parse_i32(&attr),
            b"textWrap" => {
                common.text_wrap = match attr_str(&attr).as_str() {
                    "SQUARE" => TextWrap::Square,
                    "TIGHT" => TextWrap::Tight,
                    "THROUGH" => TextWrap::Through,
                    "TOP_AND_BOTTOM" => TextWrap::TopAndBottom,
                    "BEHIND_TEXT" => TextWrap::BehindText,
                    "IN_FRONT_OF_TEXT" => TextWrap::InFrontOfText,
                    _ => TextWrap::Square,
                };
            }
            b"chartIDRef" => {
                // "Chart/chart1.xml" → 1
                let s = attr_str(&attr);
                let digits: String = s.chars().filter(|c| c.is_ascii_digit()).collect();
                chart_num = digits.parse().unwrap_or(0);
            }
            b"instid" => common.instance_id = parse_u32(&attr),
            _ => {}
        }
    }

    parse_common_shape_children(reader, &mut common, b"chart")?;

    let mut ole = OleShape::default();
    ole.common = common;
    ole.bin_data_id = 60000u32 + chart_num as u32;
    ole.extent_x = 7200;
    ole.extent_y = 7200;
    let mut control = Control::Shape(Box::new(ShapeObject::Ole(Box::new(ole))));
    attach_shape_raw(&mut control, raw_xml)?;
    Ok(Some(control))
}

/// `<hp:ole binaryItemIDRef="oleN" ...>` 내부를 OLE 모델로 변환 (fallback용)
fn parse_hp_ole_element(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
) -> Result<Option<Control>, HwpxError> {
    use crate::model::shape::OleShape;

    let raw_xml = capture_raw_element(e, reader, false)?;

    let mut common = CommonObjAttr::default();
    let mut bin_id: u32 = 0;

    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"zOrder" => common.z_order = parse_i32(&attr),
            b"textWrap" => {
                common.text_wrap = match attr_str(&attr).as_str() {
                    "SQUARE" => TextWrap::Square,
                    "TIGHT" => TextWrap::Tight,
                    "THROUGH" => TextWrap::Through,
                    "TOP_AND_BOTTOM" => TextWrap::TopAndBottom,
                    "BEHIND_TEXT" => TextWrap::BehindText,
                    "IN_FRONT_OF_TEXT" => TextWrap::InFrontOfText,
                    _ => TextWrap::Square,
                };
            }
            b"binaryItemIDRef" => {
                let s = attr_str(&attr);
                let digits: String = s.chars().filter(|c| c.is_ascii_digit()).collect();
                bin_id = digits.parse().unwrap_or(0);
            }
            b"instid" => common.instance_id = parse_u32(&attr),
            _ => {}
        }
    }

    parse_common_shape_children(reader, &mut common, b"ole")?;

    let mut ole = OleShape::default();
    ole.common = common;
    ole.bin_data_id = bin_id;
    ole.extent_x = 7200;
    ole.extent_y = 7200;
    let mut control = Control::Shape(Box::new(ShapeObject::Ole(Box::new(ole))));
    attach_shape_raw(&mut control, raw_xml)?;
    Ok(Some(control))
}

/// `<hp:sz>`, `<hp:pos>`, `<hp:outMargin>` 등 공통 자식 요소를 공통 속성에 반영한다.
fn parse_common_shape_children(
    reader: &mut Reader<&[u8]>,
    common: &mut CommonObjAttr,
    end_tag: &[u8],
) -> Result<(), HwpxError> {
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) | Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"sz" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"width" => common.width = parse_u32(&attr),
                                b"height" => common.height = parse_u32(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"pos" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"vertRelTo" => {
                                    common.vert_rel_to = match attr_str(&attr).as_str() {
                                        "PAPER" => VertRelTo::Paper,
                                        "PAGE" => VertRelTo::Page,
                                        _ => VertRelTo::Para,
                                    };
                                }
                                b"horzRelTo" => {
                                    common.horz_rel_to = match attr_str(&attr).as_str() {
                                        "PAPER" => HorzRelTo::Paper,
                                        "PAGE" => HorzRelTo::Page,
                                        "COLUMN" => HorzRelTo::Column,
                                        _ => HorzRelTo::Para,
                                    };
                                }
                                b"vertAlign" => {
                                    common.vert_align = match attr_str(&attr).as_str() {
                                        "CENTER" => VertAlign::Center,
                                        "BOTTOM" => VertAlign::Bottom,
                                        "INSIDE" => VertAlign::Inside,
                                        "OUTSIDE" => VertAlign::Outside,
                                        _ => VertAlign::Top,
                                    };
                                }
                                b"horzAlign" => {
                                    common.horz_align = match attr_str(&attr).as_str() {
                                        "CENTER" => HorzAlign::Center,
                                        "RIGHT" => HorzAlign::Right,
                                        "INSIDE" => HorzAlign::Inside,
                                        "OUTSIDE" => HorzAlign::Outside,
                                        _ => HorzAlign::Left,
                                    };
                                }
                                b"vertOffset" => common.vertical_offset = parse_u32(&attr),
                                b"horzOffset" => common.horizontal_offset = parse_u32(&attr),
                                b"treatAsChar" => common.treat_as_char = parse_bool(&attr),
                                _ => {}
                            }
                        }
                    }
                    b"outMargin" => {
                        for attr in ce.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"left" => common.margin.left = parse_i32(&attr) as i16,
                                b"right" => common.margin.right = parse_i32(&attr) as i16,
                                b"top" => common.margin.top = parse_i32(&attr) as i16,
                                b"bottom" => common.margin.bottom = parse_i32(&attr) as i16,
                                _ => {}
                            }
                        }
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref ee)) => {
                if local_name(ee.name().as_ref()) == end_tag {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("shape_children: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_simple_section() {
        let xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0">
      <hp:t>Hello World</hp:t>
    </hp:run>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        assert_eq!(section.paragraphs.len(), 1);
        assert_eq!(section.paragraphs[0].text, "Hello World");
        assert_eq!(section.paragraphs[0].para_shape_id, 0);
    }

    #[test]
    fn empty_run_and_text_nodes_do_not_create_unknown_controls() {
        let xml = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
            xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
          <hp:p paraPrIDRef="0" styleIDRef="0">
            <hp:run charPrIDRef="7"/>
            <hp:run charPrIDRef="9"><hp:t/></hp:run>
          </hp:p>
        </hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let paragraph = &section.paragraphs[0];
        assert!(paragraph.text.is_empty());
        assert!(paragraph.controls.is_empty());
        assert_eq!(paragraph.char_shapes.len(), 2);
        assert_eq!(paragraph.char_shapes[0].char_shape_id, 7);
        assert_eq!(paragraph.char_shapes[1].char_shape_id, 9);
    }

    #[test]
    fn test_parse_linebreak_preserves_offsets() {
        let xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0">
      <hp:t>줄바꿈A<hp:lineBreak/>줄바꿈B</hp:t>
    </hp:run>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let para = &section.paragraphs[0];
        assert_eq!(para.text, "줄바꿈A\n줄바꿈B");
        assert_eq!(para.char_offsets, vec![0, 1, 2, 3, 4, 5, 6, 7, 8]);
    }

    #[test]
    fn test_parse_control_keeps_interleaved_offsets() {
        let xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:t>A</hp:t></hp:run>
    <hp:tbl rowCnt="1" colCnt="1" cellSpacing="0" borderFillIDRef="0" pageBreak="TABLE">
      <hp:inMargin left="0" right="0" top="0" bottom="0"/>
      <hp:tr>
        <hp:tc name="0" header="0" hasMargin="0" protect="1" editable="true" dirty="0" borderFillIDRef="0" textDirection="HORIZONTAL" vertAlign="TOP" colAddr="0" rowAddr="0" colSpan="1" rowSpan="1" width="1000" height="1000">
          <hp:cellAddr colAddr="0" rowAddr="0"/>
          <hp:cellSpan colSpan="1" rowSpan="1"/>
          <hp:cellSz width="1000" height="1000"/>
          <hp:cellMargin left="0" right="0" top="0" bottom="0"/>
          <hp:subList><hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:t>T</hp:t></hp:run></hp:p></hp:subList>
          <hp:lineBreak/>
        </hp:tc>
      </hp:tr>
    </hp:tbl>
    <hp:run charPrIDRef="0"><hp:t>B</hp:t></hp:run>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let para = &section.paragraphs[0];
        assert_eq!(para.text, "AB");
        assert_eq!(para.char_offsets, vec![0, 9]);
        assert_eq!(para.char_shapes[0].start_pos, 0);
        assert_eq!(para.char_shapes[1].start_pos, 9);
        assert_eq!(para.controls.len(), 1);
        let Control::Table(table) = &para.controls[0] else {
            panic!("expected table");
        };
        assert!(table.cells[0].protected);
        assert!(table.cells[0].editable);
        assert_eq!(table.page_break, TablePageBreak::RowBreak);
    }

    #[test]
    fn test_parse_section_and_column_controls_match_hancom_lineseg_offsets() {
        let xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0">
      <hp:secPr><hp:pagePr width="59528" height="84186"/></hp:secPr>
      <hp:ctrl><hp:colPr type="NEWSPAPER" layout="LEFT" colCount="1" sameSz="1" sameGap="0"/></hp:ctrl>
    </hp:run>
    <hp:run charPrIDRef="0"><hp:t>AAAAAAAAAAAAAAAAAAAA.</hp:t></hp:run>
    <hp:linesegarray>
      <hp:lineseg textpos="0" vertpos="0" vertsize="3000" textheight="3000" baseline="2550" spacing="1800" horzpos="0" horzsize="42520" flags="393216"/>
      <hp:lineseg textpos="36" vertpos="4800" vertsize="3000" textheight="3000" baseline="2550" spacing="1800" horzpos="0" horzsize="42520" flags="393216"/>
    </hp:linesegarray>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let para = &section.paragraphs[0];

        assert_eq!(para.char_offsets.first(), Some(&8));
        assert_eq!(para.char_offsets.last(), Some(&28));
        assert_eq!(para.hwpx_section_def_text_gap, 8);
        assert_eq!(para.line_segs[1].text_start, 36);

        let composed = crate::renderer::composer::compose_paragraph(para);
        let line_texts: Vec<String> = composed
            .lines
            .iter()
            .map(|line| line.runs.iter().map(|run| run.text.as_str()).collect())
            .collect();
        let line_starts: Vec<usize> = composed.lines.iter().map(|line| line.char_start).collect();

        assert_eq!(line_texts, vec!["AAAAAAAAAAAAAAAAAAAA", "."]);
        assert_eq!(line_starts, vec![0, 20]);
    }

    #[test]
    fn test_parse_empty_section() {
        let xml = r#"<?xml version="1.0"?><hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"/>"#;
        let section = parse_hwpx_section(xml).unwrap();
        assert!(section.paragraphs.is_empty());
    }

    #[test]
    fn test_parse_field_begin_preserves_schema_attributes_and_parameters() {
        let xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:ctrl>
      <hp:fieldBegin id="1191555207" type="CLICK_HERE" name="필드&lt;&amp;&quot;" editable="1">
        <hp:parameters cnt="2" name="">
          <hp:integerParam name="Prop">9</hp:integerParam>
          <hp:stringParam name="Command" xml:space="preserve">명령 &lt;값&gt; &amp; &quot;인용&quot;  </hp:stringParam>
        </hp:parameters>
      </hp:fieldBegin>
    </hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:t>필드 값</hp:t></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:fieldEnd beginIDRef="1191555207"/></hp:ctrl></hp:run>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let field = match &section.paragraphs[0].controls[0] {
            Control::Field(field) => field,
            other => panic!("expected field, got {other:?}"),
        };

        assert_eq!(field.field_id, 1_191_555_207);
        assert_eq!(field.field_type, FieldType::ClickHere);
        assert_eq!(field.ctrl_data_name.as_deref(), Some("필드<&\""));
        assert_eq!(field.properties, 9);
        assert_eq!(field.command, "명령 <값> & \"인용\"  ");
        assert!(field.is_editable_in_form());
    }

    #[test]
    fn test_parse_field_editable_attribute_sets_property_without_prop_parameter() {
        let xml = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:ctrl><hp:fieldBegin id="7" type="DATE" name="작성일" editable="true"/></hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl><hp:fieldEnd beginIDRef="7"/></hp:ctrl></hp:run>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let field = match &section.paragraphs[0].controls[0] {
            Control::Field(field) => field,
            other => panic!("expected field, got {other:?}"),
        };

        assert_eq!(field.properties, 1);
        assert!(field.is_editable_in_form());
    }

    #[test]
    fn test_parse_form_preserves_model_and_hwpx_only_attributes() {
        let xml = r##"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0">
    <hp:checkBtn name="선택&lt;&amp;" caption="확인&lt;&amp;" value="INDETERMINATE"
      foreColor="#112233" backColor="#445566" enabled="0" triState="1" command="명령&lt;&amp;">
      <hp:formCharPr charPrIDRef="7" followContext="1" autoSz="0" wordWrap="1"/>
      <hp:sz width="3200" height="900" widthRelTo="ABSOLUTE" heightRelTo="ABSOLUTE" protect="1"/>
      <hp:pos treatAsChar="1" vertRelTo="PARA" horzRelTo="PARA"/>
      <hp:outMargin left="10" right="20" top="30" bottom="40"/>
    </hp:checkBtn>
  </hp:run></hp:p>
</hs:sec>"##;

        let section = parse_hwpx_section(xml).unwrap();
        let Control::Form(form) = &section.paragraphs[0].controls[0] else {
            panic!("expected form")
        };
        assert_eq!(form.form_type, FormType::CheckBox);
        assert_eq!(form.name, "선택<&");
        assert_eq!(form.caption, "확인<&");
        assert_eq!(form.value, 2);
        assert_eq!(form.width, 3200);
        assert_eq!(form.height, 900);
        assert_eq!(form.fore_color, 0x0033_2211);
        assert_eq!(form.back_color, 0x0066_5544);
        assert!(!form.enabled);
        assert_eq!(form.properties["hwpx.attr.triState"], "1");
        assert_eq!(form.properties["hwpx.attr.command"], "명령<&");
        assert_eq!(form.properties["hwpx.formCharPr.charPrIDRef"], "7");
        assert_eq!(form.properties["hwpx.formCharPr.wordWrap"], "1");
        assert_eq!(form.properties["hwpx.sz.protect"], "1");
        assert_eq!(form.properties["hwpx.pos.treatAsChar"], "1");
        assert_eq!(form.properties["hwpx.outMargin.bottom"], "40");
    }

    #[test]
    fn test_parse_form_text_and_list_items_preserve_entities() {
        let xml = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:comboBox name="목록" selectedValue="둘&lt;&amp;">
      <hp:listItem value="하나&lt;&amp;" displayText="첫째"/>
      <hp:listItem value="둘&lt;&amp;" displayText="둘째"/>
      <hp:sz width="1000" height="500"/>
    </hp:comboBox></hp:run>
    <hp:run charPrIDRef="0"><hp:edit name="입력"><hp:sz width="1200" height="600"/><hp:text xml:space="preserve">앞 &lt;&amp; <![CDATA[뒤>]]></hp:text></hp:edit></hp:run>
  </hp:p>
</hs:sec>"#;

        let section = parse_hwpx_section(xml).unwrap();
        let Control::Form(combo) = &section.paragraphs[0].controls[0] else {
            panic!("expected combo")
        };
        assert_eq!(combo.text, "둘<&");
        assert_eq!(combo.properties["hwpx.listItem.0.value"], "하나<&");
        assert_eq!(combo.properties["hwpx.listItem.1.displayText"], "둘째");

        let Control::Form(edit) = &section.paragraphs[0].controls[1] else {
            panic!("expected edit")
        };
        assert_eq!(edit.text, "앞 <& 뒤>");
        assert_eq!(edit.properties["hwpx.text.xml:space"], "preserve");
    }

    #[test]
    fn test_parse_form_rejects_unknown_children() {
        let xml = r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p><hp:run><hp:btn name="future"><hp:futureChild value="1"/></hp:btn></hp:run></hp:p>
</hs:sec>"#;

        let error = parse_hwpx_section(xml).expect_err("unknown form children must fail closed");
        assert!(error.to_string().contains("futureChild"), "{error}");
    }
}
