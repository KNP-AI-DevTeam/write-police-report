//! Contents/header.xml — DocInfo 리소스 테이블 동적 직렬화.
//!
//! Stage 1 (#182): IR의 `doc_info` 에 담긴 리소스를 역방향으로 HWPX XML로 출력한다.
//! IR이 비어있으면 해당 섹션도 비어있게 출력한다 (IR에 없는 리소스를 자동 생성하지 않음).
//!
//! 속성·자식 순서는 한컴 OWPML 공식 구현(hancom-io/hwpx-owpml-model, Apache 2.0)의
//! `Class/Head/*.cpp` 파일 `WriteElement()`, `InitMap()` 을 기준으로 맞춘다.
//!
//! ## 범위
//!
//! - 1단계 목표: 기존 HWPX 문서를 parse→serialize 했을 때 한컴2020이 온전히 다시 연다
//! - 완전히 새 빈 문서 생성은 1단계 범위 밖 (기본값 채우기 로직 없음)

use std::borrow::Cow;
use std::collections::HashSet;
use std::io::Write;
use std::ops::Range;

use quick_xml::events::Event;
use quick_xml::{Reader, Writer};

use crate::model::document::{DocInfo, DocProperties, Document};
use crate::model::style::{
    Alignment, BorderFill, BorderLine, BorderLineType, Bullet, CharShape, DiagonalLine, Fill,
    FillType, Font, GradientFill, HeadType, ImageFill, ImageFillMode, LineSpacingType, Numbering,
    ParaShape, SolidFill, Style, TabDef,
};
use crate::model::ColorRef;

use super::canonical_defaults::FONTFACE_LANG_NAMES;
use super::context::SerializeContext;
use super::utils::{empty_tag, end_tag, start_tag_attrs, write_xml_decl};
use super::SerializeError;

/// `header.xml` 바이트 생성. Stage 1 진입점.
pub fn write_header(doc: &Document, ctx: &SerializeContext) -> Result<Vec<u8>, SerializeError> {
    let mut w: Writer<Vec<u8>> = Writer::new(Vec::new());
    write_xml_decl(&mut w)?;

    // <hh:head> 루트 + 전체 네임스페이스 (parser가 기대하는 접두어 모두 선언)
    let sec_cnt = doc.doc_properties.section_count.max(1).to_string();
    let mut root_attributes = default_root_attributes();
    if let Some(package) = &doc.hwpx_package {
        let mut known = root_attributes
            .iter()
            .map(|(key, _)| key.clone())
            .collect::<HashSet<_>>();
        for (key, value) in &package.header_preservation.root_attributes {
            if key != "version" && key != "secCnt" && known.insert(key.clone()) {
                root_attributes.push((key.clone(), value.clone()));
            }
        }
    }
    root_attributes.push(("version".to_string(), "1.2".to_string()));
    root_attributes.push(("secCnt".to_string(), sec_cnt));
    let root_attribute_refs = root_attributes
        .iter()
        .map(|(key, value)| (key.as_str(), value.as_str()))
        .collect::<Vec<_>>();
    start_tag_attrs(&mut w, "hh:head", &root_attribute_refs)?;

    write_begin_num(&mut w, &doc.doc_properties)?;

    // <hh:refList>: 모든 리소스 테이블을 감싸는 컨테이너
    super::utils::start_tag(&mut w, "hh:refList")?;
    write_fontfaces(&mut w, &doc.doc_info)?;
    write_border_fills(&mut w, &doc.doc_info, ctx)?;
    write_char_properties(&mut w, &doc.doc_info, ctx)?;
    write_tab_properties(&mut w, &doc.doc_info)?;
    write_numberings(&mut w, &doc.doc_info)?;
    write_bullets(&mut w, &doc.doc_info)?;
    write_para_properties(&mut w, &doc.doc_info, ctx)?;
    write_styles(&mut w, &doc.doc_info, ctx)?;
    if let Some(package) = &doc.hwpx_package {
        for element in &package.header_preservation.ref_list_elements {
            w.get_mut()
                .write_all(element)
                .map_err(|error| SerializeError::XmlError(error.to_string()))?;
        }
    }
    end_tag(&mut w, "hh:refList")?;

    let preserved_elements = doc
        .hwpx_package
        .as_ref()
        .map(|package| package.header_preservation.top_level_elements.as_slice())
        .unwrap_or_default();
    if preserved_elements.is_empty() {
        write_compatible_document(&mut w)?;
        write_doc_option(&mut w)?;
        write_track_change_config(&mut w)?;
    } else {
        for element in preserved_elements {
            w.get_mut()
                .write_all(element)
                .map_err(|error| SerializeError::XmlError(error.to_string()))?;
        }
    }

    end_tag(&mut w, "hh:head")?;
    Ok(w.into_inner())
}

fn default_root_attributes() -> Vec<(String, String)> {
    [
        ("xmlns:ha", "http://www.hancom.co.kr/hwpml/2011/app"),
        ("xmlns:hp", "http://www.hancom.co.kr/hwpml/2011/paragraph"),
        ("xmlns:hp10", "http://www.hancom.co.kr/hwpml/2016/paragraph"),
        (
            "xmlns:hwpunitchar",
            "http://www.hancom.co.kr/hwpml/2016/HwpUnitChar",
        ),
        ("xmlns:hs", "http://www.hancom.co.kr/hwpml/2011/section"),
        ("xmlns:hc", "http://www.hancom.co.kr/hwpml/2011/core"),
        ("xmlns:hh", "http://www.hancom.co.kr/hwpml/2011/head"),
        ("xmlns:hhs", "http://www.hancom.co.kr/hwpml/2011/history"),
        ("xmlns:hm", "http://www.hancom.co.kr/hwpml/2011/master-page"),
        ("xmlns:dc", "http://purl.org/dc/elements/1.1/"),
        ("xmlns:opf", "http://www.idpf.org/2007/opf/"),
        ("xmlns:epub", "http://www.idpf.org/2007/ops"),
        (
            "xmlns:ooxmlchart",
            "http://www.hancom.co.kr/hwpml/2016/ooxmlchart",
        ),
        ("xmlns:hpf", "http://www.hancom.co.kr/schema/2011/hpf"),
        (
            "xmlns:config",
            "urn:oasis:names:tc:opendocument:xmlns:config:1.0",
        ),
    ]
    .into_iter()
    .map(|(key, value)| (key.to_string(), value.to_string()))
    .collect()
}

// =====================================================================
// <hh:beginNum>
// =====================================================================
fn write_begin_num<W: Write>(
    w: &mut Writer<W>,
    props: &DocProperties,
) -> Result<(), SerializeError> {
    empty_tag(
        w,
        "hh:beginNum",
        &[
            ("page", &props.page_start_num.max(1).to_string()),
            ("footnote", &props.footnote_start_num.max(1).to_string()),
            ("endnote", &props.endnote_start_num.max(1).to_string()),
            ("pic", &props.picture_start_num.max(1).to_string()),
            ("tbl", &props.table_start_num.max(1).to_string()),
            ("equation", &props.equation_start_num.max(1).to_string()),
        ],
    )
}

