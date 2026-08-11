//! header.xml 파싱 — HWPX 문서 메타데이터를 DocInfo로 변환
//!
//! header.xml은 글꼴, 글자모양, 문단모양, 스타일, 테두리/배경 등
//! 문서 전체에서 참조하는 리소스 테이블을 포함한다.

use quick_xml::escape::unescape;
use quick_xml::events::Event;
use quick_xml::Reader;

use crate::model::document::{DocInfo, DocProperties, HwpxHeaderPreservation};
use crate::model::style::*;

use super::utils::{
    attr_str, local_name, parse_bool, parse_color, parse_i16, parse_i32, parse_i8, parse_u16,
    parse_u32, parse_u8, skip_element,
};
use super::HwpxError;

/// IR에서 재생성하는 beginNum/refList 바깥의 header.xml 상태를 원문 그대로 수집한다.
/// 이 정보는 편집 기능이 없는 문서 옵션·변경 추적·벤더 확장 요소의 손실을 막는다.
pub fn extract_header_preservation(xml: &str) -> Result<HwpxHeaderPreservation, HwpxError> {
    let mut reader = Reader::from_str(xml);
    let mut buf = Vec::new();
    let mut depth = 0usize;
    let mut root_attributes = Vec::new();
    let mut ref_list_elements = Vec::new();
    let mut top_level_elements = Vec::new();
    let mut captured_start = None;
    let mut captured_ref_list_start = None;
    let mut in_ref_list = false;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                if depth == 0 && local_name(e.name().as_ref()) == b"head" {
                    for attribute in e.attributes() {
                        let attribute = attribute.map_err(|error| {
                            HwpxError::XmlError(format!(
                                "header.xml 루트 속성을 읽을 수 없습니다: {error}"
                            ))
                        })?;
                        let key = String::from_utf8(attribute.key.as_ref().to_vec()).map_err(
                            |error| {
                                HwpxError::ConversionError(format!(
                                    "header.xml 루트 속성 이름 UTF-8 오류: {error}"
                                ))
                            },
                        )?;
                        if key == "version" || key == "secCnt" {
                            continue;
                        }
                        let value = attribute
                            .decode_and_unescape_value(reader.decoder())
                            .map_err(|error| {
                                HwpxError::XmlError(format!(
                                    "header.xml 루트 속성 값을 읽을 수 없습니다: {error}"
                                ))
                            })?
                            .into_owned();
                        root_attributes.push((key, value));
                    }
                } else if depth == 1 && !is_modeled_header_child(e.name().as_ref()) {
                    captured_start = Some(event_start_offset(&reader, e.len(), false)?);
                } else if depth == 1 && local_name(e.name().as_ref()) == b"refList" {
                    in_ref_list = true;
                } else if in_ref_list && depth == 2 && !is_modeled_ref_list_child(e.name().as_ref())
                {
                    captured_ref_list_start = Some(event_start_offset(&reader, e.len(), false)?);
                }
                depth += 1;
            }
            Ok(Event::Empty(ref e)) => {
                if depth == 1 && !is_modeled_header_child(e.name().as_ref()) {
                    let start = event_start_offset(&reader, e.len(), true)?;
                    let end = reader.buffer_position() as usize;
                    top_level_elements.push(xml_slice(xml, start, end)?.to_vec());
                } else if in_ref_list && depth == 2 && !is_modeled_ref_list_child(e.name().as_ref())
                {
                    let start = event_start_offset(&reader, e.len(), true)?;
                    let end = reader.buffer_position() as usize;
                    ref_list_elements.push(xml_slice(xml, start, end)?.to_vec());
                }
            }
            Ok(Event::End(ref e)) => {
                if depth == 0 {
                    return Err(HwpxError::XmlError(
                        "header.xml 요소 깊이가 올바르지 않습니다".to_string(),
                    ));
                }
                if depth == 2 {
                    if let Some(start) = captured_start.take() {
                        let end = reader.buffer_position() as usize;
                        top_level_elements.push(xml_slice(xml, start, end)?.to_vec());
                    }
                } else if in_ref_list && depth == 3 {
                    if let Some(start) = captured_ref_list_start.take() {
                        let end = reader.buffer_position() as usize;
                        ref_list_elements.push(xml_slice(xml, start, end)?.to_vec());
                    }
                }
                if in_ref_list && depth == 2 && local_name(e.name().as_ref()) == b"refList" {
                    in_ref_list = false;
                }
                depth -= 1;
            }
            Ok(Event::Eof) => break,
            Err(error) => return Err(HwpxError::XmlError(error.to_string())),
            _ => {}
        }
        buf.clear();
    }

    Ok(HwpxHeaderPreservation {
        root_attributes,
        ref_list_elements,
        top_level_elements,
    })
}

fn is_modeled_header_child(name: &[u8]) -> bool {
    matches!(local_name(name), b"beginNum" | b"refList")
}

fn is_modeled_ref_list_child(name: &[u8]) -> bool {
    matches!(
        local_name(name),
        b"fontfaces"
            | b"borderFills"
            | b"charProperties"
            | b"tabProperties"
            | b"numberings"
            | b"bullets"
            | b"paraProperties"
            | b"styles"
    )
}

fn event_start_offset(
    reader: &Reader<&[u8]>,
    event_len: usize,
    empty: bool,
) -> Result<usize, HwpxError> {
    (reader.buffer_position() as usize)
        .checked_sub(event_len + if empty { 3 } else { 2 })
        .ok_or_else(|| {
            HwpxError::XmlError("header.xml 요소 시작 위치를 계산할 수 없습니다".to_string())
        })
}

fn xml_slice(xml: &str, start: usize, end: usize) -> Result<&[u8], HwpxError> {
    xml.as_bytes().get(start..end).ok_or_else(|| {
        HwpxError::XmlError("header.xml 원본 XML 위치가 문서 범위를 벗어났습니다".to_string())
    })
}

fn raw_xml_string(raw: &[u8], label: &str) -> Result<String, HwpxError> {
    std::str::from_utf8(raw)
        .map(str::to_string)
        .map_err(|error| HwpxError::XmlError(format!("{label} 원본 XML UTF-8 오류: {error}")))
}

fn set_last_style_raw(doc_info: &mut DocInfo, raw: &[u8]) -> Result<(), HwpxError> {
    if let Some(value) = doc_info.styles.last_mut() {
        value.raw_hwpx_xml = Some(raw_xml_string(raw, "style")?);
    }
    Ok(())
}

fn set_last_border_fill_raw(doc_info: &mut DocInfo, raw: &[u8]) -> Result<(), HwpxError> {
    if let Some(value) = doc_info.border_fills.last_mut() {
        value.raw_hwpx_xml = Some(raw_xml_string(raw, "borderFill")?);
    }
    Ok(())
}

fn set_last_tab_def_raw(doc_info: &mut DocInfo, raw: &[u8]) -> Result<(), HwpxError> {
    if let Some(value) = doc_info.tab_defs.last_mut() {
        value.raw_hwpx_xml = Some(raw_xml_string(raw, "tabPr")?);
    }
    Ok(())
}

fn set_last_numbering_raw(doc_info: &mut DocInfo, raw: &[u8]) -> Result<(), HwpxError> {
    if let Some(value) = doc_info.numberings.last_mut() {
        value.raw_hwpx_xml = Some(raw_xml_string(raw, "numbering")?);
    }
    Ok(())
}

fn set_last_bullet_raw(doc_info: &mut DocInfo, raw: &[u8]) -> Result<(), HwpxError> {
    if let Some(value) = doc_info.bullets.last_mut() {
        value.raw_hwpx_xml = Some(raw_xml_string(raw, "bullet")?);
    }
    Ok(())
}

/// `<hh:strikeout shape="..."/>` 의 shape 값이 실제 렌더링되는 취소선인지
/// 판정한다 (화이트리스트).
///
/// ## 배경
///
/// 한컴오피스 HWPX 익스포터는 본문 charPr 정의에 `<hh:strikeout shape="3D"/>`
/// 를 placeholder 기본값으로 넣어두는 경우가 많다. "3D"는 OWPML 스펙상
/// 유효한 취소선 모양이 아니며, 한컴 뷰어에서도 취소선으로 그리지 않는다.
/// 따라서 이를 진짜 strikethrough로 해석하면 정상 본문 전체가 취소선으로
/// 렌더링되는 버그가 생긴다.
///
/// 또한 한컴이 향후 다른 placeholder 값("Ghost", "4D" 등)을 추가할 가능성이
/// 있으므로, 블랙리스트(\"NONE\" | \"3D\" 제외)보다는 화이트리스트가 더
/// 안전하다. 알 수 없는 값은 fail-closed로 no-strike 처리한다.
///
/// ## 허용 값
///
/// 본 함수가 `true`를 반환하는 값은 OWPML `LineSym2` 열거(표 27 선 종류)와
/// shape.rs 의 `strike_shape` 매핑 표에서 모두 실제 선으로 인정되는 13종:
///
/// `SOLID`, `DASH`, `DOT`, `DASH_DOT`, `DASH_DOT_DOT`, `LONG_DASH`,
/// `CIRCLE`, `DOUBLE_SLIM`, `SLIM_THICK`, `THICK_SLIM`, `SLIM_THICK_SLIM`,
/// `WAVE`, `DOUBLE_WAVE`.
///
/// `NONE`, `3D`, 기타 모든 값은 `false` (취소선 없음).
pub(crate) fn is_real_strike_shape(shape: &str) -> bool {
    matches!(
        shape,
        "SOLID"
            | "DASH"
            | "DOT"
            | "DASH_DOT"
            | "DASH_DOT_DOT"
            | "LONG_DASH"
            | "CIRCLE"
            | "DOUBLE_SLIM"
            | "SLIM_THICK"
            | "THICK_SLIM"
            | "SLIM_THICK_SLIM"
            | "WAVE"
            | "DOUBLE_WAVE"
    )
}