// =====================================================================
// <hh:fontfaces> — 7 언어 그룹
// =====================================================================
fn write_fontfaces<W: Write>(w: &mut Writer<W>, doc_info: &DocInfo) -> Result<(), SerializeError> {
    // IR의 font_faces는 항상 7개 언어 그룹을 유지한다고 기대하나,
    // 비어있거나 크기가 다를 수 있으므로 안전하게 처리.
    let groups: Vec<&Vec<Font>> = (0..7)
        .map(|i| doc_info.font_faces.get(i).unwrap_or(&EMPTY_FONT_VEC))
        .collect();

    let item_cnt = groups.iter().filter(|g| !g.is_empty()).count();
    if item_cnt == 0 {
        return Ok(());
    }

    start_tag_attrs(
        w,
        "hh:fontfaces",
        &[(
            "itemCnt",
            &groups.iter().filter(|g| !g.is_empty()).count().to_string(),
        )],
    )?;
    for (lang_idx, fonts) in groups.iter().enumerate() {
        if fonts.is_empty() {
            continue;
        }
        let lang = FONTFACE_LANG_NAMES[lang_idx];
        start_tag_attrs(
            w,
            "hh:fontface",
            &[("lang", lang), ("fontCnt", &fonts.len().to_string())],
        )?;
        for (id, font) in fonts.iter().enumerate() {
            if let Some(raw) = &font.raw_hwpx_xml {
                w.get_mut().write_all(raw.as_bytes()).map_err(|e| {
                    SerializeError::XmlError(format!("font 원본 XML 쓰기 실패: {e}"))
                })?;
            } else {
                empty_tag(
                    w,
                    "hh:font",
                    &[
                        ("id", &id.to_string()),
                        ("face", &font.name),
                        ("type", font_type_str(font.alt_type)),
                        ("isEmbedded", "0"),
                    ],
                )?;
            }
        }
        end_tag(w, "hh:fontface")?;
    }
    end_tag(w, "hh:fontfaces")?;
    Ok(())
}

static EMPTY_FONT_VEC: Vec<Font> = Vec::new();

fn font_type_str(alt_type: u8) -> &'static str {
    match alt_type {
        1 => "TTF",
        2 => "HFT",
        _ => "TTF", // 기본: TTF (한컴 샘플 관찰값)
    }
}

// =====================================================================
// <hh:borderFills>
// =====================================================================
fn write_border_fills<W: Write>(
    w: &mut Writer<W>,
    doc_info: &DocInfo,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    let _ = ctx;
    if doc_info.border_fills.is_empty() {
        return Ok(());
    }
    start_tag_attrs(
        w,
        "hh:borderFills",
        &[("itemCnt", &doc_info.border_fills.len().to_string())],
    )?;
    // HWPX borderFill의 id는 1부터 시작 (관찰값: ref_empty.hwpx).
    // 그러나 rhwp parser는 인덱스 기반으로 저장하므로 id는 배열 인덱스 그대로 사용.
    for (idx, bf) in doc_info.border_fills.iter().enumerate() {
        write_border_fill(w, idx as u16, bf, ctx)?;
    }
    end_tag(w, "hh:borderFills")?;
    Ok(())
}

fn write_border_fill<W: Write>(
    w: &mut Writer<W>,
    id: u16,
    bf: &BorderFill,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    if let Some(raw) = &bf.raw_hwpx_xml {
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("borderFill 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    // 속성 순서 (BorderFillType.cpp:64-68): id, threeD, shadow, centerLine, breakCellSeparateLine
    start_tag_attrs(
        w,
        "hh:borderFill",
        &[
            ("id", &(id + 1).to_string()), // HWPX 관찰: id는 1-based
            ("threeD", "0"),
            ("shadow", "0"),
            ("centerLine", "NONE"),
            ("breakCellSeparateLine", "0"),
        ],
    )?;

    // 자식 순서 (BorderFillType.cpp:51-58):
    // slash, backSlash, leftBorder, rightBorder, topBorder, bottomBorder, diagonal, fillBrush
    write_diag_line(w, "hh:slash")?;
    write_diag_line(w, "hh:backSlash")?;
    write_border_line(w, "hh:leftBorder", &bf.borders[0])?;
    write_border_line(w, "hh:rightBorder", &bf.borders[1])?;
    write_border_line(w, "hh:topBorder", &bf.borders[2])?;
    write_border_line(w, "hh:bottomBorder", &bf.borders[3])?;
    write_diagonal(w, &bf.diagonal)?;

    write_fill_brush(w, &bf.fill, ctx)?;

    end_tag(w, "hh:borderFill")?;
    Ok(())
}

fn write_fill_brush<W: Write>(
    w: &mut Writer<W>,
    fill: &Fill,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    if matches!(fill.fill_type, FillType::None) {
        return Ok(());
    }

    super::utils::start_tag(w, "hc:fillBrush")?;
    match fill.fill_type {
        FillType::None => {}
        FillType::Solid => {
            let solid = fill.solid.as_ref().ok_or_else(|| {
                SerializeError::XmlError("단색 fillBrush에 solid 정보가 없습니다".to_string())
            })?;
            write_solid_fill(w, solid, fill.alpha)?;
        }
        FillType::Gradient => {
            let gradient = fill.gradient.as_ref().ok_or_else(|| {
                SerializeError::XmlError(
                    "그러데이션 fillBrush에 gradient 정보가 없습니다".to_string(),
                )
            })?;
            write_gradient_fill(w, gradient, fill.alpha)?;
        }
        FillType::Image => {
            let image = fill.image.as_ref().ok_or_else(|| {
                SerializeError::XmlError("이미지 fillBrush에 image 정보가 없습니다".to_string())
            })?;
            write_image_fill(w, image, fill.alpha, ctx)?;
        }
    }
    end_tag(w, "hc:fillBrush")?;
    Ok(())
}

fn write_solid_fill<W: Write>(
    w: &mut Writer<W>,
    solid: &SolidFill,
    alpha: u8,
) -> Result<(), SerializeError> {
    let face_color = fill_color_str(solid.background_color);
    let hatch_color = fill_color_str(solid.pattern_color);
    let alpha = fill_alpha_str(alpha);
    let mut attrs = vec![
        ("faceColor", face_color.as_str()),
        ("hatchColor", hatch_color.as_str()),
    ];
    if let Some(hatch_style) = hatch_style_str(solid.pattern_type) {
        attrs.push(("hatchStyle", hatch_style));
    }
    attrs.push(("alpha", alpha.as_str()));
    empty_tag(w, "hc:winBrush", &attrs)
}

fn write_gradient_fill<W: Write>(
    w: &mut Writer<W>,
    gradient: &GradientFill,
    alpha: u8,
) -> Result<(), SerializeError> {
    let angle = gradient.angle.to_string();
    let center_x = gradient.center_x.to_string();
    let center_y = gradient.center_y.to_string();
    let step = gradient.blur.to_string();
    let color_num = gradient.colors.len().to_string();
    let step_center = gradient
        .positions
        .first()
        .copied()
        .unwrap_or(50)
        .to_string();
    let alpha = fill_alpha_str(alpha);
    start_tag_attrs(
        w,
        "hc:gradation",
        &[
            ("type", gradation_type_str(gradient.gradient_type)),
            ("angle", angle.as_str()),
            ("centerX", center_x.as_str()),
            ("centerY", center_y.as_str()),
            ("step", step.as_str()),
            ("colorNum", color_num.as_str()),
            ("stepCenter", step_center.as_str()),
            ("alpha", alpha.as_str()),
        ],
    )?;
    for color in &gradient.colors {
        let value = fill_color_str(*color);
        empty_tag(w, "hc:color", &[("value", value.as_str())])?;
    }
    end_tag(w, "hc:gradation")?;
    Ok(())
}

fn write_image_fill<W: Write>(
    w: &mut Writer<W>,
    image: &ImageFill,
    alpha: u8,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    let manifest_id = ctx.resolve_bin_id(image.bin_data_id).ok_or_else(|| {
        SerializeError::XmlError(format!(
            "<hc:imgBrush> binaryItemIDRef 미등록 bin_data_id={} (BinDataContent 누락)",
            image.bin_data_id
        ))
    })?;
    start_tag_attrs(
        w,
        "hc:imgBrush",
        &[("mode", image_fill_mode_str(image.fill_mode))],
    )?;
    let bright = image.brightness.to_string();
    let contrast = image.contrast.to_string();
    let alpha = fill_alpha_str(alpha);
    empty_tag(
        w,
        "hc:img",
        &[
            ("binaryItemIDRef", manifest_id),
            ("bright", bright.as_str()),
            ("contrast", contrast.as_str()),
            ("effect", image_fill_effect_str(image.effect)),
            ("alpha", alpha.as_str()),
        ],
    )?;
    end_tag(w, "hc:imgBrush")?;
    Ok(())
}

fn fill_color_str(color: ColorRef) -> String {
    if color >> 24 != 0 {
        "none".to_string()
    } else {
        color_hex(color)
    }
}

fn fill_alpha_str(alpha: u8) -> String {
    if alpha == 0 {
        return "0".to_string();
    }
    let value = format!("{:.6}", alpha as f64 / 255.0);
    value
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_string()
}

fn hatch_style_str(pattern_type: i32) -> Option<&'static str> {
    match pattern_type {
        0 => Some("HORIZONTAL"),
        1 => Some("VERTICAL"),
        2 => Some("SLASH"),
        3 => Some("BACK_SLASH"),
        4 => Some("CROSS"),
        5 => Some("CROSS_DIAGONAL"),
        _ => None,
    }
}

fn gradation_type_str(gradient_type: i16) -> &'static str {
    match gradient_type {
        2 => "RADIAL",
        3 => "CONICAL",
        4 => "SQUARE",
        _ => "LINEAR",
    }
}

fn image_fill_mode_str(mode: ImageFillMode) -> &'static str {
    use ImageFillMode::*;
    match mode {
        TileAll => "TILE",
        TileHorzTop => "TILE_HORZ_TOP",
        TileHorzBottom => "TILE_HORZ_BOTTOM",
        TileVertLeft => "TILE_VERT_LEFT",
        TileVertRight => "TILE_VERT_RIGHT",
        FitToSize => "TOTAL",
        Center => "CENTER",
        CenterTop => "CENTER_TOP",
        CenterBottom => "CENTER_BOTTOM",
        LeftCenter => "LEFT_CENTER",
        LeftTop => "LEFT_TOP",
        LeftBottom => "LEFT_BOTTOM",
        RightCenter => "RIGHT_CENTER",
        RightTop => "RIGHT_TOP",
        RightBottom => "RIGHT_BOTTOM",
        None => "ZOOM",
    }
}

fn image_fill_effect_str(effect: u8) -> &'static str {
    match effect {
        1 => "GRAY_SCALE",
        2 => "BLACK_WHITE",
        _ => "REAL_PIC",
    }
}

fn write_diag_line<W: Write>(w: &mut Writer<W>, name: &str) -> Result<(), SerializeError> {
    empty_tag(
        w,
        name,
        &[("type", "NONE"), ("Crooked", "0"), ("isCounter", "0")],
    )
}

fn write_border_line<W: Write>(
    w: &mut Writer<W>,
    name: &str,
    line: &BorderLine,
) -> Result<(), SerializeError> {
    let type_str = border_line_type_str(line.line_type);
    let width_mm = format!("{} mm", border_width_mm(line.width));
    let color = color_hex(line.color);
    empty_tag(
        w,
        name,
        &[("type", type_str), ("width", &width_mm), ("color", &color)],
    )
}

fn write_diagonal<W: Write>(w: &mut Writer<W>, d: &DiagonalLine) -> Result<(), SerializeError> {
    let type_str = diagonal_type_str(d.diagonal_type);
    let width_mm = format!("{} mm", border_width_mm(d.width));
    let color = color_hex(d.color);
    empty_tag(
        w,
        "hh:diagonal",
        &[("type", type_str), ("width", &width_mm), ("color", &color)],
    )
}

fn diagonal_type_str(value: u8) -> &'static str {
    match value {
        0 => "NONE",
        1 => "SOLID",
        2 => "DASH",
        3 => "DOT",
        4 => "DASH_DOT",
        5 => "DASH_DOT_DOT",
        6 => "LONG_DASH",
        7 => "CIRCLE",
        8 => "DOUBLE_SLIM",
        9 => "SLIM_THICK",
        10 => "THICK_SLIM",
        11 => "SLIM_THICK_SLIM",
        12 => "WAVE",
        13 => "DOUBLE_WAVE",
        14 => "THICK3D",
        15 => "THICKREV3D",
        16 => "3D",
        17 => "REV3D",
        _ => "NONE",
    }
}

fn border_line_type_str(t: BorderLineType) -> &'static str {
    use BorderLineType::*;
    match t {
        None => "NONE",
        Solid => "SOLID",
        Dash => "DASH",
        Dot => "DOT",
        DashDot => "DASH_DOT",
        DashDotDot => "DASH_DOT_DOT",
        LongDash => "LONG_DASH",
        Circle => "CIRCLE",
        Double => "DOUBLE_SLIM",
        ThinThickDouble => "SLIM_THICK",
        ThickThinDouble => "THICK_SLIM",
        ThinThickThinTriple => "SLIM_THICK_SLIM",
        Wave => "WAVE",
        DoubleWave => "DOUBLE_WAVE",
        Thick3D => "THICK3D",
        Thick3DReverse => "THICKREV3D",
        Thin3D => "3D",
        Thin3DReverse => "REV3D",
    }
}

fn border_width_mm(w: u8) -> &'static str {
    // HWP 선 굵기 인덱스(0~) → mm (한컴 매핑)
    // 0=0.1mm, 1=0.12mm, 2=0.15mm, 3=0.2mm, 4=0.25mm, 5=0.3mm, 6=0.4mm, 7=0.5mm,
    // 8=0.6mm, 9=0.7mm, 10=1.0mm, 11=1.5mm, 12=2.0mm, 13=3.0mm, 14=4.0mm, 15=5.0mm
    // ref_empty.hwpx에서 기본값은 "0.1 mm" 관찰
    match w {
        0 => "0.1",
        1 => "0.12",
        2 => "0.15",
        3 => "0.2",
        4 => "0.25",
        5 => "0.3",
        6 => "0.4",
        7 => "0.5",
        8 => "0.6",
        9 => "0.7",
        10 => "1.0",
        11 => "1.5",
        12 => "2.0",
        13 => "3.0",
        14 => "4.0",
        15 => "5.0",
        _ => "0.1",
    }
}

fn color_hex(c: ColorRef) -> String {
    // ColorRef = u32. HWP는 BGR 저장. HWPX는 RGB "#RRGGBB".
    let r = (c & 0xFF) as u8;
    let g = ((c >> 8) & 0xFF) as u8;
    let b = ((c >> 16) & 0xFF) as u8;
    format!("#{:02X}{:02X}{:02X}", r, g, b)
}

// =====================================================================
// <hh:charProperties>
// =====================================================================
fn write_char_properties<W: Write>(
    w: &mut Writer<W>,
    doc_info: &DocInfo,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    let _ = ctx;
    if doc_info.char_shapes.is_empty() {
        return Ok(());
    }
    start_tag_attrs(
        w,
        "hh:charProperties",
        &[("itemCnt", &doc_info.char_shapes.len().to_string())],
    )?;
    for (idx, cs) in doc_info.char_shapes.iter().enumerate() {
        write_char_pr(w, idx as u32, cs)?;
    }
    end_tag(w, "hh:charProperties")?;
    Ok(())
}