/// header.xml을 파싱하여 DocInfo와 DocProperties를 생성한다.
pub fn parse_hwpx_header(xml: &str) -> Result<(DocInfo, DocProperties), HwpxError> {
    let mut doc_info = DocInfo::default();
    let mut doc_props = DocProperties::default();

    let mut reader = Reader::from_str(xml);
    let mut buf = Vec::new();

    // 기본값: 7개 언어별 빈 글꼴 목록
    doc_info.font_faces = vec![Vec::new(); 7];

    // 현재 <fontface lang="..."> 컨텍스트 추적
    // HANGUL=0, LATIN=1, HANJA=2, JAPANESE=3, OTHER=4, SYMBOL=5, USER=6
    let mut current_font_group: usize = 0;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let name = e.name();
                let local = local_name(name.as_ref());
                match local {
                    b"fontface" => {
                        // <hh:fontface lang="HANGUL"> → 언어 그룹 설정
                        for attr in e.attributes().flatten() {
                            if attr.key.as_ref() == b"lang" {
                                current_font_group = match attr_str(&attr).as_str() {
                                    "HANGUL" => 0,
                                    "LATIN" => 1,
                                    "HANJA" => 2,
                                    "JAPANESE" => 3,
                                    "OTHER" => 4,
                                    "SYMBOL" => 5,
                                    "USER" => 6,
                                    _ => 0,
                                };
                            }
                        }
                    }
                    b"beginNum" => parse_begin_num(e, &mut doc_props),
                    b"font" => {
                        let raw_start =
                            (reader.buffer_position() as usize).saturating_sub(e.len() + 2);
                        parse_font(e, &mut doc_info, current_font_group);
                        skip_element(&mut reader, e.name().as_ref())?;
                        let raw_end = reader.buffer_position() as usize;
                        let raw = xml.as_bytes().get(raw_start..raw_end).ok_or_else(|| {
                            HwpxError::XmlError(
                                "font 원본 XML 위치가 문서 범위를 벗어났습니다".to_string(),
                            )
                        })?;
                        let raw = std::str::from_utf8(raw).map_err(|e| {
                            HwpxError::XmlError(format!("font 원본 XML UTF-8 오류: {e}"))
                        })?;
                        if let Some(font) = doc_info
                            .font_faces
                            .get_mut(current_font_group)
                            .and_then(|fonts| fonts.last_mut())
                        {
                            font.raw_hwpx_xml = Some(raw.to_string());
                        }
                    }
                    b"charPr" => {
                        let raw_start =
                            (reader.buffer_position() as usize).saturating_sub(e.len() + 2);
                        parse_char_shape(e, &mut reader, &mut doc_info)?;
                        let raw_end = reader.buffer_position() as usize;
                        let raw = xml.as_bytes().get(raw_start..raw_end).ok_or_else(|| {
                            HwpxError::XmlError(
                                "charPr 원본 XML 위치가 문서 범위를 벗어났습니다".to_string(),
                            )
                        })?;
                        let raw = std::str::from_utf8(raw).map_err(|e| {
                            HwpxError::XmlError(format!("charPr 원본 XML UTF-8 오류: {e}"))
                        })?;
                        if let Some(cs) = doc_info.char_shapes.last_mut() {
                            cs.raw_hwpx_xml = Some(raw.to_string());
                        }
                    }
                    b"paraPr" => {
                        let raw_start =
                            (reader.buffer_position() as usize).saturating_sub(e.len() + 2);
                        parse_para_shape(e, &mut reader, &mut doc_info)?;
                        let raw_end = reader.buffer_position() as usize;
                        let raw = xml.as_bytes().get(raw_start..raw_end).ok_or_else(|| {
                            HwpxError::XmlError(
                                "paraPr 원본 XML 위치가 문서 범위를 벗어났습니다".to_string(),
                            )
                        })?;
                        let raw = std::str::from_utf8(raw).map_err(|e| {
                            HwpxError::XmlError(format!("paraPr 원본 XML UTF-8 오류: {e}"))
                        })?;
                        if let Some(ps) = doc_info.para_shapes.last_mut() {
                            ps.raw_hwpx_xml = Some(raw.to_string());
                        }
                    }
                    b"style" => {
                        let raw_start = event_start_offset(&reader, e.len(), false)?;
                        parse_style(e, &mut doc_info);
                        skip_element(&mut reader, e.name().as_ref())?;
                        set_last_style_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"borderFill" => {
                        let raw_start = event_start_offset(&reader, e.len(), false)?;
                        parse_border_fill(e, &mut reader, &mut doc_info)?;
                        set_last_border_fill_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"tabPr" => {
                        let raw_start = event_start_offset(&reader, e.len(), false)?;
                        parse_tab_def(e, &mut reader, &mut doc_info)?;
                        set_last_tab_def_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"numbering" => {
                        let raw_start = event_start_offset(&reader, e.len(), false)?;
                        parse_numbering(e, &mut reader, &mut doc_info)?;
                        set_last_numbering_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"bullet" => {
                        let raw_start = event_start_offset(&reader, e.len(), false)?;
                        parse_bullet(e, &mut reader, &mut doc_info)?;
                        set_last_bullet_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref e)) => {
                let name = e.name();
                let local = local_name(name.as_ref());
                match local {
                    b"beginNum" => parse_begin_num(e, &mut doc_props),
                    b"font" => {
                        let raw_start =
                            (reader.buffer_position() as usize).saturating_sub(e.len() + 3);
                        parse_font(e, &mut doc_info, current_font_group);
                        let raw_end = reader.buffer_position() as usize;
                        let raw = xml.as_bytes().get(raw_start..raw_end).ok_or_else(|| {
                            HwpxError::XmlError(
                                "font 원본 XML 위치가 문서 범위를 벗어났습니다".to_string(),
                            )
                        })?;
                        let raw = std::str::from_utf8(raw).map_err(|e| {
                            HwpxError::XmlError(format!("font 원본 XML UTF-8 오류: {e}"))
                        })?;
                        if let Some(font) = doc_info
                            .font_faces
                            .get_mut(current_font_group)
                            .and_then(|fonts| fonts.last_mut())
                        {
                            font.raw_hwpx_xml = Some(raw.to_string());
                        }
                    }
                    b"style" => {
                        let raw_start = event_start_offset(&reader, e.len(), true)?;
                        parse_style(e, &mut doc_info);
                        set_last_style_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"bullet" => {
                        let raw_start = event_start_offset(&reader, e.len(), true)?;
                        parse_empty_bullet(e, &mut doc_info)?;
                        set_last_bullet_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"tabPr" => {
                        let raw_start = event_start_offset(&reader, e.len(), true)?;
                        // 자기 닫힘 태그: 빈 TabDef만 push
                        let mut td = TabDef::default();
                        for attr in e.attributes().flatten() {
                            match attr.key.as_ref() {
                                b"autoTabLeft" => {
                                    td.auto_tab_left = attr_str(&attr) == "1";
                                    if td.auto_tab_left {
                                        td.attr |= 0x01;
                                    }
                                }
                                b"autoTabRight" => {
                                    td.auto_tab_right = attr_str(&attr) == "1";
                                    if td.auto_tab_right {
                                        td.attr |= 0x02;
                                    }
                                }
                                _ => {}
                            }
                        }
                        doc_info.tab_defs.push(td);
                        set_last_tab_def_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"borderFill" => {
                        let raw_start = event_start_offset(&reader, e.len(), true)?;
                        doc_info.border_fills.push(BorderFill::default());
                        set_last_border_fill_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    b"numbering" => {
                        let raw_start = event_start_offset(&reader, e.len(), true)?;
                        doc_info.numberings.push(Numbering::default());
                        set_last_numbering_raw(
                            &mut doc_info,
                            xml_slice(xml, raw_start, reader.buffer_position() as usize)?,
                        )?;
                    }
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("header.xml: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    doc_props.section_count = 1; // content.hpf에서 갱신됨

    Ok((doc_info, doc_props))
}

#[cfg(test)]
mod preservation_tests {
    use super::*;

    #[test]
    fn extracts_only_unmodeled_top_level_header_elements() {
        let xml = r#"<hh:head xmlns:hh="urn:head" xmlns:ext="urn:extension" version="1.2" secCnt="1"><hh:beginNum/><hh:refList><hh:charProperties/><hh:memoProperties><ext:memo value="A&amp;B"/></hh:memoProperties><ext:resource value="keep"/></hh:refList><hh:docOption><ext:value key="A&amp;B"/></hh:docOption><hh:trackchageConfig flags="7"/><ext:meta value="preserve"/></hh:head>"#;

        let preserved = extract_header_preservation(xml).expect("extract header preservation");

        assert!(preserved
            .root_attributes
            .contains(&("xmlns:ext".to_string(), "urn:extension".to_string())));
        let elements = preserved
            .top_level_elements
            .iter()
            .map(|element| std::str::from_utf8(element).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(
            elements,
            vec![
                r#"<hh:docOption><ext:value key="A&amp;B"/></hh:docOption>"#,
                r#"<hh:trackchageConfig flags="7"/>"#,
                r#"<ext:meta value="preserve"/>"#,
            ]
        );
        let ref_list_elements = preserved
            .ref_list_elements
            .iter()
            .map(|element| std::str::from_utf8(element).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(
            ref_list_elements,
            vec![
                r#"<hh:memoProperties><ext:memo value="A&amp;B"/></hh:memoProperties>"#,
                r#"<ext:resource value="keep"/>"#,
            ]
        );
    }
}

// ─── beginNum ───

fn parse_begin_num(e: &quick_xml::events::BytesStart, props: &mut DocProperties) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"page" => props.page_start_num = parse_u16(&attr),
            b"footnote" => props.footnote_start_num = parse_u16(&attr),
            b"endnote" => props.endnote_start_num = parse_u16(&attr),
            b"pic" => props.picture_start_num = parse_u16(&attr),
            b"tbl" => props.table_start_num = parse_u16(&attr),
            b"equation" => props.equation_start_num = parse_u16(&attr),
            _ => {}
        }
    }
}

// ─── Font ───

fn parse_font(e: &quick_xml::events::BytesStart, doc_info: &mut DocInfo, font_group: usize) {
    let mut name = String::new();
    let mut alt_type = 0;

    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"face" => name = attr_str(&attr),
            b"type" => {
                alt_type = match attr_str(&attr).as_str() {
                    "TTF" => 1,
                    "HFT" => 2,
                    _ => 0,
                }
            }
            _ => {}
        }
    }

    if !name.is_empty() {
        let font = Font {
            name,
            alt_type,
            ..Default::default()
        };
        // fontface lang 컨텍스트에 따라 해당 언어 그룹에 추가
        if font_group < doc_info.font_faces.len() {
            doc_info.font_faces[font_group].push(font);
        }
    }
}

// ─── CharShape ───

fn parse_char_shape(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let mut cs = CharShape::default();

    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"height" => cs.base_size = parse_i32(&attr),
            b"textColor" => cs.text_color = parse_color(&attr),
            b"shadeColor" => cs.shade_color = parse_color(&attr),
            b"useFontSpace" => cs.use_font_space = parse_bool(&attr),
            b"useKerning" => {
                cs.kerning = parse_bool(&attr);
                if cs.kerning {
                    cs.attr |= 1 << 30;
                }
            }
            b"symMark" => {
                cs.emphasis_dot = match attr_str(&attr).as_str() {
                    "DOT_ABOVE" => 1,
                    "RING_ABOVE" => 2,
                    "TILDE" => 3,
                    "CARON" => 4,
                    "SIDE" => 5,
                    "COLON" => 6,
                    _ => 0,
                };
                cs.attr = (cs.attr & !(0x0f << 21)) | ((cs.emphasis_dot as u32) << 21);
            }
            b"borderFillIDRef" => cs.border_fill_id = parse_u16(&attr),
            _ => {}
        }
    }

    // 자식 요소 파싱
    if !is_empty_event(e) {
        let mut buf = Vec::new();
        loop {
            match reader.read_event_into(&mut buf) {
                Ok(Event::Empty(ref ce)) | Ok(Event::Start(ref ce)) => {
                    let cname = ce.name();
                    let local = local_name(cname.as_ref());
                    match local {
                        b"fontRef" => {
                            for attr in ce.attributes().flatten() {
                                let val = parse_u16(&attr);
                                match attr.key.as_ref() {
                                    b"hangul" => cs.font_ids[0] = val,
                                    b"latin" => cs.font_ids[1] = val,
                                    b"hanja" => cs.font_ids[2] = val,
                                    b"japanese" => cs.font_ids[3] = val,
                                    b"other" => cs.font_ids[4] = val,
                                    b"symbol" => cs.font_ids[5] = val,
                                    b"user" => cs.font_ids[6] = val,
                                    _ => {}
                                }
                            }
                        }
                        b"ratio" => {
                            for attr in ce.attributes().flatten() {
                                let val = parse_u8(&attr);
                                match attr.key.as_ref() {
                                    b"hangul" => cs.ratios[0] = val,
                                    b"latin" => cs.ratios[1] = val,
                                    b"hanja" => cs.ratios[2] = val,
                                    b"japanese" => cs.ratios[3] = val,
                                    b"other" => cs.ratios[4] = val,
                                    b"symbol" => cs.ratios[5] = val,
                                    b"user" => cs.ratios[6] = val,
                                    _ => {}
                                }
                            }
                        }
                        b"spacing" => {
                            for attr in ce.attributes().flatten() {
                                let val = parse_i8(&attr);
                                match attr.key.as_ref() {
                                    b"hangul" => cs.spacings[0] = val,
                                    b"latin" => cs.spacings[1] = val,
                                    b"hanja" => cs.spacings[2] = val,
                                    b"japanese" => cs.spacings[3] = val,
                                    b"other" => cs.spacings[4] = val,
                                    b"symbol" => cs.spacings[5] = val,
                                    b"user" => cs.spacings[6] = val,
                                    _ => {}
                                }
                            }
                        }
                        b"relSz" => {
                            for attr in ce.attributes().flatten() {
                                let val = parse_u8(&attr);
                                match attr.key.as_ref() {
                                    b"hangul" => cs.relative_sizes[0] = val,
                                    b"latin" => cs.relative_sizes[1] = val,
                                    b"hanja" => cs.relative_sizes[2] = val,
                                    b"japanese" => cs.relative_sizes[3] = val,
                                    b"other" => cs.relative_sizes[4] = val,
                                    b"symbol" => cs.relative_sizes[5] = val,
                                    b"user" => cs.relative_sizes[6] = val,
                                    _ => {}
                                }
                            }
                        }
                        b"offset" => {
                            for attr in ce.attributes().flatten() {
                                let val = parse_i8(&attr);
                                match attr.key.as_ref() {
                                    b"hangul" => cs.char_offsets[0] = val,
                                    b"latin" => cs.char_offsets[1] = val,
                                    b"hanja" => cs.char_offsets[2] = val,
                                    b"japanese" => cs.char_offsets[3] = val,
                                    b"other" => cs.char_offsets[4] = val,
                                    b"symbol" => cs.char_offsets[5] = val,
                                    b"user" => cs.char_offsets[6] = val,
                                    _ => {}
                                }
                            }
                        }
                        b"bold" => cs.bold = true,
                        b"italic" => cs.italic = true,
                        b"underline" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        cs.underline_type = match attr_str(&attr).as_str() {
                                            "BOTTOM" => UnderlineType::Bottom,
                                            "TOP" => UnderlineType::Top,
                                            _ => UnderlineType::None,
                                        };
                                    }
                                    b"color" => {
                                        cs.underline_color = parse_color(&attr);
                                    }
                                    b"shape" => {
                                        // 밑줄 모양 13종 (표 27 선 종류 + 물결선)
                                        cs.underline_shape = match attr_str(&attr).as_str() {
                                            "SOLID" => 0,
                                            "DASH" => 1,
                                            "DOT" => 2,
                                            "DASH_DOT" => 3,
                                            "DASH_DOT_DOT" => 4,
                                            "LONG_DASH" => 5,
                                            "CIRCLE" => 6,
                                            "DOUBLE_SLIM" => 7,
                                            "SLIM_THICK" => 8,
                                            "THICK_SLIM" => 9,
                                            "SLIM_THICK_SLIM" => 10,
                                            "WAVE" => 11,
                                            "DOUBLE_WAVE" => 12,
                                            _ => 0,
                                        };
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"strikeout" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"shape" => {
                                        let val = attr_str(&attr);
                                        // 화이트리스트 방식: 한컴이 실제 렌더링하는
                                        // OWPML LineSym2 값만 취소선으로 인정한다.
                                        // "NONE", "3D" 같은 placeholder 및 알 수 없는
                                        // 값은 fail-closed로 no-strike 처리.
                                        // is_real_strike_shape() 독스트링 참고.
                                        cs.strikethrough = is_real_strike_shape(&val);
                                        cs.strike_shape = match val.as_str() {
                                            "SOLID" => 0,
                                            "DASH" => 1,
                                            "DOT" => 2,
                                            "DASH_DOT" => 3,
                                            "DASH_DOT_DOT" => 4,
                                            "LONG_DASH" => 5,
                                            "CIRCLE" => 6,
                                            "DOUBLE_SLIM" => 7,
                                            "SLIM_THICK" => 8,
                                            "THICK_SLIM" => 9,
                                            "SLIM_THICK_SLIM" => 10,
                                            "WAVE" => 11,
                                            "DOUBLE_WAVE" => 12,
                                            _ => 0,
                                        };
                                    }
                                    b"color" => {
                                        cs.strike_color = parse_color(&attr);
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"outline" => {
                            for attr in ce.attributes().flatten() {
                                if attr.key.as_ref() == b"type" {
                                    let val = attr_str(&attr);
                                    cs.outline_type = match val.as_str() {
                                        "NONE" => 0,
                                        "SOLID" => 1,
                                        "DASH" => 2,
                                        "DOT" => 3,
                                        _ => 0,
                                    };
                                }
                            }
                        }
                        b"shadow" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        let val = attr_str(&attr);
                                        cs.shadow_type = match val.as_str() {
                                            "NONE" => 0,
                                            "DROP" => 1,
                                            "CONTINUOUS" => 2,
                                            _ => 0,
                                        };
                                        cs.attr = (cs.attr & !(0x03 << 11))
                                            | ((cs.shadow_type as u32) << 11);
                                    }
                                    b"color" => cs.shadow_color = parse_color(&attr),
                                    b"offsetX" => cs.shadow_offset_x = parse_i8(&attr),
                                    b"offsetY" => cs.shadow_offset_y = parse_i8(&attr),
                                    _ => {}
                                }
                            }
                        }
                        b"emboss" => {
                            cs.attr |= 1 << 13;
                            cs.emboss = true;
                        }
                        b"engrave" => {
                            cs.attr |= 1 << 14;
                            cs.engrave = true;
                        }
                        b"supscript" => cs.superscript = true,
                        b"subscript" => cs.subscript = true,
                        _ => {}
                    }
                }
                Ok(Event::End(ref ee)) => {
                    let ename = ee.name();
                    if local_name(ename.as_ref()) == b"charPr" {
                        break;
                    }
                }
                Ok(Event::Eof) => break,
                Err(e) => return Err(HwpxError::XmlError(format!("charPr: {}", e))),
                _ => {}
            }
            buf.clear();
        }
    }

    doc_info.char_shapes.push(cs);
    Ok(())
}

// ─── ParaShape ───

fn parse_para_shape(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let mut ps = ParaShape::default();
    // HWPX가 breakNonLatinWord를 생략하면 rhwp 렌더 정책상 한글은 글자 단위로 나눈다.
    ps.attr1 |= 1 << 7;

    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"tabPrIDRef" => ps.tab_def_id = parse_u16(&attr),
            b"condense" => {
                let value = parse_u8(&attr);
                ps.hwpx_condense = Some(value);
                ps.attr1 = (ps.attr1 & !(0x7f << 9)) | (((value as u32) & 0x7f) << 9);
            }
            b"fontLineHeight" => {
                if parse_bool(&attr) {
                    ps.attr1 |= 1 << 22;
                }
            }
            b"snapToGrid" => {
                let value = parse_bool(&attr);
                ps.hwpx_snap_to_grid = Some(value);
                if value {
                    ps.attr1 |= 1 << 8;
                }
            }
            b"suppressLineNumbers" => {
                ps.hwpx_suppress_line_numbers = Some(parse_bool(&attr));
            }
            b"checked" => ps.hwpx_checked = Some(parse_bool(&attr)),
            _ => {}
        }
    }

    if !is_empty_event(e) {
        let mut buf = Vec::new();
        loop {
            match reader.read_event_into(&mut buf) {
                Ok(Event::Start(ref ce)) if local_name(ce.name().as_ref()) == b"margin" => {
                    parse_para_margin_attrs(ce, &mut ps);
                    parse_para_margin_children(reader, &mut ps)?;
                }
                Ok(Event::Empty(ref ce)) | Ok(Event::Start(ref ce)) => {
                    let cname = ce.name();
                    let local = local_name(cname.as_ref());
                    match local {
                        b"align" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"horizontal" => {
                                        ps.alignment = parse_alignment(&attr);
                                        let alignment_bits = match ps.alignment {
                                            Alignment::Justify => 0,
                                            Alignment::Left => 1,
                                            Alignment::Right => 2,
                                            Alignment::Center => 3,
                                            Alignment::Distribute => 4,
                                            Alignment::Split => 5,
                                        };
                                        ps.attr1 =
                                            (ps.attr1 & !(0x07 << 2)) | (alignment_bits << 2);
                                    }
                                    b"vertical" => {
                                        let vertical_bits = match attr_str(&attr).as_str() {
                                            "TOP" => 1,
                                            "CENTER" => 2,
                                            "BOTTOM" => 3,
                                            _ => 0,
                                        };
                                        ps.attr1 =
                                            (ps.attr1 & !(0x03 << 20)) | (vertical_bits << 20);
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"heading" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        let val = attr_str(&attr);
                                        ps.head_type = match val.as_str() {
                                            "OUTLINE" => HeadType::Outline,
                                            "NUMBER" | "NUMBERING" => HeadType::Number,
                                            "BULLET" => HeadType::Bullet,
                                            _ => HeadType::None,
                                        };
                                        ps.attr1 = (ps.attr1 & !(0x03 << 23))
                                            | ((ps.head_type as u32) << 23);
                                    }
                                    b"idRef" => ps.numbering_id = parse_u16(&attr),
                                    b"level" => {
                                        ps.para_level = parse_u8(&attr);
                                        ps.attr1 = (ps.attr1 & !(0x07 << 25))
                                            | (((ps.para_level as u32) & 0x07) << 25);
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"margin" => {
                            parse_para_margin_attrs(ce, &mut ps);
                        }
                        b"lineSpacing" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        let val = attr_str(&attr);
                                        ps.line_spacing_type = match val.as_str() {
                                            "PERCENT" => LineSpacingType::Percent,
                                            "FIXED" => LineSpacingType::Fixed,
                                            "SPACEONLY" | "SPACE_ONLY" => {
                                                LineSpacingType::SpaceOnly
                                            }
                                            "MINIMUM" | "AT_LEAST" => LineSpacingType::Minimum,
                                            _ => LineSpacingType::Percent,
                                        };
                                        ps.attr1 = (ps.attr1 & !0x03)
                                            | match ps.line_spacing_type {
                                                LineSpacingType::Percent => 0,
                                                LineSpacingType::Fixed => 1,
                                                LineSpacingType::SpaceOnly => 2,
                                                LineSpacingType::Minimum => 3,
                                            };
                                    }
                                    b"value" => {
                                        ps.line_spacing = parse_i32(&attr);
                                        ps.line_spacing_v2 = ps.line_spacing.max(0) as u32;
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"border" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"borderFillIDRef" => ps.border_fill_id = parse_u16(&attr),
                                    b"offsetLeft" => ps.border_spacing[0] = parse_i16(&attr),
                                    b"offsetRight" => ps.border_spacing[1] = parse_i16(&attr),
                                    b"offsetTop" => ps.border_spacing[2] = parse_i16(&attr),
                                    b"offsetBottom" => ps.border_spacing[3] = parse_i16(&attr),
                                    b"connect" => {
                                        if parse_bool(&attr) {
                                            ps.attr1 |= 1 << 28;
                                        }
                                    }
                                    b"ignoreMargin" => {
                                        if parse_bool(&attr) {
                                            ps.attr1 |= 1 << 29;
                                        }
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"breakSetting" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"breakLatinWord" => {
                                        let value = match attr_str(&attr).as_str() {
                                            "KEEP_HYPHEN" => 1,
                                            "BREAK_WORD" | "BREAK_ALL" => 2,
                                            _ => 0,
                                        };
                                        ps.attr1 = (ps.attr1 & !(0x03 << 5)) | (value << 5);
                                    }
                                    b"breakNonLatinWord" => match attr_str(&attr).as_str() {
                                        "KEEP_WORD" => ps.attr1 &= !(1 << 7),
                                        "BREAK_WORD" => ps.attr1 |= 1 << 7,
                                        _ => {}
                                    },
                                    b"widowOrphan" => {
                                        if parse_bool(&attr) {
                                            ps.attr1 |= 1 << 16;
                                        }
                                    }
                                    b"keepWithNext" => {
                                        if parse_bool(&attr) {
                                            ps.attr1 |= 1 << 17;
                                        }
                                    }
                                    b"keepLines" => {
                                        if parse_bool(&attr) {
                                            ps.attr1 |= 1 << 18;
                                        }
                                    }
                                    b"pageBreakBefore" => {
                                        if parse_bool(&attr) {
                                            ps.attr1 |= 1 << 19;
                                        }
                                    }
                                    b"lineWrap" => {
                                        ps.hwpx_line_wrap = Some(attr_str(&attr));
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"autoSpacing" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"eAsianEng" => {
                                        if parse_bool(&attr) {
                                            ps.attr2 |= 1 << 4;
                                        }
                                    }
                                    b"eAsianNum" => {
                                        if parse_bool(&attr) {
                                            ps.attr2 |= 1 << 5;
                                        }
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"switch" => {
                            // <switch>/<case>/<default> 네임스페이스 분기 처리
                            // HwpUnitChar case를 우선 적용, 없으면 default 사용
                            parse_para_shape_switch(reader, &mut ps)?;
                        }
                        _ => {}
                    }
                }
                Ok(Event::End(ref ee)) => {
                    let ename = ee.name();
                    if local_name(ename.as_ref()) == b"paraPr" {
                        break;
                    }
                }
                Ok(Event::Eof) => break,
                Err(e) => return Err(HwpxError::XmlError(format!("paraPr: {}", e))),
                _ => {}
            }
            buf.clear();
        }
    }

    doc_info.para_shapes.push(ps);
    Ok(())
}

fn parse_para_margin_attrs(e: &quick_xml::events::BytesStart, ps: &mut ParaShape) {
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"left" => ps.margin_left = parse_i32(&attr),
            b"right" => ps.margin_right = parse_i32(&attr),
            b"indent" => ps.indent = parse_i32(&attr),
            b"prev" => ps.spacing_before = parse_i32(&attr),
            b"next" => ps.spacing_after = parse_i32(&attr),
            _ => {}
        }
    }
}

fn parse_para_margin_children(
    reader: &mut Reader<&[u8]>,
    ps: &mut ParaShape,
) -> Result<(), HwpxError> {
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                let mut value: Option<i32> = None;
                for attr in ce.attributes().flatten() {
                    if attr.key.as_ref() == b"value" {
                        value = Some(parse_i32(&attr));
                    }
                }
                if let Some(v) = value {
                    match local {
                        b"left" => ps.margin_left = v,
                        b"right" => ps.margin_right = v,
                        b"intent" => ps.indent = v,
                        b"prev" => ps.spacing_before = v,
                        b"next" => ps.spacing_after = v,
                        _ => {}
                    }
                }
            }
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                let mut value: Option<i32> = None;
                for attr in ce.attributes().flatten() {
                    if attr.key.as_ref() == b"value" {
                        value = Some(parse_i32(&attr));
                    }
                }
                if let Some(v) = value {
                    match local {
                        b"left" => ps.margin_left = v,
                        b"right" => ps.margin_right = v,
                        b"intent" => ps.indent = v,
                        b"prev" => ps.spacing_before = v,
                        b"next" => ps.spacing_after = v,
                        _ => {}
                    }
                }
                skip_element(reader, ce.name().as_ref())?;
            }
            Ok(Event::End(ref ee)) => {
                let ename = ee.name();
                if local_name(ename.as_ref()) == b"margin" {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("para margin: {}", e))),
            _ => {}
        }
        buf.clear();
    }
    Ok(())
}