fn write_char_pr<W: Write>(
    w: &mut Writer<W>,
    id: u32,
    cs: &CharShape,
) -> Result<(), SerializeError> {
    if let Some(raw) = &cs.raw_hwpx_xml {
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("charPr 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    // 속성 순서 (CharShapeType.cpp:79-86): id, height, textColor, shadeColor,
    // useFontSpace, useKerning, symMark, borderFillIDRef
    let shade = if cs.shade_color == 0xFFFF_FFFF {
        "none".to_string()
    } else {
        color_hex(cs.shade_color)
    };
    start_tag_attrs(
        w,
        "hh:charPr",
        &[
            ("id", &id.to_string()),
            ("height", &cs.base_size.to_string()),
            ("textColor", &color_hex(cs.text_color)),
            ("shadeColor", &shade),
            ("useFontSpace", bool01(cs.use_font_space)),
            ("useKerning", bool01(cs.kerning)),
            ("symMark", sym_mark_str(cs.emphasis_dot)),
            ("borderFillIDRef", &cs.border_fill_id.to_string()),
        ],
    )?;

    // 자식 순서 (CharShapeType.cpp:59-73):
    // fontRef, ratio, spacing, relSz, offset, italic, bold, underline, strikeout, outline,
    // shadow, emboss, engrave, supscript, subscript
    write_lang_attrs(w, "hh:fontRef", &cs.font_ids.map(|v| v as i32))?;
    write_lang_attrs(w, "hh:ratio", &cs.ratios.map(|v| v as i32))?;
    write_lang_attrs(w, "hh:spacing", &cs.spacings.map(|v| v as i32))?;
    write_lang_attrs(w, "hh:relSz", &cs.relative_sizes.map(|v| v as i32))?;
    write_lang_attrs(w, "hh:offset", &cs.char_offsets.map(|v| v as i32))?;
    if cs.italic {
        empty_tag(w, "hh:italic", &[])?;
    }
    if cs.bold {
        empty_tag(w, "hh:bold", &[])?;
    }
    // 한컴 HWPX는 비활성 장식도 NONE 요소와 색/오프셋을 함께 보관한다. 요소를
    // 생략하면 다시 열었을 때 IR 기본값으로 바뀌므로, 비활성 상태까지 명시한다.
    empty_tag(
        w,
        "hh:underline",
        &[
            ("type", underline_type_str(cs.underline_type)),
            ("shape", line_shape_str(cs.underline_shape)),
            ("color", &color_hex(cs.underline_color)),
        ],
    )?;
    empty_tag(
        w,
        "hh:strikeout",
        &[
            (
                "shape",
                if cs.strikethrough {
                    line_shape_str(cs.strike_shape)
                } else {
                    "NONE"
                },
            ),
            ("color", &color_hex(cs.strike_color)),
        ],
    )?;
    empty_tag(
        w,
        "hh:outline",
        &[("type", outline_type_str(cs.outline_type))],
    )?;
    empty_tag(
        w,
        "hh:shadow",
        &[
            (
                "type",
                match cs.shadow_type {
                    1 => "DROP",
                    2 => "CONTINUOUS",
                    _ => "NONE",
                },
            ),
            ("color", &color_hex(cs.shadow_color)),
            ("offsetX", &cs.shadow_offset_x.to_string()),
            ("offsetY", &cs.shadow_offset_y.to_string()),
        ],
    )?;
    if cs.emboss {
        empty_tag(w, "hh:emboss", &[])?;
    }
    if cs.engrave {
        empty_tag(w, "hh:engrave", &[])?;
    }
    if cs.superscript {
        empty_tag(w, "hh:supscript", &[])?;
    }
    if cs.subscript {
        empty_tag(w, "hh:subscript", &[])?;
    }

    end_tag(w, "hh:charPr")?;
    Ok(())
}

fn write_lang_attrs<W: Write>(
    w: &mut Writer<W>,
    name: &str,
    vals: &[i32; 7],
) -> Result<(), SerializeError> {
    let s0 = vals[0].to_string();
    let s1 = vals[1].to_string();
    let s2 = vals[2].to_string();
    let s3 = vals[3].to_string();
    let s4 = vals[4].to_string();
    let s5 = vals[5].to_string();
    let s6 = vals[6].to_string();
    empty_tag(
        w,
        name,
        &[
            ("hangul", &s0),
            ("latin", &s1),
            ("hanja", &s2),
            ("japanese", &s3),
            ("other", &s4),
            ("symbol", &s5),
            ("user", &s6),
        ],
    )
}

fn bool01(b: bool) -> &'static str {
    if b {
        "1"
    } else {
        "0"
    }
}

fn sym_mark_str(em: u8) -> &'static str {
    match em {
        0 => "NONE",
        1 => "DOT_ABOVE",
        2 => "RING_ABOVE",
        3 => "TILDE",
        4 => "CARON",
        5 => "SIDE",
        6 => "COLON",
        _ => "NONE",
    }
}

fn underline_type_str(t: crate::model::style::UnderlineType) -> &'static str {
    use crate::model::style::UnderlineType::*;
    match t {
        None => "NONE",
        Bottom => "BOTTOM",
        Top => "TOP",
    }
}

fn line_shape_str(s: u8) -> &'static str {
    match s {
        0 => "SOLID",
        1 => "DASH",
        2 => "DOT",
        3 => "DASH_DOT",
        4 => "DASH_DOT_DOT",
        5 => "LONG_DASH",
        6 => "CIRCLE",
        7 => "DOUBLE_SLIM",
        8 => "SLIM_THICK",
        9 => "THICK_SLIM",
        10 => "SLIM_THICK_SLIM",
        11 => "WAVE",
        12 => "DOUBLE_WAVE",
        _ => "SOLID",
    }
}

fn outline_type_str(t: u8) -> &'static str {
    match t {
        0 => "NONE",
        1 => "SOLID",
        2 => "DASH",
        3 => "DOT",
        _ => "NONE",
    }
}

// =====================================================================
// <hh:tabProperties>
// =====================================================================
fn write_tab_properties<W: Write>(
    w: &mut Writer<W>,
    doc_info: &DocInfo,
) -> Result<(), SerializeError> {
    if doc_info.tab_defs.is_empty() {
        return Ok(());
    }
    start_tag_attrs(
        w,
        "hh:tabProperties",
        &[("itemCnt", &doc_info.tab_defs.len().to_string())],
    )?;
    for (idx, td) in doc_info.tab_defs.iter().enumerate() {
        write_tab_pr(w, idx as u16, td)?;
    }
    end_tag(w, "hh:tabProperties")?;
    Ok(())
}

fn write_tab_pr<W: Write>(w: &mut Writer<W>, id: u16, td: &TabDef) -> Result<(), SerializeError> {
    if let Some(raw) = &td.raw_hwpx_xml {
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("tabPr 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    let attrs = [
        ("id", id.to_string()),
        ("autoTabLeft", bool01(td.auto_tab_left).to_string()),
        ("autoTabRight", bool01(td.auto_tab_right).to_string()),
    ];
    let attrs_ref: Vec<(&str, &str)> = attrs.iter().map(|(k, v)| (*k, v.as_str())).collect();

    if td.tabs.is_empty() {
        empty_tag(w, "hh:tabPr", &attrs_ref)?;
    } else {
        start_tag_attrs(w, "hh:tabPr", &attrs_ref)?;
        for tab in &td.tabs {
            empty_tag(
                w,
                "hh:tabItem",
                &[
                    ("pos", &tab.position.to_string()),
                    ("type", tab_type_str(tab.tab_type)),
                    ("leader", tab_leader_str(tab.fill_type)),
                ],
            )?;
        }
        end_tag(w, "hh:tabPr")?;
    }
    Ok(())
}

fn tab_type_str(t: u8) -> &'static str {
    match t {
        0 => "LEFT",
        1 => "RIGHT",
        2 => "CENTER",
        3 => "DECIMAL",
        _ => "LEFT",
    }
}

fn tab_leader_str(f: u8) -> &'static str {
    match f {
        0 => "NONE",
        1 => "SOLID",
        2 => "DOT",
        3 => "DASH",
        4 => "DASH_DOT",
        5 => "DASH_DOT_DOT",
        6 => "LONG_DASH",
        7 => "CIRCLE",
        8 => "DOUBLE_SLIM",
        _ => "NONE",
    }
}

// =====================================================================
// <hh:numberings>
// =====================================================================
fn write_numberings<W: Write>(w: &mut Writer<W>, doc_info: &DocInfo) -> Result<(), SerializeError> {
    if doc_info.numberings.is_empty() {
        return Ok(());
    }
    start_tag_attrs(
        w,
        "hh:numberings",
        &[("itemCnt", &doc_info.numberings.len().to_string())],
    )?;
    for (idx, n) in doc_info.numberings.iter().enumerate() {
        write_numbering(w, idx as u16, n)?;
    }
    end_tag(w, "hh:numberings")?;
    Ok(())
}