/// `<switch>` 내부의 `<case>`/`<default>` 분기에서 margin, lineSpacing을 파싱.
/// HwpUnitChar 네임스페이스 case를 우선 적용한다.
fn parse_para_shape_switch(
    reader: &mut Reader<&[u8]>,
    ps: &mut ParaShape,
) -> Result<(), HwpxError> {
    let mut buf = Vec::new();
    let mut in_hwpunitchar_case = false;
    let mut in_paragraph_case = false;
    let mut in_default = false;
    let mut found_case = false;
    let mut found_heading_case = false;
    // default 값을 임시 저장 (case가 없을 때 폴백)
    let mut def_margin_left: Option<i32> = None;
    let mut def_margin_right: Option<i32> = None;
    let mut def_indent: Option<i32> = None;
    let mut def_prev: Option<i32> = None;
    let mut def_next: Option<i32> = None;
    let mut def_line_spacing_type: Option<LineSpacingType> = None;
    let mut def_line_spacing: Option<i32> = None;
    let mut def_head_type: Option<HeadType> = None;
    let mut def_numbering_id: Option<u16> = None;
    let mut def_para_level: Option<u8> = None;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                match local {
                    b"case" => {
                        // required-namespace 속성 확인
                        let is_hwpunitchar = ce.attributes().flatten().any(|attr| {
                            let val = attr_str(&attr);
                            val.contains("HwpUnitChar")
                        });
                        if is_hwpunitchar {
                            in_hwpunitchar_case = true;
                        }
                        let is_paragraph = ce
                            .attributes()
                            .flatten()
                            .any(|attr| attr_str(&attr).ends_with("/2016/paragraph"));
                        if is_paragraph {
                            in_paragraph_case = true;
                        }
                    }
                    b"default" => {
                        in_default = true;
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref ce)) => {
                let cname = ce.name();
                let local = local_name(cname.as_ref());
                if in_hwpunitchar_case || in_paragraph_case || in_default {
                    match local {
                        b"heading" => {
                            let mut head_type = None;
                            let mut numbering_id = None;
                            let mut para_level = None;
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        head_type = Some(match attr_str(&attr).as_str() {
                                            "OUTLINE" => HeadType::Outline,
                                            "NUMBER" | "NUMBERING" => HeadType::Number,
                                            "BULLET" => HeadType::Bullet,
                                            _ => HeadType::None,
                                        });
                                    }
                                    b"idRef" => numbering_id = Some(parse_u16(&attr)),
                                    b"level" => para_level = Some(parse_u8(&attr)),
                                    _ => {}
                                }
                            }
                            if in_paragraph_case {
                                if let Some(v) = head_type {
                                    ps.head_type = v;
                                }
                                if let Some(v) = numbering_id {
                                    ps.numbering_id = v;
                                }
                                if let Some(v) = para_level {
                                    ps.para_level = v;
                                }
                                found_heading_case = true;
                            } else if in_default {
                                def_head_type = head_type;
                                def_numbering_id = numbering_id;
                                def_para_level = para_level;
                            }
                        }
                        b"margin" | b"intent" | b"left" | b"right" | b"prev" | b"next" => {
                            // margin 하위 요소들: <left value="..." />, <prev value="..." /> 등
                            let tag_name = local;
                            for attr in ce.attributes().flatten() {
                                if attr.key.as_ref() == b"value" {
                                    let val = parse_i32(&attr);
                                    if in_hwpunitchar_case {
                                        // HwpUnitChar 값은 실제 HWPUNIT(1× 스케일)이므로
                                        // HWP 바이너리와 동일한 2× 스케일로 변환
                                        let val2x = val * 2;
                                        match tag_name {
                                            b"left" => ps.margin_left = val2x,
                                            b"right" => ps.margin_right = val2x,
                                            b"intent" => ps.indent = val2x,
                                            b"prev" => ps.spacing_before = val2x,
                                            b"next" => ps.spacing_after = val2x,
                                            _ => {}
                                        }
                                        found_case = true;
                                    } else if in_default {
                                        match tag_name {
                                            b"left" => def_margin_left = Some(val),
                                            b"right" => def_margin_right = Some(val),
                                            b"intent" => def_indent = Some(val),
                                            b"prev" => def_prev = Some(val),
                                            b"next" => def_next = Some(val),
                                            _ => {}
                                        }
                                    }
                                }
                            }
                        }
                        b"lineSpacing" => {
                            let mut ls_type = None;
                            let mut ls_val = None;
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        ls_type = Some(match attr_str(&attr).as_str() {
                                            "PERCENT" => LineSpacingType::Percent,
                                            "FIXED" => LineSpacingType::Fixed,
                                            "SPACEONLY" | "SPACE_ONLY" => {
                                                LineSpacingType::SpaceOnly
                                            }
                                            "MINIMUM" | "AT_LEAST" => LineSpacingType::Minimum,
                                            _ => LineSpacingType::Percent,
                                        });
                                    }
                                    b"value" => ls_val = Some(parse_i32(&attr)),
                                    _ => {}
                                }
                            }
                            if in_hwpunitchar_case {
                                if let Some(t) = ls_type {
                                    ps.line_spacing_type = t;
                                }
                                if let Some(v) = ls_val {
                                    // Fixed/SpaceOnly/Minimum은 HWPUNIT이므로 2× 스케일 변환
                                    let effective_type = ls_type.unwrap_or(ps.line_spacing_type);
                                    ps.line_spacing = match effective_type {
                                        LineSpacingType::Percent => v,
                                        _ => v * 2,
                                    };
                                }
                                found_case = true;
                            } else if in_default {
                                def_line_spacing_type = ls_type;
                                def_line_spacing = ls_val;
                            }
                        }
                        _ => {}
                    }
                }
            }
            Ok(Event::End(ref ee)) => {
                let ename = ee.name();
                let local = local_name(ename.as_ref());
                match local {
                    b"case" => {
                        in_hwpunitchar_case = false;
                        in_paragraph_case = false;
                    }
                    b"default" => {
                        in_default = false;
                    }
                    b"switch" => break,
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => return Err(HwpxError::XmlError(format!("switch: {}", e))),
            _ => {}
        }
        buf.clear();
    }

    // HwpUnitChar case가 없으면 default 값 적용
    if !found_case {
        if let Some(v) = def_margin_left {
            ps.margin_left = v;
        }
        if let Some(v) = def_margin_right {
            ps.margin_right = v;
        }
        if let Some(v) = def_indent {
            ps.indent = v;
        }
        if let Some(v) = def_prev {
            ps.spacing_before = v;
        }
        if let Some(v) = def_next {
            ps.spacing_after = v;
        }
        if let Some(t) = def_line_spacing_type {
            ps.line_spacing_type = t;
        }
        if let Some(v) = def_line_spacing {
            ps.line_spacing = v;
        }
    }

    if !found_heading_case {
        if let Some(v) = def_head_type {
            ps.head_type = v;
        }
        if let Some(v) = def_numbering_id {
            ps.numbering_id = v;
        }
        if let Some(v) = def_para_level {
            ps.para_level = v;
        }
    }
    // HWPX lineSpacing has one authoritative value even when wrapped in hp:switch.
    // Keep the legacy and v2 model fields synchronized so export verification does
    // not treat the equivalent direct form as a semantic change.
    ps.line_spacing_v2 = ps.line_spacing.max(0) as u32;
    ps.attr1 = (ps.attr1 & !0x03)
        | match ps.line_spacing_type {
            LineSpacingType::Percent => 0,
            LineSpacingType::Fixed => 1,
            LineSpacingType::SpaceOnly => 2,
            LineSpacingType::Minimum => 3,
        };
    ps.attr1 = (ps.attr1 & !(0x03 << 23)) | ((ps.head_type as u32) << 23);
    ps.attr1 = (ps.attr1 & !(0x07 << 25)) | (((ps.para_level as u32) & 0x07) << 25);

    Ok(())
}

// ─── Style ───

fn parse_style(e: &quick_xml::events::BytesStart, doc_info: &mut DocInfo) {
    let mut style = Style::default();
    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"name" => style.local_name = attr_str(&attr),
            b"engName" => style.english_name = attr_str(&attr),
            b"type" => {
                let val = attr_str(&attr);
                style.style_type = match val.as_str() {
                    "PARA" | "PARAGRAPH" => 0,
                    "CHAR" | "CHARACTER" => 1,
                    _ => 0,
                };
            }
            b"paraPrIDRef" => style.para_shape_id = parse_u16(&attr),
            b"charPrIDRef" => style.char_shape_id = parse_u16(&attr),
            b"nextStyleIDRef" => style.next_style_id = parse_u8(&attr),
            _ => {}
        }
    }
    doc_info.styles.push(style);
}

// ─── BorderFill ───

fn parse_border_fill(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let mut bf = BorderFill::default();

    if !is_empty_event(e) {
        let mut buf = Vec::new();
        let mut border_idx = 0usize;
        loop {
            match reader.read_event_into(&mut buf) {
                Ok(Event::Empty(ref ce)) | Ok(Event::Start(ref ce)) => {
                    let cname = ce.name();
                    let local = local_name(cname.as_ref());
                    match local {
                        b"leftBorder" | b"rightBorder" | b"topBorder" | b"bottomBorder" => {
                            let idx = match local {
                                b"leftBorder" => 0,
                                b"rightBorder" => 1,
                                b"topBorder" => 2,
                                b"bottomBorder" => 3,
                                _ => {
                                    border_idx += 1;
                                    border_idx - 1
                                }
                            };
                            if idx < 4 {
                                for attr in ce.attributes().flatten() {
                                    match attr.key.as_ref() {
                                        b"type" => {
                                            bf.borders[idx].line_type =
                                                parse_border_line_type(&attr)
                                        }
                                        b"width" => {
                                            bf.borders[idx].width = parse_border_width(&attr)
                                        }
                                        b"color" => bf.borders[idx].color = parse_color(&attr),
                                        _ => {}
                                    }
                                }
                            }
                        }
                        b"diagonal" => {
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        bf.diagonal.diagonal_type =
                                            border_line_type_code(&attr_str(&attr));
                                    }
                                    b"width" => bf.diagonal.width = parse_border_width(&attr),
                                    b"color" => bf.diagonal.color = parse_color(&attr),
                                    _ => {}
                                }
                            }
                        }
                        b"fillBrush" => {
                            // fillBrush 자식 요소를 파싱
                            // Start 이벤트이면 자식을 읽어야 함
                        }
                        b"winBrush" => {
                            bf.fill.fill_type = FillType::Solid;
                            let mut solid = SolidFill::default();
                            solid.pattern_type = -1;
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"faceColor" => solid.background_color = parse_color(&attr),
                                    b"hatchColor" => solid.pattern_color = parse_color(&attr),
                                    b"hatchStyle" => {
                                        solid.pattern_type = match attr_str(&attr).as_str() {
                                            "HORIZONTAL" => 0,
                                            "VERTICAL" => 1,
                                            "SLASH" => 2,
                                            "BACK_SLASH" => 3,
                                            "CROSS" => 4,
                                            "CROSS_DIAGONAL" => 5,
                                            _ => -1,
                                        };
                                    }
                                    b"alpha" => {
                                        let val = attr_str(&attr);
                                        if let Ok(f) = val.parse::<f64>() {
                                            bf.fill.alpha = (f.clamp(0.0, 1.0) * 255.0) as u8;
                                        }
                                    }
                                    _ => {}
                                }
                            }
                            bf.fill.solid = Some(solid);
                        }
                        b"gradation" => {
                            bf.fill.fill_type = FillType::Gradient;
                            let mut grad = GradientFill::default();
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"type" => {
                                        grad.gradient_type = match attr_str(&attr).as_str() {
                                            "RADIAL" => 2,
                                            "CONICAL" => 3,
                                            "SQUARE" => 4,
                                            "LINEAR" => 1,
                                            _ => parse_i16(&attr),
                                        };
                                    }
                                    b"angle" => grad.angle = parse_i16(&attr),
                                    b"centerX" => grad.center_x = parse_i16(&attr),
                                    b"centerY" => grad.center_y = parse_i16(&attr),
                                    b"step" | b"blur" => grad.blur = parse_i16(&attr),
                                    b"stepCenter" => grad.positions.push(parse_i32(&attr)),
                                    b"alpha" => {
                                        let val = attr_str(&attr);
                                        if let Ok(f) = val.parse::<f64>() {
                                            bf.fill.alpha = (f.clamp(0.0, 1.0) * 255.0) as u8;
                                        }
                                    }
                                    _ => {}
                                }
                            }
                            bf.fill.gradient = Some(grad);
                        }
                        b"color" => {
                            // <hh:color value="#RRGGBB"/> — gradation 자식
                            if let Some(ref mut grad) = bf.fill.gradient {
                                for attr in ce.attributes().flatten() {
                                    if attr.key.as_ref() == b"value" {
                                        grad.colors.push(parse_color(&attr));
                                    }
                                }
                            }
                        }
                        b"imgBrush" => {
                            bf.fill.fill_type = FillType::Image;
                            let mut img_fill = ImageFill::default();
                            for attr in ce.attributes().flatten() {
                                match attr.key.as_ref() {
                                    b"mode" => {
                                        img_fill.fill_mode = match attr_str(&attr).as_str() {
                                            "TILE" | "TILE_ALL" => ImageFillMode::TileAll,
                                            "TILE_HORZ_TOP" => ImageFillMode::TileHorzTop,
                                            "TILE_HORZ_BOTTOM" => ImageFillMode::TileHorzBottom,
                                            "TILE_VERT_LEFT" => ImageFillMode::TileVertLeft,
                                            "TILE_VERT_RIGHT" => ImageFillMode::TileVertRight,
                                            "CENTER" => ImageFillMode::Center,
                                            "CENTER_TOP" => ImageFillMode::CenterTop,
                                            "CENTER_BOTTOM" => ImageFillMode::CenterBottom,
                                            "LEFT_CENTER" => ImageFillMode::LeftCenter,
                                            "LEFT_TOP" | "TOP_LEFT_ALIGN" => ImageFillMode::LeftTop,
                                            "LEFT_BOTTOM" => ImageFillMode::LeftBottom,
                                            "RIGHT_CENTER" => ImageFillMode::RightCenter,
                                            "RIGHT_TOP" => ImageFillMode::RightTop,
                                            "RIGHT_BOTTOM" => ImageFillMode::RightBottom,
                                            "FIT" | "FIT_TO_SIZE" | "STRETCH" | "TOTAL" => {
                                                ImageFillMode::FitToSize
                                            }
                                            "ZOOM" => ImageFillMode::None,
                                            _ => ImageFillMode::TileAll,
                                        };
                                    }
                                    _ => {}
                                }
                            }
                            bf.fill.image = Some(img_fill);
                        }
                        b"img" | b"image" => {
                            // imgBrush 내부의 이미지 참조
                            if let Some(ref mut img_fill) = bf.fill.image {
                                for attr in ce.attributes().flatten() {
                                    match attr.key.as_ref() {
                                        b"binaryItemIDRef" => {
                                            let val = attr_str(&attr);
                                            let num: String = val
                                                .chars()
                                                .filter(|c| c.is_ascii_digit())
                                                .collect();
                                            img_fill.bin_data_id = num.parse().unwrap_or(0);
                                        }
                                        b"bright" => img_fill.brightness = parse_i8(&attr),
                                        b"contrast" => img_fill.contrast = parse_i8(&attr),
                                        b"effect" => {
                                            img_fill.effect = match attr_str(&attr).as_str() {
                                                "GRAY_SCALE" => 1,
                                                "BLACK_WHITE" => 2,
                                                _ => 0,
                                            };
                                        }
                                        b"alpha" => {
                                            let val = attr_str(&attr);
                                            if let Ok(f) = val.parse::<f64>() {
                                                bf.fill.alpha = (f.clamp(0.0, 1.0) * 255.0) as u8;
                                            }
                                        }
                                        _ => {}
                                    }
                                }
                            }
                        }
                        b"slash" | b"backSlash" => {}
                        _ => {}
                    }
                }
                Ok(Event::End(ref ee)) => {
                    let ename = ee.name();
                    if local_name(ename.as_ref()) == b"borderFill" {
                        break;
                    }
                }
                Ok(Event::Eof) => break,
                Err(e) => return Err(HwpxError::XmlError(format!("borderFill: {}", e))),
                _ => {}
            }
            buf.clear();
        }
    }

    doc_info.border_fills.push(bf);
    Ok(())
}