fn write_numbering<W: Write>(
    w: &mut Writer<W>,
    id: u16,
    n: &Numbering,
) -> Result<(), SerializeError> {
    if let Some(raw) = &n.raw_hwpx_xml {
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("numbering 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    start_tag_attrs(
        w,
        "hh:numbering",
        &[
            ("id", &(id + 1).to_string()), // 관찰: 1-based
            ("start", &n.start_number.to_string()),
        ],
    )?;
    // HWPX는 10수준을 허용하지만 HWP 5.x IR은 앞 7수준을 보유한다. 8~10수준은
    // 마지막 모델 수준을 호환 fallback으로 쓰고, 검증 대상인 1~7수준은 값 그대로 출력한다.
    for level in 0..10usize {
        let idx = level.min(6);
        let h = &n.heads[idx];
        let start = n.level_start_numbers.get(idx).copied().unwrap_or(0);
        let level_s = (level + 1).to_string();
        let start_s = start.to_string();
        let wa = h.width_adjust.to_string();
        let text_distance = h.text_distance.to_string();
        let char_shape_id = h.char_shape_id.to_string();
        start_tag_attrs(
            w,
            "hh:paraHead",
            &[
                ("start", &start_s),
                ("level", &level_s),
                ("align", numbering_align_str(h.attr & 0x03)),
                ("useInstWidth", bool01((h.attr & (1 << 2)) != 0)),
                ("autoIndent", bool01((h.attr & (1 << 3)) != 0)),
                ("widthAdjust", &wa),
                (
                    "textOffsetType",
                    if (h.attr & (1 << 4)) != 0 {
                        "HWPUNIT"
                    } else {
                        "PERCENT"
                    },
                ),
                ("textOffset", &text_distance),
                ("numFormat", numbering_format_str(h.number_format)),
                ("charPrIDRef", &char_shape_id),
                (
                    "checkable",
                    bool01(numbering_format_is_checkable(h.number_format)),
                ),
            ],
        )?;
        if let Some(format) = n.level_formats.get(idx) {
            super::utils::text(w, format)?;
        }
        end_tag(w, "hh:paraHead")?;
    }
    end_tag(w, "hh:numbering")?;
    Ok(())
}

fn numbering_align_str(value: u32) -> &'static str {
    match value {
        1 => "CENTER",
        2 => "RIGHT",
        _ => "LEFT",
    }
}

fn numbering_format_str(value: u8) -> &'static str {
    match value {
        0 => "DIGIT",
        1 => "CIRCLED_DIGIT",
        2 => "ROMAN_CAPITAL",
        3 => "ROMAN_SMALL",
        4 => "LATIN_CAPITAL",
        5 => "LATIN_SMALL",
        6 => "CIRCLED_LATIN_CAPITAL",
        7 => "CIRCLED_LATIN_SMALL",
        8 => "HANGUL_SYLLABLE",
        9 => "CIRCLED_HANGUL_SYLLABLE",
        10 => "HANGUL_JAMO",
        11 => "CIRCLED_HANGUL_JAMO",
        12 => "HANGUL_DIGIT",
        13 => "HANJA_DIGIT",
        14 => "CIRCLED_HANJA_DIGIT",
        15 => "HANJA_GAP_EUL",
        _ => "DIGIT",
    }
}

// =====================================================================
// <hh:bullets>
// =====================================================================
fn write_bullets<W: Write>(w: &mut Writer<W>, doc_info: &DocInfo) -> Result<(), SerializeError> {
    if doc_info.bullets.is_empty() {
        return Ok(());
    }

    start_tag_attrs(
        w,
        "hh:bullets",
        &[("itemCnt", &doc_info.bullets.len().to_string())],
    )?;
    for (index, bullet) in doc_info.bullets.iter().enumerate() {
        write_bullet(w, index, bullet)?;
    }
    end_tag(w, "hh:bullets")?;
    Ok(())
}