// ─── TabDef ───

fn parse_tab_item(ce: &quick_xml::events::BytesStart) -> TabItem {
    let mut item = TabItem::default();
    for attr in ce.attributes().flatten() {
        match attr.key.as_ref() {
            b"pos" => item.position = parse_u32(&attr),
            b"type" => {
                item.tab_type = match attr_str(&attr).as_str() {
                    "LEFT" => 0,
                    "RIGHT" => 1,
                    "CENTER" => 2,
                    "DECIMAL" => 3,
                    _ => 0,
                };
            }
            b"leader" => {
                // HWP fill_type: 0=없음, 1=실선, 2=파선, 3=점선,
                // 4=일점쇄선, 5=이점쇄선, 6=긴파선, 7=원형점선,
                // 8=이중실선, 9=얇고굵은이중선, 10=굵고얇은이중선, 11=삼중선
                // HWPML leader 명칭은 HWP 바이너리 fill_type과 직접 대응
                // "DASH"=점선(3), "DOT"=파선(2) — HWPML 명명이 직관과 반대
                item.fill_type = match attr_str(&attr).as_str() {
                    "NONE" => 0,
                    "SOLID" => 1,
                    "DOT" => 2,          // 파선
                    "DASH" => 3,         // 점선
                    "DASH_DOT" => 4,     // 일점쇄선
                    "DASH_DOT_DOT" => 5, // 이점쇄선
                    "LONG_DASH" => 6,    // 긴파선
                    "CIRCLE" => 7,       // 원형점선
                    "DOUBLE_LINE" => 8,  // 이중실선
                    "THIN_THICK" => 9,   // 얇고 굵은 이중선
                    "THICK_THIN" => 10,  // 굵고 얇은 이중선
                    "TRIM" => 11,        // 얇고 굵고 얇은 삼중선
                    _ => 0,
                };
            }
            _ => {}
        }
    }
    item
}

fn parse_tab_def(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let mut td = TabDef::default();

    for attr in e.attributes().flatten() {
        match attr.key.as_ref() {
            b"autoTabLeft" => {
                td.auto_tab_left = attr_str(&attr) == "1";
                if td.auto_tab_left {
                    td.attr |= 0x01;
                }
            }
            b"autoTabRight" => {
                td.auto_tab_right = attr_str(&attr) == "1";
                if td.auto_tab_right {
                    td.attr |= 0x02;
                }
            }
            _ => {}
        }
    }

    if !is_empty_event(e) {
        let mut buf = Vec::new();
        let mut in_hwpunitchar_case = false;
        let mut in_default = false;
        let mut found_case = false;
        let mut default_tabs: Vec<TabItem> = Vec::new();
        loop {
            match reader.read_event_into(&mut buf) {
                Ok(Event::Start(ref ce)) => {
                    let cname = ce.name();
                    let local = local_name(cname.as_ref());
                    match local {
                        b"case" => {
                            let is_hwpunitchar = ce
                                .attributes()
                                .flatten()
                                .any(|attr| attr_str(&attr).contains("HwpUnitChar"));
                            if is_hwpunitchar {
                                in_hwpunitchar_case = true;
                            }
                        }
                        b"default" => {
                            in_default = true;
                        }
                        _ => {}
                    }
                }
                Ok(Event::Empty(ref ce)) => {
                    let cname = ce.name();
                    let local = local_name(cname.as_ref());
                    if local == b"tabItem" {
                        let mut item = parse_tab_item(ce);
                        if in_hwpunitchar_case {
                            // HwpUnitChar 값은 실제 HWPUNIT(1× 스케일)이므로
                            // HWP 바이너리와 동일한 2× 스케일로 변환
                            item.position *= 2;
                            td.tabs.push(item);
                            found_case = true;
                        } else if in_default {
                            // default 값은 이미 2× 스케일
                            default_tabs.push(item);
                        } else {
                            // switch 바깥의 직접 tabItem (단위 불명, 그대로 사용)
                            td.tabs.push(item);
                        }
                    }
                }
                Ok(Event::End(ref ee)) => {
                    let ename = ee.name();
                    let local = local_name(ename.as_ref());
                    match local {
                        b"case" => {
                            in_hwpunitchar_case = false;
                        }
                        b"default" => {
                            in_default = false;
                        }
                        b"tabPr" => break,
                        _ => {}
                    }
                }
                Ok(Event::Eof) => break,
                Err(e) => return Err(HwpxError::XmlError(format!("tabPr: {}", e))),
                _ => {}
            }
            buf.clear();
        }
        // HwpUnitChar case가 없으면 default 값 적용
        if !found_case && !default_tabs.is_empty() {
            td.tabs = default_tabs;
        }
    }

    doc_info.tab_defs.push(td);
    Ok(())
}

// ─── Numbering ───