fn write_bullet<W: Write>(
    w: &mut Writer<W>,
    index: usize,
    bullet: &Bullet,
) -> Result<(), SerializeError> {
    if bullet.image_bullet != 0 {
        return Err(SerializeError::UnsupportedInput(format!(
            "이미지 글머리표는 손실 없이 저장할 수 없어 저장하지 않았어요: doc_info.bullets[{index}].image_bullet={}",
            bullet.image_bullet
        )));
    }
    if let Some(raw) = &bullet.raw_hwpx_xml {
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("bullet 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    let id = (index + 1).to_string();
    let bullet_char = bullet.bullet_char.to_string();
    let checked_char = bullet.check_bullet_char.to_string();
    let mut attributes = vec![
        ("id", id.as_str()),
        ("char", bullet_char.as_str()),
        ("useImage", "0"),
    ];
    if bullet.check_bullet_char != '\0' {
        attributes.push(("checkedChar", checked_char.as_str()));
    }
    start_tag_attrs(w, "hh:bullet", &attributes)?;

    let width_adjust = bullet.width_adjust.to_string();
    let text_distance = bullet.text_distance.to_string();
    let char_shape_id = bullet.char_shape_id.to_string();
    empty_tag(
        w,
        "hh:paraHead",
        &[
            ("level", "0"),
            ("align", numbering_align_str(bullet.attr & 0x03)),
            ("useInstWidth", bool01((bullet.attr & (1 << 2)) != 0)),
            ("autoIndent", bool01((bullet.attr & (1 << 3)) != 0)),
            ("widthAdjust", &width_adjust),
            (
                "textOffsetType",
                if (bullet.attr & (1 << 4)) != 0 {
                    "HWPUNIT"
                } else {
                    "PERCENT"
                },
            ),
            ("textOffset", &text_distance),
            (
                "numFormat",
                numbering_format_str(((bullet.attr >> 5) & 0x0f) as u8),
            ),
            ("charPrIDRef", &char_shape_id),
            ("checkable", bool01(bullet.check_bullet_char != '\0')),
        ],
    )?;
    end_tag(w, "hh:bullet")?;
    Ok(())
}

fn numbering_format_is_checkable(value: u8) -> bool {
    matches!(value, 1 | 6 | 7 | 9 | 11 | 14)
}

// =====================================================================
// <hh:paraProperties>
// =====================================================================
fn write_para_properties<W: Write>(
    w: &mut Writer<W>,
    doc_info: &DocInfo,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    let _ = ctx;
    if doc_info.para_shapes.is_empty() {
        return Ok(());
    }
    start_tag_attrs(
        w,
        "hh:paraProperties",
        &[("itemCnt", &doc_info.para_shapes.len().to_string())],
    )?;
    for (idx, ps) in doc_info.para_shapes.iter().enumerate() {
        write_para_pr(w, idx as u16, ps)?;
    }
    end_tag(w, "hh:paraProperties")?;
    Ok(())
}

fn normalize_legacy_para_margin_namespaces(raw: &str) -> Result<Cow<'_, str>, SerializeError> {
    let mut reader = Reader::from_str(raw);
    let mut buffer = Vec::new();
    let mut depth = 0usize;
    let mut element_stack: Vec<Vec<u8>> = Vec::new();
    let mut margin_content_depths = Vec::new();
    let mut replacements: Vec<(Range<usize>, String)> = Vec::new();

    loop {
        let event_start = reader.buffer_position() as usize;
        match reader.read_event_into(&mut buffer) {
            Ok(Event::Start(element)) => {
                if margin_content_depths.last().copied() == Some(depth) {
                    collect_margin_child_name_replacement(
                        raw,
                        event_start + 1,
                        element.name().as_ref(),
                        &mut replacements,
                    )?;
                }
                let qualified_name = element.name();
                let local_name = xml_local_name(qualified_name.as_ref());
                if local_name == b"margin" && is_para_shape_margin_parent(&element_stack) {
                    margin_content_depths.push(depth + 1);
                }
                element_stack.push(local_name.to_vec());
                depth += 1;
            }
            Ok(Event::Empty(element)) => {
                if margin_content_depths.last().copied() == Some(depth) {
                    collect_margin_child_name_replacement(
                        raw,
                        event_start + 1,
                        element.name().as_ref(),
                        &mut replacements,
                    )?;
                }
            }
            Ok(Event::End(element)) => {
                if depth == 0 {
                    return Err(SerializeError::XmlError(
                        "paraPr 원본 XML 요소 깊이가 올바르지 않습니다".to_string(),
                    ));
                }
                if margin_content_depths.last().copied() == Some(depth - 1) {
                    collect_margin_child_name_replacement(
                        raw,
                        event_start + 2,
                        element.name().as_ref(),
                        &mut replacements,
                    )?;
                }
                if xml_local_name(element.name().as_ref()) == b"margin"
                    && margin_content_depths.last().copied() == Some(depth)
                {
                    margin_content_depths.pop();
                }
                element_stack.pop();
                depth -= 1;
            }
            Ok(Event::Eof) => break,
            Err(error) => {
                return Err(SerializeError::XmlError(format!(
                    "paraPr 원본 XML 네임스페이스 정규화 실패: {error}"
                )));
            }
            _ => {}
        }
        buffer.clear();
    }

    if depth != 0 || !margin_content_depths.is_empty() {
        return Err(SerializeError::XmlError(
            "paraPr 원본 XML 요소가 닫히지 않았습니다".to_string(),
        ));
    }
    if replacements.is_empty() {
        return Ok(Cow::Borrowed(raw));
    }

    let mut normalized = String::with_capacity(raw.len());
    let mut copied_until = 0usize;
    for (range, replacement) in replacements {
        normalized.push_str(raw.get(copied_until..range.start).ok_or_else(|| {
            SerializeError::XmlError("paraPr 원본 XML 이름 위치가 올바르지 않습니다".to_string())
        })?);
        normalized.push_str(&replacement);
        copied_until = range.end;
    }
    normalized.push_str(raw.get(copied_until..).ok_or_else(|| {
        SerializeError::XmlError("paraPr 원본 XML 끝 위치가 올바르지 않습니다".to_string())
    })?);
    Ok(Cow::Owned(normalized))
}

fn collect_margin_child_name_replacement(
    raw: &str,
    name_start: usize,
    qualified_name: &[u8],
    replacements: &mut Vec<(Range<usize>, String)>,
) -> Result<(), SerializeError> {
    let local_name = xml_local_name(qualified_name);
    if !matches!(
        local_name,
        b"intent" | b"left" | b"right" | b"prev" | b"next"
    ) || qualified_name.starts_with(b"hc:")
    {
        return Ok(());
    }
    let name_end = name_start + qualified_name.len();
    if raw.as_bytes().get(name_start..name_end) != Some(qualified_name) {
        return Err(SerializeError::XmlError(
            "paraPr 원본 XML 이름 위치를 확인할 수 없습니다".to_string(),
        ));
    }
    let local_name = std::str::from_utf8(local_name).map_err(|error| {
        SerializeError::XmlError(format!("paraPr 요소 이름 UTF-8 오류: {error}"))
    })?;
    replacements.push((name_start..name_end, format!("hc:{local_name}")));
    Ok(())
}

fn xml_local_name(name: &[u8]) -> &[u8] {
    name.rsplit(|byte| *byte == b':').next().unwrap_or(name)
}

fn is_para_shape_margin_parent(stack: &[Vec<u8>]) -> bool {
    stack.first().is_some_and(|name| name == b"paraPr")
        && stack[1..]
            .iter()
            .all(|name| matches!(name.as_slice(), b"switch" | b"case" | b"default"))
}

fn write_para_pr<W: Write>(
    w: &mut Writer<W>,
    id: u16,
    ps: &ParaShape,
) -> Result<(), SerializeError> {
    if let Some(raw) = &ps.raw_hwpx_xml {
        let raw = normalize_legacy_para_margin_namespaces(raw)?;
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("paraPr 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    // 속성 순서 (ParaShapeType.cpp:62-68): id, tabPrIDRef, condense,
    // fontLineHeight, snapToGrid, suppressLineNumbers, checked
    start_tag_attrs(
        w,
        "hh:paraPr",
        &[
            ("id", &id.to_string()),
            ("tabPrIDRef", &ps.tab_def_id.to_string()),
            (
                "condense",
                &ps.hwpx_condense
                    .unwrap_or(((ps.attr1 >> 9) & 0x7f) as u8)
                    .to_string(),
            ),
            ("fontLineHeight", bool01((ps.attr1 & (1 << 22)) != 0)),
            (
                "snapToGrid",
                bool01(ps.hwpx_snap_to_grid.unwrap_or((ps.attr1 & (1 << 8)) != 0)),
            ),
            (
                "suppressLineNumbers",
                bool01(ps.hwpx_suppress_line_numbers.unwrap_or(false)),
            ),
            ("checked", bool01(ps.hwpx_checked.unwrap_or(false))),
        ],
    )?;

    // 자식 순서는 HWPX 1.2 ParaShapeType 계약을 따른다.
    // align, heading, breakSetting, autoSpacing, margin, lineSpacing, border
    empty_tag(
        w,
        "hh:align",
        &[
            ("horizontal", alignment_str(ps.alignment)),
            ("vertical", vertical_alignment_str((ps.attr1 >> 20) & 0x03)),
        ],
    )?;
    empty_tag(
        w,
        "hh:heading",
        &[
            ("type", head_type_str(ps.head_type)),
            ("idRef", &ps.numbering_id.to_string()),
            ("level", &ps.para_level.to_string()),
        ],
    )?;
    empty_tag(
        w,
        "hh:breakSetting",
        &[
            ("breakLatinWord", latin_break_str((ps.attr1 >> 5) & 0x03)),
            (
                "breakNonLatinWord",
                bool_break_str((ps.attr1 & (1 << 7)) != 0),
            ),
            ("widowOrphan", bool01((ps.attr1 & (1 << 16)) != 0)),
            ("keepWithNext", bool01((ps.attr1 & (1 << 17)) != 0)),
            ("keepLines", bool01((ps.attr1 & (1 << 18)) != 0)),
            ("pageBreakBefore", bool01((ps.attr1 & (1 << 19)) != 0)),
            ("lineWrap", ps.hwpx_line_wrap.as_deref().unwrap_or("BREAK")),
        ],
    )?;

    empty_tag(
        w,
        "hh:autoSpacing",
        &[
            ("eAsianEng", bool01((ps.attr2 & (1 << 4)) != 0)),
            ("eAsianNum", bool01((ps.attr2 & (1 << 5)) != 0)),
        ],
    )?;

    // ParaShapeType의 margin 값은 core namespace 자식으로 기록해야 한컴에서도 보존된다.
    super::utils::start_tag(w, "hh:margin")?;
    write_margin_child(w, "hc:intent", ps.indent)?;
    write_margin_child(w, "hc:left", ps.margin_left)?;
    write_margin_child(w, "hc:right", ps.margin_right)?;
    write_margin_child(w, "hc:prev", ps.spacing_before)?;
    write_margin_child(w, "hc:next", ps.spacing_after)?;
    end_tag(w, "hh:margin")?;

    empty_tag(
        w,
        "hh:lineSpacing",
        &[
            ("type", line_spacing_type_str(ps.line_spacing_type)),
            (
                "value",
                &if ps.line_spacing_v2 > 0 {
                    ps.line_spacing_v2.to_string()
                } else {
                    ps.line_spacing.to_string()
                },
            ),
            ("unit", "HWPUNIT"),
        ],
    )?;

    empty_tag(
        w,
        "hh:border",
        &[
            ("borderFillIDRef", &ps.border_fill_id.to_string()),
            ("offsetLeft", &ps.border_spacing[0].to_string()),
            ("offsetRight", &ps.border_spacing[1].to_string()),
            ("offsetTop", &ps.border_spacing[2].to_string()),
            ("offsetBottom", &ps.border_spacing[3].to_string()),
            ("connect", bool01((ps.attr1 & (1 << 28)) != 0)),
            ("ignoreMargin", bool01((ps.attr1 & (1 << 29)) != 0)),
        ],
    )?;

    end_tag(w, "hh:paraPr")?;
    Ok(())
}

fn write_margin_child<W: Write>(
    w: &mut Writer<W>,
    name: &str,
    value: i32,
) -> Result<(), SerializeError> {
    empty_tag(
        w,
        name,
        &[("unit", "HWPUNIT"), ("value", &value.to_string())],
    )
}

fn alignment_str(a: Alignment) -> &'static str {
    use Alignment::*;
    match a {
        Justify => "JUSTIFY",
        Left => "LEFT",
        Right => "RIGHT",
        Center => "CENTER",
        Distribute => "DISTRIBUTE",
        // HWPX 다운로드 계약에서는 편집용 나눔 정렬을 한컴 호환 양쪽 정렬로 기록한다.
        Split => "JUSTIFY",
    }
}

fn vertical_alignment_str(value: u32) -> &'static str {
    match value {
        1 => "TOP",
        2 => "CENTER",
        3 => "BOTTOM",
        _ => "BASELINE",
    }
}

fn latin_break_str(value: u32) -> &'static str {
    match value {
        1 => "KEEP_HYPHEN",
        2 => "BREAK_WORD",
        _ => "KEEP_WORD",
    }
}

fn bool_break_str(break_word: bool) -> &'static str {
    if break_word {
        "BREAK_WORD"
    } else {
        "KEEP_WORD"
    }
}

fn head_type_str(h: HeadType) -> &'static str {
    use HeadType::*;
    match h {
        None => "NONE",
        Outline => "OUTLINE",
        Number => "NUMBER",
        Bullet => "BULLET",
    }
}

fn line_spacing_type_str(t: LineSpacingType) -> &'static str {
    use LineSpacingType::*;
    match t {
        Percent => "PERCENT",
        Fixed => "FIXED",
        SpaceOnly => "BETWEEN_LINES",
        Minimum => "AT_LEAST",
    }
}

// =====================================================================
// <hh:styles>
// =====================================================================
fn write_styles<W: Write>(
    w: &mut Writer<W>,
    doc_info: &DocInfo,
    ctx: &SerializeContext,
) -> Result<(), SerializeError> {
    let _ = ctx;
    if doc_info.styles.is_empty() {
        return Ok(());
    }
    start_tag_attrs(
        w,
        "hh:styles",
        &[("itemCnt", &doc_info.styles.len().to_string())],
    )?;
    for (idx, st) in doc_info.styles.iter().enumerate() {
        write_style(w, idx as u16, st)?;
    }
    end_tag(w, "hh:styles")?;
    Ok(())
}

fn write_style<W: Write>(w: &mut Writer<W>, id: u16, st: &Style) -> Result<(), SerializeError> {
    if let Some(raw) = &st.raw_hwpx_xml {
        w.get_mut()
            .write_all(raw.as_bytes())
            .map_err(|e| SerializeError::XmlError(format!("style 원본 XML 쓰기 실패: {e}")))?;
        return Ok(());
    }

    let type_str = if st.style_type == 1 { "CHAR" } else { "PARA" };
    empty_tag(
        w,
        "hh:style",
        &[
            ("id", &id.to_string()),
            ("type", type_str),
            ("name", &st.local_name),
            ("engName", &st.english_name),
            ("paraPrIDRef", &st.para_shape_id.to_string()),
            ("charPrIDRef", &st.char_shape_id.to_string()),
            ("nextStyleIDRef", &st.next_style_id.to_string()),
            ("langID", "1042"),
            ("lockForm", "0"),
        ],
    )
}

// =====================================================================
// <hh:compatibleDocument>, <hh:docOption>, <hh:trackchageConfig>
// =====================================================================
fn write_compatible_document<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    start_tag_attrs(w, "hh:compatibleDocument", &[("targetProgram", "HWP201X")])?;
    super::utils::start_tag(w, "hh:layoutCompatibility")?;
    empty_tag(w, "hh:char", &[])?;
    empty_tag(w, "hh:paragraph", &[])?;
    empty_tag(w, "hh:section", &[])?;
    empty_tag(w, "hh:object", &[])?;
    empty_tag(w, "hh:field", &[])?;
    end_tag(w, "hh:layoutCompatibility")?;
    end_tag(w, "hh:compatibleDocument")?;
    Ok(())
}

fn write_doc_option<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    super::utils::start_tag(w, "hh:docOption")?;
    empty_tag(
        w,
        "hh:linkinfo",
        &[("path", ""), ("pageInherit", "0"), ("footnoteInherit", "0")],
    )?;
    end_tag(w, "hh:docOption")?;
    Ok(())
}

fn write_track_change_config<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    empty_tag(w, "hh:trackchageConfig", &[("flags", "0")])
}