fn parse_numbering(
    e: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let mut num = Numbering::default();

    for attr in e.attributes().flatten() {
        if attr.key.as_ref() == b"start" {
            num.start_number = parse_u16(&attr);
        }
    }

    if !is_empty_event(e) {
        let mut buf = Vec::new();
        loop {
            match reader.read_event_into(&mut buf) {
                Ok(Event::Empty(ref ce)) if local_name(ce.name().as_ref()) == b"paraHead" => {
                    let (level, head, start, format_str) = parse_numbering_head_attrs(ce);
                    store_numbering_head(&mut num, level, head, start, format_str);
                }
                Ok(Event::Start(ref ce)) if local_name(ce.name().as_ref()) == b"paraHead" => {
                    let (level, head, start, mut format_str) = parse_numbering_head_attrs(ce);
                    format_str.push_str(&read_numbering_head_text(reader)?);
                    store_numbering_head(&mut num, level, head, start, format_str);
                }
                Ok(Event::End(ref ee)) => {
                    let ename = ee.name();
                    if local_name(ename.as_ref()) == b"numbering" {
                        break;
                    }
                }
                Ok(Event::Eof) => break,
                Err(e) => return Err(HwpxError::XmlError(format!("numbering: {}", e))),
                _ => {}
            }
            buf.clear();
        }
    }

    doc_info.numberings.push(num);
    Ok(())
}

fn parse_numbering_head_attrs(
    element: &quick_xml::events::BytesStart,
) -> (usize, NumberingHead, u32, String) {
    let mut level = 0usize;
    let mut start = 0u32;
    let mut head = NumberingHead::default();
    let mut format_str = String::new();

    for attr in element.attributes().flatten() {
        match attr.key.as_ref() {
            b"level" => level = parse_u32(&attr) as usize,
            b"start" => start = parse_u32(&attr),
            b"align" => {
                head.attr = (head.attr & !0x03)
                    | match attr_str(&attr).as_str() {
                        "CENTER" => 1,
                        "RIGHT" => 2,
                        _ => 0,
                    };
            }
            b"useInstWidth" => {
                if parse_bool(&attr) {
                    head.attr |= 1 << 2;
                }
            }
            b"autoIndent" => {
                if parse_bool(&attr) {
                    head.attr |= 1 << 3;
                }
            }
            b"textOffsetType" => {
                if attr_str(&attr) != "PERCENT" {
                    head.attr |= 1 << 4;
                }
            }
            b"widthAdjust" => head.width_adjust = parse_i16(&attr),
            b"textOffset" => head.text_distance = parse_i16(&attr),
            b"text" => format_str = attr_str(&attr),
            b"numFormat" => {
                head.number_format = parse_numbering_format_code(&attr_str(&attr));
                head.attr =
                    (head.attr & !(0x0f << 5)) | (((head.number_format as u32) & 0x0f) << 5);
            }
            b"charPrIDRef" => head.char_shape_id = parse_u32(&attr),
            _ => {}
        }
    }

    (level, head, start, format_str)
}

fn store_numbering_head(
    numbering: &mut Numbering,
    level: usize,
    head: NumberingHead,
    start: u32,
    format_str: String,
) {
    if level == 0 || level > 7 {
        return;
    }
    numbering.heads[level - 1] = head;
    numbering.level_start_numbers[level - 1] = start;
    numbering.level_formats[level - 1] = format_str;
}

fn read_numbering_head_text(reader: &mut Reader<&[u8]>) -> Result<String, HwpxError> {
    let mut text = String::new();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Text(value)) => {
                let decoded = value.decode().unwrap_or_default();
                match unescape(&decoded) {
                    Ok(unescaped) => text.push_str(&unescaped),
                    Err(_) => text.push_str(&decoded),
                }
            }
            Ok(Event::CData(value)) => text.push_str(&value.decode().unwrap_or_default()),
            Ok(Event::End(end)) if local_name(end.name().as_ref()) == b"paraHead" => break,
            Ok(Event::Eof) => {
                return Err(HwpxError::XmlError(
                    "numbering paraHead: unexpected EOF".to_string(),
                ));
            }
            Err(error) => {
                return Err(HwpxError::XmlError(format!("numbering paraHead: {error}")));
            }
            _ => {}
        }
        buf.clear();
    }
    Ok(text)
}

fn parse_numbering_format_code(value: &str) -> u8 {
    match value {
        "DIGIT" => 0,
        "CIRCLED_DIGIT" | "CIRCLE_DIGIT" => 1,
        "ROMAN_CAPITAL" => 2,
        "ROMAN_SMALL" => 3,
        "LATIN_CAPITAL" => 4,
        "LATIN_SMALL" => 5,
        "CIRCLED_LATIN_CAPITAL" => 6,
        "CIRCLED_LATIN_SMALL" => 7,
        "HANGUL_SYLLABLE" | "HANGUL" => 8,
        "CIRCLED_HANGUL_SYLLABLE" => 9,
        "HANGUL_JAMO" => 10,
        "CIRCLED_HANGUL_JAMO" => 11,
        "HANGUL_DIGIT" => 12,
        "HANJA_DIGIT" | "HANJA" => 13,
        "CIRCLED_HANJA_DIGIT" => 14,
        "HANJA_GAP_EUL" => 15,
        _ => value.parse().unwrap_or(0),
    }
}

// ─── Bullet ───

fn parse_bullet(
    element: &quick_xml::events::BytesStart,
    reader: &mut Reader<&[u8]>,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let mut bullet = parse_bullet_attrs(element)?;
    let mut buf = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Empty(ref child)) if local_name(child.name().as_ref()) == b"paraHead" => {
                apply_bullet_head(&mut bullet, child);
            }
            Ok(Event::Start(ref child)) if local_name(child.name().as_ref()) == b"paraHead" => {
                apply_bullet_head(&mut bullet, child);
                let _ = read_numbering_head_text(reader)?;
            }
            Ok(Event::Empty(ref child)) | Ok(Event::Start(ref child))
                if local_name(child.name().as_ref()) == b"img" =>
            {
                return Err(HwpxError::ConversionError(
                    "이미지 글머리표는 손실 없이 편집 저장할 수 없습니다".to_string(),
                ));
            }
            Ok(Event::End(ref end)) if local_name(end.name().as_ref()) == b"bullet" => break,
            Ok(Event::Eof) => {
                return Err(HwpxError::XmlError("bullet: unexpected EOF".to_string()));
            }
            Err(error) => return Err(HwpxError::XmlError(format!("bullet: {error}"))),
            _ => {}
        }
        buf.clear();
    }

    doc_info.bullets.push(bullet);
    doc_info.bullet_count = doc_info.bullets.len() as u32;
    Ok(())
}

fn parse_empty_bullet(
    element: &quick_xml::events::BytesStart,
    doc_info: &mut DocInfo,
) -> Result<(), HwpxError> {
    let bullet = parse_bullet_attrs(element)?;
    doc_info.bullets.push(bullet);
    doc_info.bullet_count = doc_info.bullets.len() as u32;
    Ok(())
}

fn parse_bullet_attrs(element: &quick_xml::events::BytesStart) -> Result<Bullet, HwpxError> {
    let mut bullet = Bullet::default();
    for attr in element.attributes().flatten() {
        match attr.key.as_ref() {
            b"char" => {
                bullet.bullet_char = attr_str(&attr).chars().next().unwrap_or('\0');
            }
            b"checkedChar" => {
                bullet.check_bullet_char = attr_str(&attr).chars().next().unwrap_or('\0');
            }
            b"useImage" if parse_bool(&attr) => {
                return Err(HwpxError::ConversionError(
                    "이미지 글머리표는 손실 없이 편집 저장할 수 없습니다".to_string(),
                ));
            }
            _ => {}
        }
    }
    Ok(bullet)
}

fn apply_bullet_head(bullet: &mut Bullet, element: &quick_xml::events::BytesStart) {
    let (_, head, _, _) = parse_numbering_head_attrs(element);
    bullet.attr = head.attr;
    bullet.width_adjust = head.width_adjust;
    bullet.text_distance = head.text_distance;
    bullet.char_shape_id = head.char_shape_id;
}

// ─── 유틸리티 함수 (header 전용) ───

fn is_empty_event(_e: &quick_xml::events::BytesStart) -> bool {
    // quick-xml의 Event::Empty vs Event::Start 구분으로 판단
    // 호출측에서 Empty/Start 구분 없이 패턴 매칭하므로 항상 false 반환
    // (자식 파싱 루프가 End 태그에서 break하므로 안전)
    false
}

fn parse_alignment(attr: &quick_xml::events::attributes::Attribute) -> Alignment {
    match attr_str(attr).as_str() {
        "JUSTIFY" => Alignment::Justify,
        "LEFT" => Alignment::Left,
        "RIGHT" => Alignment::Right,
        "CENTER" => Alignment::Center,
        "DISTRIBUTE" => Alignment::Distribute,
        _ => Alignment::Justify,
    }
}

fn parse_border_line_type(attr: &quick_xml::events::attributes::Attribute) -> BorderLineType {
    match attr_str(attr).as_str() {
        "NONE" => BorderLineType::None,
        "SOLID" => BorderLineType::Solid,
        "DASH" => BorderLineType::Dash,
        "DOT" => BorderLineType::Dot,
        "DASH_DOT" => BorderLineType::DashDot,
        "DASH_DOT_DOT" => BorderLineType::DashDotDot,
        "LONG_DASH" => BorderLineType::LongDash,
        "CIRCLE" => BorderLineType::Circle,
        "DOUBLE_SLIM" | "DOUBLE" => BorderLineType::Double,
        "SLIM_THICK" => BorderLineType::ThinThickDouble,
        "THICK_SLIM" => BorderLineType::ThickThinDouble,
        "SLIM_THICK_SLIM" => BorderLineType::ThinThickThinTriple,
        "WAVE" => BorderLineType::Wave,
        "DOUBLE_WAVE" => BorderLineType::DoubleWave,
        _ => BorderLineType::Solid,
    }
}

fn border_line_type_code(value: &str) -> u8 {
    match value {
        "NONE" => 0,
        "SOLID" => 1,
        "DASH" => 2,
        "DOT" => 3,
        "DASH_DOT" => 4,
        "DASH_DOT_DOT" => 5,
        "LONG_DASH" => 6,
        "CIRCLE" => 7,
        "DOUBLE_SLIM" | "DOUBLE" => 8,
        "SLIM_THICK" => 9,
        "THICK_SLIM" => 10,
        "SLIM_THICK_SLIM" => 11,
        "WAVE" => 12,
        "DOUBLE_WAVE" => 13,
        "THICK3D" => 14,
        "THICKREV3D" => 15,
        "3D" => 16,
        "REV3D" => 17,
        _ => value.parse().unwrap_or(0),
    }
}