// 내부에서 쓰는 start_tag 별명
use super::utils::start_tag;

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::style::{Fill, SolidFill};
    use crate::parser::hwpx::header::parse_hwpx_header;
    use crate::parser::hwpx::parse_hwpx;

    #[test]
    fn write_header_runs_on_empty_document() {
        let doc = Document::default();
        let ctx = SerializeContext::collect_from_document(&doc);
        let bytes = write_header(&doc, &ctx).expect("write_header");
        let xml = std::str::from_utf8(&bytes).unwrap();
        assert!(xml.contains("<hh:head"));
        assert!(xml.contains("</hh:head>"));
    }

    #[test]
    fn hwpx_font_and_char_extensions_survive_header_roundtrip() {
        let font = r#"<hh:font id="0" face="바탕" type="TTF" isEmbedded="0"><hh:substFont face="한컴바탕" type="TTF" isEmbedded="0" binaryItemIDRef=""/><hh:typeInfo familyType="FCAT_GOTHIC" weight="6" proportion="0" contrast="0" strokeVariation="1" armStyle="1" letterform="1" midline="1" xHeight="1"/></hh:font>"#;
        let char_pr = r##"<hh:charPr id="0" height="1000" textColor="#000000" shadeColor="none" useFontSpace="1" useKerning="1" symMark="CARON" borderFillIDRef="0"><hh:shadow type="DROP" color="#112233" offsetX="2" offsetY="3"/></hh:charPr>"##;
        let xml = format!(
            r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head"><hh:refList><hh:fontfaces itemCnt="1"><hh:fontface lang="HANGUL" fontCnt="1">{font}</hh:fontface></hh:fontfaces><hh:charProperties itemCnt="1">{char_pr}</hh:charProperties></hh:refList></hh:head>"#
        );
        let (doc_info, doc_properties) = parse_hwpx_header(&xml).expect("parse header");
        let parsed = &doc_info.char_shapes[0];
        assert!(parsed.use_font_space);
        assert!(parsed.kerning);
        assert_eq!(parsed.emphasis_dot, 4);
        assert_eq!(parsed.shadow_type, 1);

        let doc = Document {
            doc_info,
            doc_properties,
            ..Default::default()
        };
        let ctx = SerializeContext::collect_from_document(&doc);
        let written = String::from_utf8(write_header(&doc, &ctx).unwrap()).unwrap();

        assert!(written.contains(font));
        assert!(written.contains(char_pr));
    }

    #[test]
    fn write_header_preserves_char_shape_count() {
        let bytes = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let doc = parse_hwpx(bytes).expect("parse ref_empty");
        let ctx = SerializeContext::collect_from_document(&doc);
        let header_bytes = write_header(&doc, &ctx).expect("write header");
        let xml = std::str::from_utf8(&header_bytes).unwrap();
        // ref_empty.hwpx 의 charPr 개수는 관찰 결과 7개
        let expected = doc.doc_info.char_shapes.len();
        let actual = xml.matches("<hh:charPr ").count();
        assert_eq!(actual, expected, "charPr count mismatch");
    }

    #[test]
    fn write_header_emits_seven_fontfaces_when_populated() {
        let bytes = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let doc = parse_hwpx(bytes).expect("parse");
        let ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_header(&doc, &ctx).unwrap()).unwrap();
        assert_eq!(xml.matches("<hh:fontface ").count(), 7);
    }

    #[test]
    fn canonical_attr_order_charpr() {
        let bytes = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let doc = parse_hwpx(bytes).expect("parse");
        let ctx = SerializeContext::collect_from_document(&doc);
        let xml = String::from_utf8(write_header(&doc, &ctx).unwrap()).unwrap();
        let snippet = xml
            .find("<hh:charPr ")
            .and_then(|i| {
                let end = xml[i..].find('>').map(|e| i + e)?;
                Some(&xml[i..=end])
            })
            .expect("charPr tag");
        // 속성이 id → height → textColor → shadeColor → useFontSpace → useKerning → symMark → borderFillIDRef 순서여야 함
        let ip = snippet.find("id=").unwrap();
        let hp = snippet.find("height=").unwrap();
        let tc = snippet.find("textColor=").unwrap();
        let sc = snippet.find("shadeColor=").unwrap();
        let uf = snippet.find("useFontSpace=").unwrap();
        let uk = snippet.find("useKerning=").unwrap();
        let sm = snippet.find("symMark=").unwrap();
        let bf = snippet.find("borderFillIDRef=").unwrap();
        assert!(ip < hp && hp < tc && tc < sc && sc < uf && uf < uk && uk < sm && sm < bf);
    }

    #[test]
    fn char_shade_none_stays_distinct_from_real_white_and_black() {
        let mut writer = Writer::new(Vec::new());
        write_char_pr(
            &mut writer,
            0,
            &CharShape {
                shade_color: 0xFFFF_FFFF,
                ..Default::default()
            },
        )
        .expect("write transparent char shade");
        write_char_pr(
            &mut writer,
            1,
            &CharShape {
                shade_color: 0x00FF_FFFF,
                ..Default::default()
            },
        )
        .expect("write white char shade");
        write_char_pr(
            &mut writer,
            2,
            &CharShape {
                shade_color: 0x0000_0000,
                ..Default::default()
            },
        )
        .expect("write black char shade");

        let xml = String::from_utf8(writer.into_inner()).expect("charPr XML must be UTF-8");

        assert_eq!(xml.matches(r#"shadeColor="none""#).count(), 1);
        assert_eq!(xml.matches(r##"shadeColor="#FFFFFF""##).count(), 1);
        assert_eq!(xml.matches(r##"shadeColor="#000000""##).count(), 1);
    }

    #[test]
    fn write_header_preserves_solid_border_fill_brush() {
        let mut doc = Document::default();
        doc.doc_info.border_fills.push(BorderFill {
            fill: Fill {
                fill_type: FillType::Solid,
                solid: Some(SolidFill {
                    background_color: 0x00E4F2CD,
                    pattern_color: 0x000000FF,
                    pattern_type: -1,
                }),
                alpha: 0,
                ..Default::default()
            },
            ..Default::default()
        });
        let ctx = SerializeContext::collect_from_document(&doc);

        let xml = String::from_utf8(write_header(&doc, &ctx).unwrap()).unwrap();

        assert!(xml.contains(
            r##"<hc:fillBrush><hc:winBrush faceColor="#CDF2E4" hatchColor="#FF0000" alpha="0"/></hc:fillBrush>"##
        ));
    }

    #[test]
    fn parsed_sample_solid_fill_survives_header_serialization() {
        let bytes = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let doc = parse_hwpx(bytes).expect("parse");
        let ctx = SerializeContext::collect_from_document(&doc);

        let xml = String::from_utf8(write_header(&doc, &ctx).unwrap()).unwrap();

        assert!(xml.contains(r##"<hc:winBrush faceColor="none" hatchColor="#999999" alpha="0"/>"##));
    }

    #[test]
    fn untouched_para_shape_writes_original_hwpx_fragment() {
        let raw = r#"<hh:paraPr id="7" custom="preserve"><hh:future value="1"/></hh:paraPr>"#;
        let mut writer = Writer::new(Vec::new());
        write_para_pr(
            &mut writer,
            7,
            &ParaShape {
                raw_hwpx_xml: Some(raw.to_string()),
                ..Default::default()
            },
        )
        .expect("write raw paraPr");

        assert_eq!(String::from_utf8(writer.into_inner()).unwrap(), raw);
    }

    #[test]
    fn raw_para_shape_canonicalizes_only_legacy_margin_child_namespaces() {
        let raw = r#"<hh:paraPr id="7" custom="preserve"><hh:margin><legacy:intent value="-3000"></legacy:intent><hh:left value="1000"/><hh:right value="500"/><hh:prev value="2400"/><hh:next value="800"/><vendor:future value="&lt;hh:intent&gt;"><vendor:margin><hh:right value="77"/></vendor:margin></vendor:future></hh:margin><hh:intent value="91"/></hh:paraPr>"#;
        let expected = r#"<hh:paraPr id="7" custom="preserve"><hh:margin><hc:intent value="-3000"></hc:intent><hc:left value="1000"/><hc:right value="500"/><hc:prev value="2400"/><hc:next value="800"/><vendor:future value="&lt;hh:intent&gt;"><vendor:margin><hh:right value="77"/></vendor:margin></vendor:future></hh:margin><hh:intent value="91"/></hh:paraPr>"#;
        let mut writer = Writer::new(Vec::new());
        write_para_pr(
            &mut writer,
            7,
            &ParaShape {
                raw_hwpx_xml: Some(raw.to_string()),
                ..Default::default()
            },
        )
        .expect("write raw paraPr");

        assert_eq!(String::from_utf8(writer.into_inner()).unwrap(), expected);
    }

    #[test]
    fn parsed_legacy_para_margin_namespaces_are_canonicalized_on_header_write() {
        let source = r#"<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head" xmlns:hc="http://www.hancom.co.kr/hwpml/2011/core"><hh:refList><hh:paraProperties itemCnt="1"><hh:paraPr id="0"><hh:margin><hh:intent value="-3000"/><hh:left value="1000"/><hh:right value="500"/><hh:prev value="2400"/><hh:next value="800"/></hh:margin></hh:paraPr></hh:paraProperties></hh:refList></hh:head>"#;
        let (doc_info, doc_properties) = parse_hwpx_header(source).expect("parse legacy header");
        let doc = Document {
            doc_info,
            doc_properties,
            ..Default::default()
        };
        let ctx = SerializeContext::collect_from_document(&doc);

        let written = String::from_utf8(write_header(&doc, &ctx).expect("write header"))
            .expect("header XML must be UTF-8");

        for name in ["intent", "left", "right", "prev", "next"] {
            assert!(written.contains(&format!("<hc:{name} ")));
            assert!(!written.contains(&format!("<hh:{name} ")));
        }
    }

    #[test]
    fn edited_para_shape_writes_all_supported_flags() {
        let mut writer = Writer::new(Vec::new());
        let ps = ParaShape {
            alignment: Alignment::Center,
            attr1: (3 << 2)
                | (1 << 5)
                | (1 << 7)
                | (0x0f << 16)
                | (3 << 20)
                | (1 << 22)
                | (3 << 28),
            attr2: (1 << 4) | (1 << 5),
            hwpx_condense: Some(17),
            hwpx_snap_to_grid: Some(false),
            hwpx_suppress_line_numbers: Some(true),
            hwpx_checked: Some(true),
            hwpx_line_wrap: Some("SQUEEZE".to_string()),
            ..Default::default()
        };
        write_para_pr(&mut writer, 0, &ps).expect("write paraPr");
        let xml = String::from_utf8(writer.into_inner()).unwrap();

        assert!(xml.contains(
            r#"condense="17" fontLineHeight="1" snapToGrid="0" suppressLineNumbers="1" checked="1""#
        ));
        assert!(xml.contains(r#"horizontal="CENTER" vertical="BOTTOM""#));
        assert!(xml.contains(r#"breakLatinWord="KEEP_HYPHEN" breakNonLatinWord="BREAK_WORD" widowOrphan="1" keepWithNext="1" keepLines="1" pageBreakBefore="1" lineWrap="SQUEEZE""#));
        assert!(xml.contains(r#"eAsianEng="1" eAsianNum="1""#));
        assert!(xml.contains(r#"connect="1" ignoreMargin="1""#));
    }
}