fn parse_border_width(attr: &quick_xml::events::attributes::Attribute) -> u8 {
    let s = attr_str(attr);
    let mm: f64 = s
        .split_whitespace()
        .next()
        .and_then(|v| v.parse().ok())
        .unwrap_or(0.12);
    const WIDTHS_MM: [f64; 16] = [
        0.1, 0.12, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.7, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0,
    ];
    WIDTHS_MM
        .iter()
        .enumerate()
        .min_by(|(_, left), (_, right)| {
            ((*left - mm).abs())
                .partial_cmp(&(*right - mm).abs())
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .map(|(index, _)| index as u8)
        .unwrap_or(1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_color_rgb() {
        let attr_data = b"#FF0000";
        // 빨강: RRGGBB → 0x000000FF (BBGGRR)
        let xml = r##"<e color="#FF0000"/>"##.to_string();
        let mut reader = Reader::from_str(&xml);
        let mut buf = Vec::new();
        if let Ok(Event::Empty(ref e)) = reader.read_event_into(&mut buf) {
            for attr in e.attributes().flatten() {
                if attr.key.as_ref() == b"color" {
                    assert_eq!(parse_color(&attr), 0x000000FF);
                }
            }
        }
    }

    #[test]
    fn test_parse_color_none() {
        let xml = r#"<e color="none"/>"#;
        let mut reader = Reader::from_str(xml);
        let mut buf = Vec::new();
        if let Ok(Event::Empty(ref e)) = reader.read_event_into(&mut buf) {
            for attr in e.attributes().flatten() {
                if attr.key.as_ref() == b"color" {
                    assert_eq!(parse_color(&attr), 0xFFFFFFFF);
                }
            }
        }
    }

    #[test]
    fn test_parse_alignment() {
        let xml = r#"<e horizontal="CENTER"/>"#;
        let mut reader = Reader::from_str(xml);
        let mut buf = Vec::new();
        if let Ok(Event::Empty(ref e)) = reader.read_event_into(&mut buf) {
            for attr in e.attributes().flatten() {
                if attr.key.as_ref() == b"horizontal" {
                    assert_eq!(parse_alignment(&attr), Alignment::Center);
                }
            }
        }
    }

    #[test]
    fn test_parse_border_width_uses_hwp_width_indices() {
        let xml = r#"<e thin="0.12 mm" title="1.0 mm" heavy="2.0 mm"/>"#;
        let mut reader = Reader::from_str(xml);
        let mut buf = Vec::new();
        if let Ok(Event::Empty(ref e)) = reader.read_event_into(&mut buf) {
            for attr in e.attributes().flatten() {
                match attr.key.as_ref() {
                    b"thin" => assert_eq!(parse_border_width(&attr), 1),
                    b"title" => assert_eq!(parse_border_width(&attr), 10),
                    b"heavy" => assert_eq!(parse_border_width(&attr), 12),
                    _ => {}
                }
            }
        }
    }

    #[test]
    fn test_is_real_strike_shape_valid_shapes() {
        // OWPML LineSym2 전체 — 모두 true
        for shape in &[
            "SOLID",
            "DASH",
            "DOT",
            "DASH_DOT",
            "DASH_DOT_DOT",
            "LONG_DASH",
            "CIRCLE",
            "DOUBLE_SLIM",
            "SLIM_THICK",
            "THICK_SLIM",
            "SLIM_THICK_SLIM",
            "WAVE",
            "DOUBLE_WAVE",
        ] {
            assert!(
                is_real_strike_shape(shape),
                "{} should be a real strike shape",
                shape
            );
        }
    }

    #[test]
    fn test_is_real_strike_shape_placeholder_none() {
        assert!(!is_real_strike_shape("NONE"));
    }

    #[test]
    fn test_is_real_strike_shape_placeholder_3d() {
        // 한컴 익스포터의 대표 placeholder — 본문 전체가 취소선으로 찍히던 버그
        assert!(!is_real_strike_shape("3D"));
    }

    #[test]
    fn test_is_real_strike_shape_unknown_fail_closed() {
        // 미래에 한컴이 추가할 수 있는 placeholder. 블랙리스트였다면 true로
        // 오인식되어 본문에 취소선이 그려질 것이다. 화이트리스트는 false.
        assert!(!is_real_strike_shape("4D"));
        assert!(!is_real_strike_shape("Ghost"));
        assert!(!is_real_strike_shape(""));
        assert!(!is_real_strike_shape("solid")); // 대소문자 구분
    }

    #[test]
    fn test_parse_para_break_non_latin_word_defaults_to_character() {
        let xml = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head">
          <hh:paraPr>
            <hh:breakSetting widowOrphan="0"/>
          </hh:paraPr>
        </hh:head>"#;

        let (doc_info, _) = parse_hwpx_header(xml).unwrap();
        assert_eq!((doc_info.para_shapes[0].attr1 >> 7) & 1, 1);
    }

    #[test]
    fn test_parse_para_break_non_latin_word_keep_word() {
        let xml = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head">
          <hh:paraPr>
            <hh:breakSetting breakNonLatinWord="KEEP_WORD"/>
          </hh:paraPr>
        </hh:head>"#;

        let (doc_info, _) = parse_hwpx_header(xml).unwrap();
        assert_eq!((doc_info.para_shapes[0].attr1 >> 7) & 1, 0);
    }

    #[test]
    fn test_parse_para_break_non_latin_word_break_word() {
        let xml = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head">
          <hh:paraPr>
            <hh:breakSetting breakNonLatinWord="BREAK_WORD"/>
          </hh:paraPr>
        </hh:head>"#;

        let (doc_info, _) = parse_hwpx_header(xml).unwrap();
        assert_eq!((doc_info.para_shapes[0].attr1 >> 7) & 1, 1);
    }

    #[test]
    fn test_parse_para_shape_preserves_extended_save_fields() {
        let xml = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head">
          <hh:paraPr id="0" tabPrIDRef="3" condense="17" fontLineHeight="1"
              snapToGrid="0" suppressLineNumbers="1" checked="1">
            <hh:align horizontal="CENTER" vertical="BOTTOM"/>
            <hh:heading type="BULLET" idRef="5" level="6"/>
            <hh:breakSetting breakLatinWord="KEEP_HYPHEN" breakNonLatinWord="BREAK_WORD"
              widowOrphan="1" keepWithNext="1" keepLines="1" pageBreakBefore="1"
              lineWrap="SQUEEZE"/>
            <hh:autoSpacing eAsianEng="1" eAsianNum="1"/>
            <hh:lineSpacing type="FIXED" value="1200"/>
            <hh:border borderFillIDRef="7" offsetLeft="1" offsetRight="2"
              offsetTop="3" offsetBottom="4" connect="1" ignoreMargin="1"/>
          </hh:paraPr>
        </hh:head>"#;

        let (doc_info, _) = parse_hwpx_header(xml).unwrap();
        let ps = &doc_info.para_shapes[0];
        assert_eq!(ps.hwpx_condense, Some(17));
        assert_eq!(ps.hwpx_snap_to_grid, Some(false));
        assert_eq!(ps.hwpx_suppress_line_numbers, Some(true));
        assert_eq!(ps.hwpx_checked, Some(true));
        assert_eq!(ps.hwpx_line_wrap.as_deref(), Some("SQUEEZE"));
        assert_eq!((ps.attr1 >> 2) & 0x07, 3);
        assert_eq!((ps.attr1 >> 5) & 0x03, 1);
        assert_eq!((ps.attr1 >> 7) & 0x01, 1);
        assert_eq!((ps.attr1 >> 16) & 0x0f, 0x0f);
        assert_eq!((ps.attr1 >> 20) & 0x03, 3);
        assert_eq!((ps.attr1 >> 22) & 0x01, 1);
        assert_eq!((ps.attr1 >> 28) & 0x03, 3);
        assert_eq!((ps.attr2 >> 4) & 0x03, 3);
        let raw = ps.raw_hwpx_xml.as_deref().expect("raw paraPr");
        assert!(raw.starts_with("<hh:paraPr"));
        assert!(raw.contains("condense=\"17\""));
        assert!(raw.ends_with("</hh:paraPr>"));
    }

    #[test]
    fn test_parse_para_shape_switch_prefers_extended_heading_case() {
        let xml = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head" xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">
          <hh:paraPr id="0">
            <hp:switch>
              <hp:case hp:required-namespace="http://www.hancom.co.kr/hwpml/2016/paragraph">
                <hh:heading type="OUTLINE" idRef="4" level="9"/>
              </hp:case>
              <hp:default><hh:heading type="NONE" idRef="0" level="0"/></hp:default>
            </hp:switch>
          </hh:paraPr>
        </hh:head>"#;

        let (doc_info, _) = parse_hwpx_header(xml).unwrap();
        let ps = &doc_info.para_shapes[0];
        assert_eq!(ps.head_type, HeadType::Outline);
        assert_eq!(ps.numbering_id, 4);
        assert_eq!(ps.para_level, 9);
    }

    #[test]
    fn test_parse_para_shape_switch_synchronizes_line_spacing_versions() {
        let xml = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head" xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">
          <hh:paraPr id="0">
            <hp:switch>
              <hp:case hp:required-namespace="http://www.hancom.co.kr/hwpml/2016/HwpUnitChar">
                <hh:lineSpacing type="PERCENT" value="160" unit="HWPUNIT"/>
              </hp:case>
              <hp:default>
                <hh:lineSpacing type="PERCENT" value="160" unit="HWPUNIT"/>
              </hp:default>
            </hp:switch>
          </hh:paraPr>
        </hh:head>"#;

        let (doc_info, _) = parse_hwpx_header(xml).unwrap();
        let ps = &doc_info.para_shapes[0];
        assert_eq!(ps.line_spacing, 160);
        assert_eq!(ps.line_spacing_v2, 160);
    }
}
