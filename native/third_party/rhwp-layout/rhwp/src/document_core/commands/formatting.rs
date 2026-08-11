//! 글자모양/문단모양 조회·적용 관련 native 메서드

use super::super::helpers::{
    border_line_type_to_u8_val, build_tab_def_from_json, color_ref_to_css, json_has_border_keys,
    json_has_tab_keys, parse_char_shape_mods, parse_json_i16_array, parse_para_shape_mods,
};
use crate::document_core::DocumentCore;
use crate::error::HwpError;
use crate::model::control::Control;
use crate::model::event::DocumentEvent;
use crate::model::paragraph::Paragraph;
use crate::model::style::CharShapeMods;
use crate::renderer::composer::{ensure_reflow_supported, reflow_line_segs};
use crate::renderer::hwpunit_to_px;
use crate::renderer::page_layout::PageLayoutInfo;
use crate::renderer::style_resolver::{resolve_styles, ResolvedStyleSet};

pub(super) fn char_shape_mods_require_line_reflow(mods: &CharShapeMods) -> bool {
    mods.base_size.is_some()
        || mods.font_id.is_some()
        || mods.font_ids.is_some()
        || mods.ratios.is_some()
        || mods.spacings.is_some()
        || mods.relative_sizes.is_some()
        || mods.kerning.is_some()
        || mods.bold.is_some()
        || mods.italic.is_some()
        || mods.superscript.is_some()
        || mods.subscript.is_some()
}

impl DocumentCore {
    fn available_width_for_para_shape(
        &self,
        sec_idx: usize,
        para_shape_id: u16,
        styles: &ResolvedStyleSet,
    ) -> f64 {
        let section = &self.document.sections[sec_idx];
        let page_def = &section.section_def.page_def;
        let column_def = DocumentCore::find_initial_column_def(&section.paragraphs);
        let layout = PageLayoutInfo::from_page_def(page_def, &column_def, self.dpi);
        let col_width = layout
            .column_areas
            .first()
            .map(|a| a.width)
            .unwrap_or(layout.body_area.width);
        let para_style = styles.para_styles.get(para_shape_id as usize);
        let margin_left = para_style.map(|s| s.margin_left).unwrap_or(0.0);
        let margin_right = para_style.map(|s| s.margin_right).unwrap_or(0.0);
        (col_width - margin_left - margin_right).max(1.0)
    }

    fn available_width_for_cell_para_shape(
        &self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        para_shape_id: u16,
        styles: &ResolvedStyleSet,
    ) -> Result<f64, HwpError> {
        let para = self
            .document
            .sections
            .get(sec_idx)
            .and_then(|section| section.paragraphs.get(parent_para_idx))
            .ok_or_else(|| {
                HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, parent_para_idx))
            })?;

        let (available_width, para_margins_applied) = match para.controls.get(control_idx) {
            Some(Control::Table(table)) => {
                if cell_idx == 65534 {
                    let caption = table.caption.as_ref().ok_or_else(|| {
                        HwpError::RenderError("지정된 표 컨트롤에 캡션이 없습니다".to_string())
                    })?;
                    use crate::model::shape::CaptionDirection;
                    let width = match caption.direction {
                        CaptionDirection::Left | CaptionDirection::Right => caption.width,
                        _ => caption.max_width,
                    };
                    (hwpunit_to_px(width as i32, self.dpi), false)
                } else {
                    let cell = table.cells.get(cell_idx).ok_or_else(|| {
                        HwpError::RenderError(format!(
                            "셀 인덱스 {} 범위 초과 (총 {}개)",
                            cell_idx,
                            table.cells.len()
                        ))
                    })?;
                    (
                        DocumentCore::cell_paragraph_reflow_width(
                            cell,
                            &table.get_column_widths(),
                            table.padding,
                            para_shape_id,
                            styles,
                            self.dpi,
                        ),
                        true,
                    )
                }
            }
            Some(Control::Shape(shape)) => {
                let textbox =
                    super::super::helpers::get_textbox_from_shape(shape).ok_or_else(|| {
                        HwpError::RenderError("글상자 문단을 찾을 수 없음".to_string())
                    })?;
                let common = shape.common();
                let width_px = hwpunit_to_px(common.width as i32, self.dpi);
                let left_px = hwpunit_to_px(textbox.margin_left as i32, self.dpi);
                let right_px = hwpunit_to_px(textbox.margin_right as i32, self.dpi);
                ((width_px - left_px - right_px).max(1.0), false)
            }
            Some(Control::Picture(pic)) => {
                (hwpunit_to_px(pic.common.width as i32, self.dpi), false)
            }
            Some(_) => {
                return Err(HwpError::RenderError(
                    "셀 문단을 포함한 컨트롤이 아닙니다".to_string(),
                ));
            }
            None => {
                return Err(HwpError::RenderError(format!(
                    "컨트롤 인덱스 {} 범위 초과",
                    control_idx
                )));
            }
        };

        if para_margins_applied {
            return Ok(available_width);
        }
        let para_style = styles.para_styles.get(para_shape_id as usize);
        let margin_left = para_style.map(|s| s.margin_left).unwrap_or(0.0);
        let margin_right = para_style.map(|s| s.margin_right).unwrap_or(0.0);
        Ok((available_width - margin_left - margin_right).max(1.0))
    }

    fn reflow_body_paragraph_line_segs(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        para_shape_id: u16,
    ) {
        let styles = resolve_styles(&self.document.doc_info, self.dpi);
        let available_width = self.available_width_for_para_shape(sec_idx, para_shape_id, &styles);
        if let Err(error) = reflow_line_segs(
            &mut self.document.sections[sec_idx].paragraphs[para_idx],
            available_width,
            &styles,
            self.dpi,
        ) {
            eprintln!("REFLOW_SKIPPED: {error}");
        }
    }

    fn reflow_cell_paragraph_line_segs(
        &mut self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        para_shape_id: u16,
    ) -> Result<(), HwpError> {
        let dpi = self.dpi;
        let styles = resolve_styles(&self.document.doc_info, dpi);
        let available_width = self.available_width_for_cell_para_shape(
            sec_idx,
            parent_para_idx,
            control_idx,
            cell_idx,
            para_shape_id,
            &styles,
        )?;
        let cell_para = self.get_cell_paragraph_mut(
            sec_idx,
            parent_para_idx,
            control_idx,
            cell_idx,
            cell_para_idx,
        )?;
        reflow_line_segs(cell_para, available_width, &styles, dpi)?;
        Ok(())
    }

    pub fn get_char_properties_at_native(
        &self,
        sec_idx: usize,
        para_idx: usize,
        char_offset: usize,
    ) -> Result<String, HwpError> {
        let section = self
            .document
            .sections
            .get(sec_idx)
            .ok_or_else(|| HwpError::RenderError(format!("구역 {} 범위 초과", sec_idx)))?;
        let para = section
            .paragraphs
            .get(para_idx)
            .ok_or_else(|| HwpError::RenderError(format!("문단 {} 범위 초과", para_idx)))?;
        Ok(self.build_char_properties_json(para, char_offset))
    }

    /// 셀 내부 문단의 글자 속성 조회 (네이티브)
    pub fn get_cell_char_properties_at_native(
        &self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        char_offset: usize,
    ) -> Result<String, HwpError> {
        let para = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
        Ok(self.build_char_properties_json(para, char_offset))
    }

    /// 캐럿 위치의 문단 속성 조회 (네이티브)
    pub fn get_para_properties_at_native(
        &self,
        sec_idx: usize,
        para_idx: usize,
    ) -> Result<String, HwpError> {
        use crate::model::control::Control;
        use crate::model::style::HeadType;
        let section = self
            .document
            .sections
            .get(sec_idx)
            .ok_or_else(|| HwpError::RenderError(format!("구역 {} 범위 초과", sec_idx)))?;
        let para = section
            .paragraphs
            .get(para_idx)
            .ok_or_else(|| HwpError::RenderError(format!("문단 {} 범위 초과", para_idx)))?;
        let mut json = self.build_para_properties_json(para.para_shape_id, sec_idx);

        // 번호 시작 방식 판별: numbering_id 패턴 기반
        let ps = self.styles.para_styles.get(para.para_shape_id as usize);
        let head_type = ps.map(|s| s.head_type).unwrap_or(HeadType::None);
        if head_type != HeadType::None {
            let cur_nid = ps.map(|s| s.numbering_id).unwrap_or(0);
            // NewNumber 컨트롤 체크
            let new_number = para.controls.iter().find_map(|c| {
                if let Control::NewNumber(nn) = c {
                    Some(nn.number)
                } else {
                    None
                }
            });
            let (mode, start_num) = if let Some(num) = new_number {
                (2, num as u32) // 새 번호 목록 시작 (NewNumber 컨트롤)
            } else {
                // 이전 번호 문단의 numbering_id를 역순 스캔
                let mut prev_nid: Option<u16> = None;
                let mut seen_before = false;
                for pi in (0..para_idx).rev() {
                    let pp = &section.paragraphs[pi];
                    let pps = self.styles.para_styles.get(pp.para_shape_id as usize);
                    let pht = pps.map(|s| s.head_type).unwrap_or(HeadType::None);
                    if pht == HeadType::None {
                        continue;
                    }
                    let pnid = pps.map(|s| s.numbering_id).unwrap_or(0);
                    if prev_nid.is_none() {
                        prev_nid = Some(pnid);
                    }
                    if pnid == cur_nid {
                        seen_before = true;
                        break;
                    }
                }
                match (prev_nid, seen_before) {
                    (Some(pid), _) if pid == cur_nid => (0, 1), // 앞 번호 이어
                    (_, true) => (1, 1),                        // 이전 번호 이어
                    _ => (2, 1),                                // 새 번호 시작
                }
            };
            json.pop(); // 마지막 '}' 제거
            json.push_str(&format!(
                ",\"numberingRestartMode\":{},\"numberingStartNum\":{}}}",
                mode, start_num
            ));
        }

        Ok(json)
    }

    /// 셀 내부 문단의 문단 속성 조회 (네이티브)
    pub fn get_cell_para_properties_at_native(
        &self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
    ) -> Result<String, HwpError> {
        let para = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
        Ok(self.build_para_properties_json(para.para_shape_id, sec_idx))
    }

    /// 글자 속성 JSON 생성 헬퍼
    pub(crate) fn build_char_properties_json(
        &self,
        para: &crate::model::paragraph::Paragraph,
        char_offset: usize,
    ) -> String {
        let char_shape_id = para.char_shape_id_at(char_offset).unwrap_or(0);
        let style = self.styles.char_styles.get(char_shape_id as usize);

        match style {
            Some(cs) => {
                use crate::model::style::UnderlineType;
                use crate::renderer::style_resolver::detect_lang_category;

                // 캐럿 위치 문자의 언어 카테고리를 판별하여 해당 폰트 반환
                let lang_index = para
                    .text
                    .chars()
                    .nth(char_offset)
                    .map(|ch| detect_lang_category(ch))
                    .unwrap_or(0);
                let font_family_raw = cs.font_family_for_lang(lang_index);
                let font_family =
                    crate::renderer::style_resolver::primary_font_name(&font_family_raw);

                let escaped_font = super::super::helpers::json_escape(font_family);
                let underline = !matches!(cs.underline, UnderlineType::None);
                let underline_type_str = match cs.underline {
                    UnderlineType::None => "None",
                    UnderlineType::Bottom => "Bottom",
                    UnderlineType::Top => "Top",
                };

                // raw CharShape에서 추가 속성 읽기
                let raw_cs = self
                    .document
                    .doc_info
                    .char_shapes
                    .get(char_shape_id as usize);
                let base_size = raw_cs.map(|s| s.base_size).unwrap_or(1000);

                // 언어별 글꼴 이름 배열 (원본 폰트명만, 폴백 제외)
                let font_families: Vec<String> = (0..7usize)
                    .map(|i| {
                        let name = cs.font_family_for_lang(i);
                        let primary = crate::renderer::style_resolver::primary_font_name(&name);
                        super::super::helpers::json_escape(primary)
                    })
                    .collect();
                let font_families_json = format!(
                    "[{}]",
                    font_families
                        .iter()
                        .map(|f| format!("\"{}\"", f))
                        .collect::<Vec<_>>()
                        .join(",")
                );

                // 언어별 수치 배열
                let (ratios, spacings, relative_sizes, char_offsets) = match raw_cs {
                    Some(s) => (s.ratios, s.spacings, s.relative_sizes, s.char_offsets),
                    None => ([100u8; 7], [0i8; 7], [100u8; 7], [0i8; 7]),
                };
                let ratios_json = format!(
                    "[{}]",
                    ratios
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let spacings_json = format!(
                    "[{}]",
                    spacings
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let relative_sizes_json = format!(
                    "[{}]",
                    relative_sizes
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let char_offsets_json = format!(
                    "[{}]",
                    char_offsets
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );

                let (
                    shadow_type,
                    shadow_color,
                    shadow_offset_x,
                    shadow_offset_y,
                    outline_type,
                    subscript,
                    superscript,
                    shade_color,
                    emboss,
                    engrave,
                    emphasis_dot,
                    underline_shape,
                    strike_shape,
                    kerning,
                ) = match raw_cs {
                    Some(s) => (
                        s.shadow_type,
                        s.shadow_color,
                        s.shadow_offset_x,
                        s.shadow_offset_y,
                        s.outline_type,
                        s.subscript,
                        s.superscript,
                        s.shade_color,
                        s.emboss,
                        s.engrave,
                        s.emphasis_dot,
                        s.underline_shape,
                        s.strike_shape,
                        s.kerning,
                    ),
                    None => (
                        0, 0xB2B2B2, 0i8, 0i8, 0, false, false, 0xFFFFFF, false, false, 0, 0, 0,
                        false,
                    ),
                };

                // 글자 테두리/배경 정보
                let border_fill_json = self.build_char_border_fill_json(raw_cs);

                format!(
                    concat!(
                        "{{\"fontFamily\":\"{}\",\"fontSize\":{},\"bold\":{},\"italic\":{},",
                        "\"underline\":{},\"underlineType\":\"{}\",\"underlineColor\":\"{}\",",
                        "\"strikethrough\":{},\"strikeColor\":\"{}\",",
                        "\"textColor\":\"{}\",\"shadeColor\":\"{}\",",
                        "\"shadowType\":{},\"shadowColor\":\"{}\",\"shadowOffsetX\":{},\"shadowOffsetY\":{},",
                        "\"outlineType\":{},",
                        "\"subscript\":{},\"superscript\":{},",
                        "\"emboss\":{},\"engrave\":{},",
                        "\"emphasisDot\":{},\"underlineShape\":{},\"strikeShape\":{},\"kerning\":{},",
                        "\"charShapeId\":{},",
                        "\"fontFamilies\":{},",
                        "\"ratios\":{},\"spacings\":{},\"relativeSizes\":{},\"charOffsets\":{},",
                        "{}",
                        "}}"
                    ),
                    escaped_font, base_size, cs.bold, cs.italic,
                    underline, underline_type_str, color_ref_to_css(cs.underline_color),
                    cs.strikethrough, color_ref_to_css(raw_cs.map(|s| s.strike_color).unwrap_or(0)),
                    color_ref_to_css(cs.text_color), color_ref_to_css(shade_color),
                    shadow_type, color_ref_to_css(shadow_color), shadow_offset_x, shadow_offset_y,
                    outline_type,
                    subscript, superscript,
                    emboss, engrave,
                    emphasis_dot, underline_shape, strike_shape, kerning,
                    char_shape_id,
                    font_families_json,
                    ratios_json, spacings_json, relative_sizes_json, char_offsets_json,
                    border_fill_json,
                )
            }
            None => {
                format!(
                    concat!(
                        "{{\"fontFamily\":\"sans-serif\",\"fontSize\":1000,\"bold\":false,\"italic\":false,",
                        "\"underline\":false,\"underlineType\":\"None\",\"underlineColor\":\"#000000\",",
                        "\"strikethrough\":false,\"strikeColor\":\"#000000\",",
                        "\"textColor\":\"#000000\",\"shadeColor\":\"#ffffff\",",
                        "\"shadowType\":0,\"shadowColor\":\"#b2b2b2\",\"shadowOffsetX\":0,\"shadowOffsetY\":0,",
                        "\"outlineType\":0,",
                        "\"subscript\":false,\"superscript\":false,",
                        "\"emboss\":false,\"engrave\":false,",
                        "\"emphasisDot\":0,\"underlineShape\":0,\"strikeShape\":0,\"kerning\":false,",
                        "\"charShapeId\":{},",
                        "\"fontFamilies\":[\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\"],",
                        "\"ratios\":[100,100,100,100,100,100,100],\"spacings\":[0,0,0,0,0,0,0],",
                        "\"relativeSizes\":[100,100,100,100,100,100,100],\"charOffsets\":[0,0,0,0,0,0,0],",
                        "\"borderFillId\":0,",
                        "\"borderLeft\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderRight\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderTop\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderBottom\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0",
                        "}}"
                    ),
                    char_shape_id
                )
            }
        }
    }

    /// charShapeId로 직접 글자 속성 JSON을 빌드 (스타일 상세 조회용)
    pub(crate) fn build_char_properties_json_by_id(&self, char_shape_id: u16) -> String {
        let style = self.styles.char_styles.get(char_shape_id as usize);
        match style {
            Some(cs) => {
                use crate::model::style::UnderlineType;
                // 한글(0) 언어를 기본으로 사용
                let font_family_raw = cs.font_family_for_lang(0);
                let font_family =
                    crate::renderer::style_resolver::primary_font_name(&font_family_raw);
                let escaped_font = super::super::helpers::json_escape(font_family);
                let underline = !matches!(cs.underline, UnderlineType::None);
                let underline_type_str = match cs.underline {
                    UnderlineType::None => "None",
                    UnderlineType::Bottom => "Bottom",
                    UnderlineType::Top => "Top",
                };
                let raw_cs = self
                    .document
                    .doc_info
                    .char_shapes
                    .get(char_shape_id as usize);
                let base_size = raw_cs.map(|s| s.base_size).unwrap_or(1000);
                let font_families: Vec<String> = (0..7usize)
                    .map(|i| {
                        let name = cs.font_family_for_lang(i);
                        let primary = crate::renderer::style_resolver::primary_font_name(&name);
                        super::super::helpers::json_escape(primary)
                    })
                    .collect();
                let font_families_json = format!(
                    "[{}]",
                    font_families
                        .iter()
                        .map(|f| format!("\"{}\"", f))
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let (ratios, spacings, relative_sizes, char_offsets) = match raw_cs {
                    Some(s) => (s.ratios, s.spacings, s.relative_sizes, s.char_offsets),
                    None => ([100u8; 7], [0i8; 7], [100u8; 7], [0i8; 7]),
                };
                let ratios_json = format!(
                    "[{}]",
                    ratios
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let spacings_json = format!(
                    "[{}]",
                    spacings
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let relative_sizes_json = format!(
                    "[{}]",
                    relative_sizes
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let char_offsets_json = format!(
                    "[{}]",
                    char_offsets
                        .iter()
                        .map(|v| v.to_string())
                        .collect::<Vec<_>>()
                        .join(",")
                );
                let (
                    shadow_type,
                    shadow_color,
                    shadow_offset_x,
                    shadow_offset_y,
                    outline_type,
                    subscript,
                    superscript,
                    shade_color,
                    emboss,
                    engrave,
                    emphasis_dot,
                    underline_shape,
                    strike_shape,
                    kerning,
                ) = match raw_cs {
                    Some(s) => (
                        s.shadow_type,
                        s.shadow_color,
                        s.shadow_offset_x,
                        s.shadow_offset_y,
                        s.outline_type,
                        s.subscript,
                        s.superscript,
                        s.shade_color,
                        s.emboss,
                        s.engrave,
                        s.emphasis_dot,
                        s.underline_shape,
                        s.strike_shape,
                        s.kerning,
                    ),
                    None => (
                        0, 0xB2B2B2, 0i8, 0i8, 0, false, false, 0xFFFFFF, false, false, 0, 0, 0,
                        false,
                    ),
                };
                let border_fill_json = self.build_char_border_fill_json(raw_cs);
                format!(
                    concat!(
                        "{{\"fontFamily\":\"{}\",\"fontSize\":{},\"bold\":{},\"italic\":{},",
                        "\"underline\":{},\"underlineType\":\"{}\",\"underlineColor\":\"{}\",",
                        "\"strikethrough\":{},\"strikeColor\":\"{}\",",
                        "\"textColor\":\"{}\",\"shadeColor\":\"{}\",",
                        "\"shadowType\":{},\"shadowColor\":\"{}\",\"shadowOffsetX\":{},\"shadowOffsetY\":{},",
                        "\"outlineType\":{},",
                        "\"subscript\":{},\"superscript\":{},",
                        "\"emboss\":{},\"engrave\":{},",
                        "\"emphasisDot\":{},\"underlineShape\":{},\"strikeShape\":{},\"kerning\":{},",
                        "\"charShapeId\":{},",
                        "\"fontFamilies\":{},",
                        "\"ratios\":{},\"spacings\":{},\"relativeSizes\":{},\"charOffsets\":{},",
                        "{}",
                        "}}"
                    ),
                    escaped_font, base_size, cs.bold, cs.italic,
                    underline, underline_type_str, color_ref_to_css(cs.underline_color),
                    cs.strikethrough, color_ref_to_css(raw_cs.map(|s| s.strike_color).unwrap_or(0)),
                    color_ref_to_css(cs.text_color), color_ref_to_css(shade_color),
                    shadow_type, color_ref_to_css(shadow_color), shadow_offset_x, shadow_offset_y,
                    outline_type,
                    subscript, superscript,
                    emboss, engrave,
                    emphasis_dot, underline_shape, strike_shape, kerning,
                    char_shape_id,
                    font_families_json,
                    ratios_json, spacings_json, relative_sizes_json, char_offsets_json,
                    border_fill_json,
                )
            }
            None => {
                format!(
                    concat!(
                        "{{\"fontFamily\":\"sans-serif\",\"fontSize\":1000,\"bold\":false,\"italic\":false,",
                        "\"underline\":false,\"underlineType\":\"None\",\"underlineColor\":\"#000000\",",
                        "\"strikethrough\":false,\"strikeColor\":\"#000000\",",
                        "\"textColor\":\"#000000\",\"shadeColor\":\"#ffffff\",",
                        "\"shadowType\":0,\"shadowColor\":\"#b2b2b2\",\"shadowOffsetX\":0,\"shadowOffsetY\":0,",
                        "\"outlineType\":0,",
                        "\"subscript\":false,\"superscript\":false,",
                        "\"emboss\":false,\"engrave\":false,",
                        "\"emphasisDot\":0,\"underlineShape\":0,\"strikeShape\":0,\"kerning\":false,",
                        "\"charShapeId\":{},",
                        "\"fontFamilies\":[\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\",\"sans-serif\"],",
                        "\"ratios\":[100,100,100,100,100,100,100],\"spacings\":[0,0,0,0,0,0,0],",
                        "\"relativeSizes\":[100,100,100,100,100,100,100],\"charOffsets\":[0,0,0,0,0,0,0],",
                        "\"borderFillId\":0,",
                        "\"borderLeft\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderRight\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderTop\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderBottom\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0",
                        "}}"
                    ),
                    char_shape_id
                )
            }
        }
    }

    /// 글자 테두리/배경 JSON 헬퍼 — CharShape의 border_fill_id를 참조하여 BorderFill 정보를 JSON 문자열로 반환
    pub(crate) fn build_char_border_fill_json(
        &self,
        raw_cs: Option<&crate::model::style::CharShape>,
    ) -> String {
        let bf_id = raw_cs.map(|s| s.border_fill_id).unwrap_or(0);
        if bf_id == 0 {
            return concat!(
                "\"borderFillId\":0,",
                "\"borderLeft\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                "\"borderRight\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                "\"borderTop\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                "\"borderBottom\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0"
            ).to_string();
        }
        let bf = self
            .document
            .doc_info
            .border_fills
            .get((bf_id - 1) as usize);
        match bf {
            Some(bf) => {
                use crate::model::style::FillType;
                let dir_names = ["Left", "Right", "Top", "Bottom"];
                let borders_json: Vec<String> = bf.borders.iter().enumerate().map(|(i, b)| {
                    format!(
                        "\"border{}\":{{\"type\":{},\"width\":{},\"color\":\"{}\"}}",
                        dir_names[i],
                        border_line_type_to_u8_val(b.line_type),
                        b.width,
                        color_ref_to_css(b.color),
                    )
                }).collect();
                let (fill_type_str, fill_color, pat_color, pat_type) = match &bf.fill.solid {
                    Some(sf) if bf.fill.fill_type == FillType::Solid => {
                        ("solid", color_ref_to_css(sf.background_color),
                         color_ref_to_css(sf.pattern_color), sf.pattern_type)
                    }
                    _ => ("none", "#ffffff".to_string(), "#000000".to_string(), 0),
                };
                format!(
                    "\"borderFillId\":{},{},\"fillType\":\"{}\",\"fillColor\":\"{}\",\"patternColor\":\"{}\",\"patternType\":{}",
                    bf_id,
                    borders_json.join(","),
                    fill_type_str, fill_color, pat_color, pat_type,
                )
            }
            None => {
                concat!(
                    "\"borderFillId\":0,",
                    "\"borderLeft\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                    "\"borderRight\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                    "\"borderTop\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                    "\"borderBottom\":{\"type\":0,\"width\":0,\"color\":\"#000000\"},",
                    "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0"
                ).to_string()
            }
        }
    }

    /// 문단 속성 JSON 생성 헬퍼
    pub(crate) fn build_para_properties_json(&self, para_shape_id: u16, sec_idx: usize) -> String {
        use crate::model::style::{Alignment, FillType, HeadType};
        let ps = self.styles.para_styles.get(para_shape_id as usize);

        // 탭 정의 조회
        let raw_ps = self
            .document
            .doc_info
            .para_shapes
            .get(para_shape_id as usize);
        let tab_def_id = raw_ps.map(|p| p.tab_def_id).unwrap_or(0);
        let tab_def = self.document.doc_info.tab_defs.get(tab_def_id as usize);
        let tab_auto_left = tab_def.map(|td| td.auto_tab_left).unwrap_or(false);
        let tab_auto_right = tab_def.map(|td| td.auto_tab_right).unwrap_or(false);
        let tab_stops_json = tab_def
            .map(|td| {
                td.tabs
                    .iter()
                    .map(|t| {
                        format!(
                            "{{\"position\":{},\"type\":{},\"fill\":{}}}",
                            t.position, t.tab_type, t.fill_type
                        )
                    })
                    .collect::<Vec<_>>()
                    .join(",")
            })
            .unwrap_or_default();
        let default_tab_spacing = self
            .document
            .sections
            .get(sec_idx)
            .map(|s| s.section_def.default_tab_spacing)
            .unwrap_or(4000);

        // 테두리/배경 조회
        let bf_id = raw_ps.map(|p| p.border_fill_id).unwrap_or(0);
        let border_spacing = raw_ps.map(|p| p.border_spacing).unwrap_or([0; 4]);
        let border_fill_json = if bf_id > 0 {
            if let Some(bf) = self
                .document
                .doc_info
                .border_fills
                .get((bf_id - 1) as usize)
            {
                let dir_names = ["Left", "Right", "Top", "Bottom"];
                let borders: Vec<String> = bf
                    .borders
                    .iter()
                    .enumerate()
                    .map(|(i, b)| {
                        format!(
                            "\"border{}\":{{\"type\":{},\"width\":{},\"color\":\"{}\"}}",
                            dir_names[i],
                            border_line_type_to_u8_val(b.line_type),
                            b.width,
                            color_ref_to_css(b.color),
                        )
                    })
                    .collect();
                let (fill_type_str, fill_color, pat_color, pat_type) = match &bf.fill.solid {
                    Some(sf) if bf.fill.fill_type == FillType::Solid => (
                        "solid",
                        color_ref_to_css(sf.background_color),
                        color_ref_to_css(sf.pattern_color),
                        sf.pattern_type,
                    ),
                    _ => ("none", "#ffffff".to_string(), "#000000".to_string(), 0),
                };
                format!(
                    "\"borderFillId\":{},{},\"fillType\":\"{}\",\"fillColor\":\"{}\",\"patternColor\":\"{}\",\"patternType\":{}",
                    bf_id, borders.join(","), fill_type_str, fill_color, pat_color, pat_type,
                )
            } else {
                format!(
                    concat!(
                        "\"borderFillId\":0,",
                        "\"borderLeft\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderRight\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderTop\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderBottom\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0"
                    )
                )
            }
        } else {
            format!(
                concat!(
                    "\"borderFillId\":0,",
                    "\"borderLeft\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                    "\"borderRight\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                    "\"borderTop\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                    "\"borderBottom\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                    "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0"
                )
            )
        };

        match ps {
            Some(ps) => {
                let align_str = match ps.alignment {
                    Alignment::Justify => "justify",
                    Alignment::Left => "left",
                    Alignment::Right => "right",
                    Alignment::Center => "center",
                    Alignment::Distribute => "distribute",
                    Alignment::Split => "split",
                };
                let head_str = match ps.head_type {
                    HeadType::None => "None",
                    HeadType::Outline => "Outline",
                    HeadType::Number => "Number",
                    HeadType::Bullet => "Bullet",
                };
                // 원본 ParaShape에서 attr 비트 추출
                let (a1, a2) = raw_ps.map(|r| (r.attr1, r.attr2)).unwrap_or((0, 0));
                let widow_orphan = (a1 >> 16) & 1 != 0;
                let keep_with_next = (a1 >> 17) & 1 != 0;
                let keep_lines = (a1 >> 18) & 1 != 0;
                let page_break_before = (a1 >> 19) & 1 != 0;
                let font_line_height = (a1 >> 22) & 1 != 0;
                let single_line = (a2 & 0x03) != 0;
                let auto_space_kr_en = (a2 >> 4) & 1 != 0;
                let auto_space_kr_num = (a2 >> 5) & 1 != 0;
                let vertical_align = (a1 >> 20) & 0x03;
                let english_break_unit = (a1 >> 5) & 0x03;
                let korean_break_unit = (a1 >> 7) & 0x01;
                let border_connect = (a1 >> 28) & 1 != 0;
                let border_ignore_margin = (a1 >> 29) & 1 != 0;
                format!(
                    concat!(
                        "{{\"alignment\":\"{}\",\"lineSpacing\":{:.1},\"lineSpacingType\":\"{:?}\",",
                        "\"marginLeft\":{:.1},\"marginRight\":{:.1},\"indent\":{:.1},",
                        "\"spacingBefore\":{:.1},\"spacingAfter\":{:.1},\"paraShapeId\":{},",
                        "\"headType\":\"{}\",\"paraLevel\":{},\"numberingId\":{},",
                        "\"widowOrphan\":{},\"keepWithNext\":{},\"keepLines\":{},\"pageBreakBefore\":{},",
                        "\"fontLineHeight\":{},\"singleLine\":{},",
                        "\"autoSpaceKrEn\":{},\"autoSpaceKrNum\":{},\"verticalAlign\":{},",
                        "\"englishBreakUnit\":{},\"koreanBreakUnit\":{},",
                        "\"tabAutoLeft\":{},\"tabAutoRight\":{},\"tabStops\":[{}],\"defaultTabSpacing\":{},",
                        "{},\"borderConnect\":{},\"borderIgnoreMargin\":{},\"borderSpacing\":[{},{},{},{}]}}"
                    ),
                    align_str,
                    ps.line_spacing, ps.line_spacing_type,
                    ps.margin_left, ps.margin_right, ps.indent,
                    // spacing_before/after는 원본 HWPUNIT → px (1x) 변환 (Task #9)
                    // ResolvedParaStyle은 /2.0이 적용되어 UI 표시에 부적합
                    raw_ps.map(|r| crate::renderer::hwpunit_to_px(r.spacing_before, self.dpi)).unwrap_or(ps.spacing_before),
                    raw_ps.map(|r| crate::renderer::hwpunit_to_px(r.spacing_after, self.dpi)).unwrap_or(ps.spacing_after),
                    para_shape_id,
                    head_str, ps.para_level, ps.numbering_id,
                    widow_orphan, keep_with_next, keep_lines, page_break_before,
                    font_line_height, single_line,
                    auto_space_kr_en, auto_space_kr_num, vertical_align,
                    english_break_unit, korean_break_unit,
                    tab_auto_left, tab_auto_right, tab_stops_json, default_tab_spacing,
                    border_fill_json,
                    border_connect, border_ignore_margin,
                    border_spacing[0], border_spacing[1], border_spacing[2], border_spacing[3],
                )
            }
            None => {
                format!(
                    concat!(
                        "{{\"alignment\":\"justify\",\"lineSpacing\":160.0,\"lineSpacingType\":\"Percent\",",
                        "\"marginLeft\":0.0,\"marginRight\":0.0,\"indent\":0.0,",
                        "\"spacingBefore\":0.0,\"spacingAfter\":0.0,\"paraShapeId\":{},",
                        "\"headType\":\"None\",\"paraLevel\":0,\"numberingId\":0,",
                        "\"widowOrphan\":false,\"keepWithNext\":false,\"keepLines\":false,\"pageBreakBefore\":false,",
                        "\"fontLineHeight\":false,\"singleLine\":false,",
                        "\"autoSpaceKrEn\":false,\"autoSpaceKrNum\":false,\"verticalAlign\":0,",
                        "\"englishBreakUnit\":0,\"koreanBreakUnit\":0,",
                        "\"tabAutoLeft\":false,\"tabAutoRight\":false,\"tabStops\":[],\"defaultTabSpacing\":{},",
                        "\"borderFillId\":0,",
                        "\"borderLeft\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderRight\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderTop\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"borderBottom\":{{\"type\":0,\"width\":0,\"color\":\"#000000\"}},",
                        "\"fillType\":\"none\",\"fillColor\":\"#ffffff\",\"patternColor\":\"#000000\",\"patternType\":0,",
                        "\"borderConnect\":false,\"borderIgnoreMargin\":false,\"borderSpacing\":[0,0,0,0]}}"
                    ),
                    para_shape_id, default_tab_spacing
                )
            }
        }
    }

    /// 글꼴 이름으로 font_id를 조회하거나 새로 생성한다 (네이티브).
    pub fn find_or_create_font_id_native(&mut self, name: &str) -> i32 {
        let font_faces = &self.document.doc_info.font_faces;

        // 한글(0번) 카테고리에서 검색
        if !font_faces.is_empty() {
            for (idx, font) in font_faces[0].iter().enumerate() {
                if font.name == name {
                    return idx as i32;
                }
            }
        }

        // 없으면 7개 전체 카테고리에 동일 이름으로 신규 등록
        let new_font = crate::model::style::Font {
            raw_data: None,
            raw_hwpx_xml: None,
            name: name.to_string(),
            alt_type: 0,
            alt_name: None,
            default_name: None,
        };

        let font_faces = &mut self.document.doc_info.font_faces;
        // font_faces가 7개 미만이면 확장
        while font_faces.len() < 7 {
            font_faces.push(Vec::new());
        }

        let new_id = font_faces[0].len();
        for lang in 0..7 {
            font_faces[lang].push(new_font.clone());
        }

        // raw_stream 보존: 7개 언어 카테고리에 FACE_NAME surgical insert
        if let Some(ref mut raw) = self.document.doc_info.raw_stream {
            let face_data = crate::serializer::doc_info::serialize_face_name(&new_font);
            let _ = crate::serializer::doc_info::surgical_insert_font_all_langs(raw, &face_data);
        }
        new_id as i32
    }

    /// 특정 언어 카테고리에서 글꼴 이름으로 ID를 찾거나, 없으면 해당 카테고리에만 등록한다.
    pub fn find_or_create_font_id_for_lang(&mut self, lang: usize, name: &str) -> i32 {
        if lang >= 7 {
            return -1;
        }
        let font_faces = &self.document.doc_info.font_faces;
        if font_faces.len() <= lang {
            return -1;
        }

        // 해당 언어 카테고리에서 검색
        for (idx, font) in font_faces[lang].iter().enumerate() {
            if font.name == name {
                return idx as i32;
            }
        }

        // 없으면 해당 카테고리에만 등록 (다른 언어 카테고리 font_faces 길이 맞추기)
        let new_font = crate::model::style::Font {
            raw_data: None,
            raw_hwpx_xml: None,
            name: name.to_string(),
            alt_type: 0,
            alt_name: None,
            default_name: None,
        };

        let font_faces = &mut self.document.doc_info.font_faces;
        while font_faces.len() < 7 {
            font_faces.push(Vec::new());
        }

        // 모든 카테고리의 길이를 맞추기 위해 전체에 등록
        let new_id = font_faces[lang].len();
        for l in 0..7 {
            if l == lang {
                font_faces[l].push(new_font.clone());
            } else {
                // 다른 카테고리에는 placeholder 등록 (길이 동기화)
                let placeholder = if !font_faces[l].is_empty() {
                    // 첫 번째 폰트를 복제 (기본 글꼴)
                    font_faces[l][0].clone()
                } else {
                    new_font.clone()
                };
                font_faces[l].push(placeholder);
            }
        }

        // raw_stream 보존
        if let Some(ref mut raw) = self.document.doc_info.raw_stream {
            let face_data = crate::serializer::doc_info::serialize_face_name(&new_font);
            let _ = crate::serializer::doc_info::surgical_insert_font_all_langs(raw, &face_data);
        }
        new_id as i32
    }

    /// 글자 서식 적용 (네이티브) — 본문 문단
    pub fn apply_char_format_native(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        start_offset: usize,
        end_offset: usize,
        props_json: &str,
    ) -> Result<String, HwpError> {
        if sec_idx >= self.document.sections.len() {
            return Err(HwpError::RenderError(format!("구역 {} 범위 초과", sec_idx)));
        }
        if para_idx >= self.document.sections[sec_idx].paragraphs.len() {
            return Err(HwpError::RenderError(format!(
                "문단 {} 범위 초과",
                para_idx
            )));
        }
        ensure_reflow_supported(
            &self.document.sections[sec_idx].paragraphs[para_idx],
            &self.styles,
        )?;

        let mut mods = parse_char_shape_mods(props_json);
        // border/fill JSON이 있으면 BorderFill 생성/재사용하여 border_fill_id 설정
        if json_has_border_keys(props_json) {
            let bf_id = self.create_border_fill_from_json(props_json);
            mods.border_fill_id = Some(bf_id);
        }
        self.apply_char_mods_to_paragraph(sec_idx, para_idx, start_offset, end_offset, &mods);

        // 글자 폭/높이에 영향을 주는 서식은 기존 LineSeg를 그대로 쓰면 줄 수가 남는다.
        if char_shape_mods_require_line_reflow(&mods) {
            let para_shape_id = self.document.sections[sec_idx].paragraphs[para_idx].para_shape_id;
            self.reflow_body_paragraph_line_segs(sec_idx, para_idx, para_shape_id);
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::CharFormatChanged {
            section: sec_idx,
            para: para_idx,
            start: start_offset,
            end: end_offset,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 글자 서식 적용 (네이티브) — 셀 내 문단
    pub fn apply_char_format_in_cell_native(
        &mut self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        start_offset: usize,
        end_offset: usize,
        props_json: &str,
    ) -> Result<String, HwpError> {
        let para = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
        ensure_reflow_supported(para, &self.styles)?;

        let mut mods = parse_char_shape_mods(props_json);
        if json_has_border_keys(props_json) {
            let bf_id = self.create_border_fill_from_json(props_json);
            mods.border_fill_id = Some(bf_id);
        }

        let (ranges, empty_base_id) = {
            let para = self
                .get_cell_paragraph_ref(
                    sec_idx,
                    parent_para_idx,
                    control_idx,
                    cell_idx,
                    cell_para_idx,
                )
                .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
            let ranges = para.char_shape_ranges_in_char_range(start_offset, end_offset);
            let empty_base_id = if ranges.is_empty()
                && start_offset == 0
                && end_offset == 0
                && para.char_offsets.is_empty()
            {
                Some(
                    para.char_shapes
                        .first()
                        .map(|shape| shape.char_shape_id)
                        .unwrap_or(0),
                )
            } else {
                None
            };
            (ranges, empty_base_id)
        };

        if let Some(base_id) = empty_base_id {
            let new_id = self.document.find_or_create_char_shape(base_id, &mods);
            let cell_para = self.get_cell_paragraph_mut(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )?;
            cell_para.char_shapes.clear();
            cell_para
                .char_shapes
                .push(crate::model::paragraph::CharShapeRef {
                    start_pos: 0,
                    char_shape_id: new_id,
                });
        }
        for (range_start, range_end, base_id) in ranges {
            let new_id = self.document.find_or_create_char_shape(base_id, &mods);
            let cell_para = self.get_cell_paragraph_mut(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )?;
            cell_para.apply_char_shape_range(range_start, range_end, new_id);
        }

        // 글자 폭/높이에 영향을 주는 서식은 셀 폭 기준으로 다시 줄을 나눠야 한다.
        if char_shape_mods_require_line_reflow(&mods) {
            let para_shape_id = self
                .get_cell_paragraph_ref(
                    sec_idx,
                    parent_para_idx,
                    control_idx,
                    cell_idx,
                    cell_para_idx,
                )
                .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?
                .para_shape_id;
            self.reflow_cell_paragraph_line_segs(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
                para_shape_id,
            )?;

            // 표 dirty 마킹 — 셀 높이 재계산 필요
            if let Control::Table(ref mut t) =
                self.document.sections[sec_idx].paragraphs[parent_para_idx].controls[control_idx]
            {
                t.dirty = true;
            }
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::CharFormatChanged {
            section: sec_idx,
            para: parent_para_idx,
            start: start_offset,
            end: end_offset,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 기존 CharShape ID를 문단 범위에 직접 적용한다.
    pub fn set_char_shape_id_native(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        start_offset: usize,
        end_offset: usize,
        char_shape_id: u32,
    ) -> Result<String, HwpError> {
        if char_shape_id as usize >= self.document.doc_info.char_shapes.len() {
            return Err(HwpError::RenderError(format!(
                "글자 모양 {} 범위 초과",
                char_shape_id
            )));
        }
        let para = self
            .document
            .sections
            .get(sec_idx)
            .and_then(|section| section.paragraphs.get(para_idx))
            .ok_or_else(|| {
                HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, para_idx))
            })?;
        ensure_reflow_supported(para, &self.styles)?;

        let para_shape_id = {
            let para = self
                .document
                .sections
                .get_mut(sec_idx)
                .and_then(|s| s.paragraphs.get_mut(para_idx))
                .ok_or_else(|| {
                    HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, para_idx))
                })?;
            if start_offset == 0 && end_offset == 0 && para.char_offsets.is_empty() {
                para.char_shapes.clear();
                para.char_shapes
                    .push(crate::model::paragraph::CharShapeRef {
                        start_pos: 0,
                        char_shape_id,
                    });
            } else if start_offset < end_offset {
                para.apply_char_shape_range(start_offset, end_offset, char_shape_id);
            }
            para.para_shape_id
        };
        self.reflow_body_paragraph_line_segs(sec_idx, para_idx, para_shape_id);

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::CharFormatChanged {
            section: sec_idx,
            para: para_idx,
            start: start_offset,
            end: end_offset,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 기존 CharShape ID를 셀 내부 문단 범위에 직접 적용한다.
    pub fn set_cell_char_shape_id_native(
        &mut self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        start_offset: usize,
        end_offset: usize,
        char_shape_id: u32,
    ) -> Result<String, HwpError> {
        if char_shape_id as usize >= self.document.doc_info.char_shapes.len() {
            return Err(HwpError::RenderError(format!(
                "글자 모양 {} 범위 초과",
                char_shape_id
            )));
        }
        let para = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
        ensure_reflow_supported(para, &self.styles)?;

        let para_shape_id = {
            let cell_para = self.get_cell_paragraph_mut(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )?;
            if start_offset == 0 && end_offset == 0 && cell_para.char_offsets.is_empty() {
                cell_para.char_shapes.clear();
                cell_para
                    .char_shapes
                    .push(crate::model::paragraph::CharShapeRef {
                        start_pos: 0,
                        char_shape_id,
                    });
            } else if start_offset < end_offset {
                cell_para.apply_char_shape_range(start_offset, end_offset, char_shape_id);
            }
            cell_para.para_shape_id
        };
        self.reflow_cell_paragraph_line_segs(
            sec_idx,
            parent_para_idx,
            control_idx,
            cell_idx,
            cell_para_idx,
            para_shape_id,
        )?;

        if let Control::Table(ref mut table) =
            self.document.sections[sec_idx].paragraphs[parent_para_idx].controls[control_idx]
        {
            table.dirty = true;
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::CharFormatChanged {
            section: sec_idx,
            para: parent_para_idx,
            start: start_offset,
            end: end_offset,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 문단 서식 적용 (네이티브) — 본문 문단
    pub fn apply_para_format_native(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        props_json: &str,
    ) -> Result<String, HwpError> {
        if sec_idx >= self.document.sections.len() {
            return Err(HwpError::RenderError(format!("구역 {} 범위 초과", sec_idx)));
        }
        if para_idx >= self.document.sections[sec_idx].paragraphs.len() {
            return Err(HwpError::RenderError(format!(
                "문단 {} 범위 초과",
                para_idx
            )));
        }
        ensure_reflow_supported(
            &self.document.sections[sec_idx].paragraphs[para_idx],
            &self.styles,
        )?;

        let mut mods = parse_para_shape_mods(props_json);

        // 탭 설정 변경 처리: TabDef 생성 → tab_def_id 세팅
        if json_has_tab_keys(props_json) {
            let base_id = self.document.sections[sec_idx].paragraphs[para_idx].para_shape_id;
            let base_tab_def_id = self
                .document
                .doc_info
                .para_shapes
                .get(base_id as usize)
                .map(|ps| ps.tab_def_id)
                .unwrap_or(0);
            let new_td = build_tab_def_from_json(
                props_json,
                base_tab_def_id,
                &self.document.doc_info.tab_defs,
            );
            let new_tab_id = self.document.find_or_create_tab_def(new_td);
            mods.tab_def_id = Some(new_tab_id);
        }

        // 테두리/배경 변경 처리: BorderFill 생성 → border_fill_id 세팅
        if json_has_border_keys(props_json) {
            let bf_id = self.create_border_fill_from_json(props_json);
            mods.border_fill_id = Some(bf_id);
        }
        if let Some(arr) = parse_json_i16_array(props_json, "borderSpacing", 4) {
            mods.border_spacing = Some([arr[0], arr[1], arr[2], arr[3]]);
        }

        let base_id = self.document.sections[sec_idx].paragraphs[para_idx].para_shape_id;
        let new_id = self.document.find_or_create_para_shape(base_id, &mods);
        self.document.sections[sec_idx].paragraphs[para_idx].para_shape_id = new_id;

        // 줄간격 변경 시 LineSeg 재계산 (compose는 LineSeg 값을 그대로 사용하므로)
        if mods.line_spacing.is_some() || mods.line_spacing_type.is_some() {
            self.reflow_body_paragraph_line_segs(sec_idx, para_idx, new_id);
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::ParaFormatChanged {
            section: sec_idx,
            para: para_idx,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 문단 서식 적용 (네이티브) — 셀 내 문단
    pub fn apply_para_format_in_cell_native(
        &mut self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        props_json: &str,
    ) -> Result<String, HwpError> {
        let para = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
        ensure_reflow_supported(para, &self.styles)?;

        let mut mods = parse_para_shape_mods(props_json);

        // 탭 설정 변경 처리: TabDef 생성 → tab_def_id 세팅
        if json_has_tab_keys(props_json) {
            let para = self
                .get_cell_paragraph_ref(
                    sec_idx,
                    parent_para_idx,
                    control_idx,
                    cell_idx,
                    cell_para_idx,
                )
                .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
            let base_tab_def_id = self
                .document
                .doc_info
                .para_shapes
                .get(para.para_shape_id as usize)
                .map(|ps| ps.tab_def_id)
                .unwrap_or(0);
            let new_td = build_tab_def_from_json(
                props_json,
                base_tab_def_id,
                &self.document.doc_info.tab_defs,
            );
            let new_tab_id = self.document.find_or_create_tab_def(new_td);
            mods.tab_def_id = Some(new_tab_id);
        }

        // 테두리/배경 변경 처리: BorderFill 생성 → border_fill_id 세팅
        if json_has_border_keys(props_json) {
            let bf_id = self.create_border_fill_from_json(props_json);
            mods.border_fill_id = Some(bf_id);
        }
        if let Some(arr) = parse_json_i16_array(props_json, "borderSpacing", 4) {
            mods.border_spacing = Some([arr[0], arr[1], arr[2], arr[3]]);
        }

        let new_id;
        {
            let para = self
                .get_cell_paragraph_ref(
                    sec_idx,
                    parent_para_idx,
                    control_idx,
                    cell_idx,
                    cell_para_idx,
                )
                .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
            let base_id = para.para_shape_id;
            new_id = self.document.find_or_create_para_shape(base_id, &mods);

            let cell_para = self.get_cell_paragraph_mut(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )?;
            cell_para.para_shape_id = new_id;
        }

        // 줄간격 변경 시 셀 내 문단 LineSeg 재계산
        if mods.line_spacing.is_some() || mods.line_spacing_type.is_some() {
            self.reflow_cell_paragraph_line_segs(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
                new_id,
            )?;
        }

        // 표 dirty 마킹 — measure_section_incremental이 셀 높이를 재계산하도록
        {
            use crate::model::control::Control;
            if let Control::Table(ref mut t) =
                self.document.sections[sec_idx].paragraphs[parent_para_idx].controls[control_idx]
            {
                t.dirty = true;
            }
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::ParaFormatChanged {
            section: sec_idx,
            para: parent_para_idx,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 기존 ParaShape ID를 본문 문단에 직접 적용한다.
    pub fn set_para_shape_id_native(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        para_shape_id: u16,
    ) -> Result<String, HwpError> {
        if para_shape_id as usize >= self.document.doc_info.para_shapes.len() {
            return Err(HwpError::RenderError(format!(
                "문단 모양 {} 범위 초과",
                para_shape_id
            )));
        }
        let mut candidate = self
            .document
            .sections
            .get(sec_idx)
            .and_then(|section| section.paragraphs.get(para_idx))
            .cloned()
            .ok_or_else(|| {
                HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, para_idx))
            })?;
        candidate.para_shape_id = para_shape_id;
        ensure_reflow_supported(&candidate, &self.styles)?;

        {
            let para = self
                .document
                .sections
                .get_mut(sec_idx)
                .and_then(|s| s.paragraphs.get_mut(para_idx))
                .ok_or_else(|| {
                    HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, para_idx))
                })?;
            para.para_shape_id = para_shape_id;
        }
        // undo/redo는 문단 모양 ID를 직접 복원하므로 LineSeg도 같은 모양 기준으로 재계산한다.
        self.reflow_body_paragraph_line_segs(sec_idx, para_idx, para_shape_id);

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::ParaFormatChanged {
            section: sec_idx,
            para: para_idx,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 기존 ParaShape ID를 셀 내부 문단에 직접 적용한다.
    pub fn set_cell_para_shape_id_native(
        &mut self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        para_shape_id: u16,
    ) -> Result<String, HwpError> {
        if para_shape_id as usize >= self.document.doc_info.para_shapes.len() {
            return Err(HwpError::RenderError(format!(
                "문단 모양 {} 범위 초과",
                para_shape_id
            )));
        }
        let mut candidate = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .cloned()
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;
        candidate.para_shape_id = para_shape_id;
        ensure_reflow_supported(&candidate, &self.styles)?;

        {
            let cell_para = self.get_cell_paragraph_mut(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )?;
            cell_para.para_shape_id = para_shape_id;
        }
        // undo/redo는 문단 모양 ID를 직접 복원하므로 LineSeg도 같은 모양 기준으로 재계산한다.
        self.reflow_cell_paragraph_line_segs(
            sec_idx,
            parent_para_idx,
            control_idx,
            cell_idx,
            cell_para_idx,
            para_shape_id,
        )?;

        if let Control::Table(ref mut table) =
            self.document.sections[sec_idx].paragraphs[parent_para_idx].controls[control_idx]
        {
            table.dirty = true;
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::ParaFormatChanged {
            section: sec_idx,
            para: parent_para_idx,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 문서 내 동일 style_id를 사용하는 기존 문단의 para_shape_id를 찾는다.
    fn find_reference_para_shape_for_style(&self, style_id: usize) -> Option<u16> {
        use crate::model::control::Control;

        for section in &self.document.sections {
            for para in &section.paragraphs {
                if para.style_id as usize == style_id {
                    return Some(para.para_shape_id);
                }
                for ctrl in &para.controls {
                    if let Control::Table(t) = ctrl {
                        for cell in &t.cells {
                            for cp in &cell.paragraphs {
                                if cp.style_id as usize == style_id {
                                    return Some(cp.para_shape_id);
                                }
                            }
                        }
                    }
                }
            }
        }
        None
    }

    /// 문서의 ParaShape 풀에서 동일 numbering_id·head_type이면서 target level인 것을 찾는다.
    fn find_para_shape_with_nid_and_level(
        &self,
        nid: u16,
        head_type: crate::model::style::HeadType,
        level: u8,
    ) -> Option<u16> {
        for (i, ps) in self.document.doc_info.para_shapes.iter().enumerate() {
            if ps.numbering_id == nid && ps.head_type == head_type && ps.para_level == level {
                return Some(i as u16);
            }
        }
        None
    }

    /// 스타일 이름에서 개요 수준을 추출한다. "개요 N" → Some(N-1)
    fn parse_outline_level_from_style(&self, style_id: usize) -> Option<u8> {
        let style = self.document.doc_info.styles.get(style_id)?;
        let name = style.local_name.trim();
        let rest = name.strip_prefix("개요")?.trim();
        let level_num = rest.parse::<u8>().ok()?;
        if level_num >= 1 && level_num <= 10 {
            Some(level_num - 1)
        } else {
            None
        }
    }

    /// 스타일에 맞는 ParaShape ID를 결정한다.
    ///
    /// current_psid: 현재 문단의 ParaShape ID (번호 문맥 보존용)
    ///
    /// 번호가 있는 문단의 스타일을 변경할 때 numbering_id를 보존하여
    /// 후속 문단의 번호 연속성을 유지한다.
    fn resolve_style_para_shape_id(&mut self, style_id: usize, current_psid: u16) -> u16 {
        use crate::model::style::HeadType;

        let current_ps = self
            .document
            .doc_info
            .para_shapes
            .get(current_psid as usize)
            .cloned();
        let current_head = current_ps
            .as_ref()
            .map(|ps| ps.head_type)
            .unwrap_or(HeadType::None);
        let current_nid = current_ps.as_ref().map(|ps| ps.numbering_id).unwrap_or(0);

        // ── 현재 문단이 번호/개요를 가지고 있는 경우 ──
        // numbering_id와 head_type을 보존하고 para_level만 변경
        if current_head != HeadType::None {
            // 대상 스타일의 개요 수준 결정
            let target_level = self.parse_outline_level_from_style(style_id).or_else(|| {
                // 스타일 이름에서 못 찾으면 참조 문단에서 추출
                self.find_reference_para_shape_for_style(style_id)
                    .and_then(|psid| self.document.doc_info.para_shapes.get(psid as usize))
                    .filter(|ps| ps.head_type != HeadType::None)
                    .map(|ps| ps.para_level)
            });

            if let Some(level) = target_level {
                // 같은 numbering_id·head_type에서 target level인 ParaShape 검색
                if let Some(found) =
                    self.find_para_shape_with_nid_and_level(current_nid, current_head, level)
                {
                    return found;
                }

                // 없으면 현재 ParaShape 기반으로 level + 여백 변경하여 생성
                let current_level = current_ps.as_ref().map(|ps| ps.para_level).unwrap_or(0);
                let current_margin = current_ps.as_ref().map(|ps| ps.margin_left).unwrap_or(0);
                // 수준별 여백 증감: 수준 1단계당 2000 HWPUNIT
                let margin_delta = (level as i32 - current_level as i32) * 2000;
                let new_margin = (current_margin + margin_delta).max(0);
                let mods = crate::model::style::ParaShapeMods {
                    para_level: Some(level),
                    margin_left: Some(new_margin),
                    ..Default::default()
                };
                return self.document.find_or_create_para_shape(current_psid, &mods);
            }
        }

        // ── 현재 문단에 번호가 없는 경우 (바탕글 등) ──
        // 기존 참조 문단 방식
        if let Some(ref_psid) = self.find_reference_para_shape_for_style(style_id) {
            return ref_psid;
        }

        // 기존 문단이 없는 경우 → 스타일 기본값 기반
        let style = match self.document.doc_info.styles.get(style_id) {
            Some(s) => s.clone(),
            None => return 0,
        };
        let base_psid = style.para_shape_id;

        // 스타일 이름에서 "개요 N" 패턴 감지
        if let Some(level) = self.parse_outline_level_from_style(style_id) {
            // Outline 문단의 numbering_id는 0 (렌더링 시 구역의 outline_numbering_id로 해석)
            let mods = crate::model::style::ParaShapeMods {
                head_type: Some(HeadType::Outline),
                para_level: Some(level),
                numbering_id: Some(0),
                ..Default::default()
            };
            return self.document.find_or_create_para_shape(base_psid, &mods);
        }

        // 일반 스타일 → 기본 ParaShape 사용
        base_psid
    }

    /// 스타일 적용 (네이티브) — 본문 문단
    pub fn apply_style_native(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        style_id: usize,
    ) -> Result<String, HwpError> {
        let style = self
            .document
            .doc_info
            .styles
            .get(style_id)
            .ok_or_else(|| HwpError::RenderError(format!("스타일 {} 범위 초과", style_id)))?;
        let new_char_shape_id = style.char_shape_id as u32;

        // 현재 문단의 para_shape_id를 먼저 읽어서 번호 문맥 보존
        let current_psid = self
            .document
            .sections
            .get(sec_idx)
            .and_then(|s| s.paragraphs.get(para_idx))
            .map(|p| p.para_shape_id)
            .ok_or_else(|| {
                HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, para_idx))
            })?;

        let new_para_shape_id = self.resolve_style_para_shape_id(style_id, current_psid);

        let para = self
            .document
            .sections
            .get_mut(sec_idx)
            .and_then(|s| s.paragraphs.get_mut(para_idx))
            .ok_or_else(|| {
                HwpError::RenderError(format!("문단 {}/{} 범위 초과", sec_idx, para_idx))
            })?;

        para.style_id = style_id as u8;
        para.para_shape_id = new_para_shape_id;

        // char_shape: 모든 로컬 오버라이드를 제거하고 스타일 CharShape 단일 항목으로 통일
        para.char_shapes.clear();
        para.char_shapes
            .push(crate::model::paragraph::CharShapeRef {
                start_pos: 0,
                char_shape_id: new_char_shape_id,
            });

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::ParaFormatChanged {
            section: sec_idx,
            para: para_idx,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 스타일 적용 (네이티브) — 셀 내 문단
    pub fn apply_cell_style_native(
        &mut self,
        sec_idx: usize,
        parent_para_idx: usize,
        control_idx: usize,
        cell_idx: usize,
        cell_para_idx: usize,
        style_id: usize,
    ) -> Result<String, HwpError> {
        let style = self
            .document
            .doc_info
            .styles
            .get(style_id)
            .ok_or_else(|| HwpError::RenderError(format!("스타일 {} 범위 초과", style_id)))?;
        let new_char_shape_id = style.char_shape_id as u32;

        // 현재 셀 문단의 para_shape_id를 먼저 읽어서 번호 문맥 보존
        let current_psid = self
            .get_cell_paragraph_ref(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )
            .map(|p| p.para_shape_id)
            .ok_or_else(|| HwpError::RenderError("셀 문단을 찾을 수 없음".to_string()))?;

        let new_para_shape_id = self.resolve_style_para_shape_id(style_id, current_psid);

        {
            let cell_para = self.get_cell_paragraph_mut(
                sec_idx,
                parent_para_idx,
                control_idx,
                cell_idx,
                cell_para_idx,
            )?;
            cell_para.style_id = style_id as u8;
            cell_para.para_shape_id = new_para_shape_id;
            // 모든 로컬 오버라이드를 제거하고 스타일 CharShape 단일 항목으로 통일
            cell_para.char_shapes.clear();
            cell_para
                .char_shapes
                .push(crate::model::paragraph::CharShapeRef {
                    start_pos: 0,
                    char_shape_id: new_char_shape_id,
                });
        }

        self.document.sections[sec_idx].raw_stream = None;
        self.rebuild_section(sec_idx);
        self.event_log.push(DocumentEvent::ParaFormatChanged {
            section: sec_idx,
            para: parent_para_idx,
        });
        Ok("{\"ok\":true}".to_string())
    }

    /// 본문 문단에 글자 서식 적용 헬퍼
    pub(crate) fn apply_char_mods_to_paragraph(
        &mut self,
        sec_idx: usize,
        para_idx: usize,
        start_offset: usize,
        end_offset: usize,
        mods: &crate::model::style::CharShapeMods,
    ) {
        let ranges = self.document.sections[sec_idx].paragraphs[para_idx]
            .char_shape_ranges_in_char_range(start_offset, end_offset);
        for (range_start, range_end, base_id) in ranges {
            let new_id = self.document.find_or_create_char_shape(base_id, mods);
            self.document.sections[sec_idx].paragraphs[para_idx].apply_char_shape_range(
                range_start,
                range_end,
                new_id,
            );
        }
    }

    /// 문단 번호 시작 방식을 설정한다.
    /// mode: 0 = 앞 번호 목록에 이어 (기본), 1 = 이전 번호 목록에 이어, 2 = 새 번호 목록 시작
    /// start_num: mode=2일 때 시작 번호
    pub fn set_numbering_restart_native(
        &mut self,
        section_idx: usize,
        para_idx: usize,
        mode: u8,
        start_num: u32,
    ) -> Result<String, crate::error::HwpError> {
        use crate::model::paragraph::NumberingRestart;

        if section_idx >= self.document.sections.len() {
            return Err(crate::error::HwpError::RenderError(
                "구역 범위 초과".to_string(),
            ));
        }
        if para_idx >= self.document.sections[section_idx].paragraphs.len() {
            return Err(crate::error::HwpError::RenderError(
                "문단 범위 초과".to_string(),
            ));
        }

        let restart = match mode {
            0 => None,
            1 => Some(NumberingRestart::ContinuePrevious),
            2 => Some(NumberingRestart::NewStart(start_num)),
            _ => None,
        };

        self.document.sections[section_idx].paragraphs[para_idx].numbering_restart = restart;
        self.document.sections[section_idx].raw_stream = None;

        self.recompose_section(section_idx);
        self.paginate_if_needed();

        Ok(crate::document_core::helpers::json_ok())
    }

    /// 감추기(PageHide) 컨트롤을 현재 문단에 삽입 또는 갱신한다.
    /// flags: { hideHeader, hideFooter, hideMasterPage, hideBorder, hideFill, hidePageNum }
    pub fn set_page_hide_native(
        &mut self,
        section_idx: usize,
        para_idx: usize,
        hide_header: bool,
        hide_footer: bool,
        hide_master_page: bool,
        hide_border: bool,
        hide_fill: bool,
        hide_page_num: bool,
    ) -> Result<String, crate::error::HwpError> {
        use crate::model::control::{Control, PageHide};

        if section_idx >= self.document.sections.len() {
            return Err(crate::error::HwpError::RenderError(
                "구역 범위 초과".to_string(),
            ));
        }
        if para_idx >= self.document.sections[section_idx].paragraphs.len() {
            return Err(crate::error::HwpError::RenderError(
                "문단 범위 초과".to_string(),
            ));
        }

        let all_false = !hide_header
            && !hide_footer
            && !hide_master_page
            && !hide_border
            && !hide_fill
            && !hide_page_num;

        let para = &mut self.document.sections[section_idx].paragraphs[para_idx];

        // 기존 PageHide 컨트롤 찾기
        let existing_idx = para
            .controls
            .iter()
            .position(|c| matches!(c, Control::PageHide(_)));

        if all_false {
            // 모두 false → 기존 PageHide 제거
            if let Some(idx) = existing_idx {
                para.controls.remove(idx);
                if idx < para.ctrl_data_records.len() {
                    para.ctrl_data_records.remove(idx);
                }
            }
        } else {
            let ph = PageHide {
                hide_header,
                hide_footer,
                hide_master_page,
                hide_border,
                hide_fill,
                hide_page_num,
            };
            if let Some(idx) = existing_idx {
                // 기존 컨트롤 갱신
                para.controls[idx] = Control::PageHide(ph);
            } else {
                // 새 컨트롤 삽입 (문단 맨 앞)
                para.controls.insert(0, Control::PageHide(ph));
                para.ctrl_data_records.insert(0, None);
            }
        }

        self.document.sections[section_idx].raw_stream = None;
        self.recompose_section(section_idx);
        self.paginate_if_needed();

        Ok(crate::document_core::helpers::json_ok())
    }

    /// 현재 문단의 PageHide 상태를 조회한다.
    pub fn get_page_hide_native(
        &self,
        section_idx: usize,
        para_idx: usize,
    ) -> Result<String, crate::error::HwpError> {
        use crate::model::control::Control;

        let section = self
            .document
            .sections
            .get(section_idx)
            .ok_or_else(|| crate::error::HwpError::RenderError("구역 범위 초과".to_string()))?;
        let para = section
            .paragraphs
            .get(para_idx)
            .ok_or_else(|| crate::error::HwpError::RenderError("문단 범위 초과".to_string()))?;

        for ctrl in &para.controls {
            if let Control::PageHide(ph) = ctrl {
                return Ok(format!(
                    "{{\"ok\":true,\"exists\":true,\"hideHeader\":{},\"hideFooter\":{},\"hideMasterPage\":{},\"hideBorder\":{},\"hideFill\":{},\"hidePageNum\":{}}}",
                    ph.hide_header, ph.hide_footer, ph.hide_master_page,
                    ph.hide_border, ph.hide_fill, ph.hide_page_num
                ));
            }
        }
        Ok("{\"ok\":true,\"exists\":false}".to_string())
    }
}

#[cfg(test)]
mod undo_line_spacing_tests {
    use super::*;
    use crate::model::paragraph::LineSeg;

    fn assert_progressive_line_segs(line_segs: &[LineSeg]) {
        assert!(!line_segs.is_empty(), "LineSeg 복원 필요");
        assert!(
            line_segs
                .iter()
                .all(|seg| seg.line_height > 0 && seg.text_height > 0),
            "LineSeg 높이가 0이면 렌더 Y 위치가 무너질 수 있음: {:?}",
            line_segs
        );

        for pair in line_segs.windows(2) {
            let expected_next_y = pair[0].vertical_pos + pair[0].line_height + pair[0].line_spacing;
            assert_eq!(
                pair[1].vertical_pos, expected_next_y,
                "다음 줄 Y 위치는 이전 줄 높이와 줄간격을 반영해야 함"
            );
        }
    }

    fn json_usize_field(json: &str, key: &str) -> usize {
        let marker = format!("\"{}\":", key);
        json.split(&marker)
            .nth(1)
            .and_then(|tail| {
                tail.chars()
                    .take_while(|ch| ch.is_ascii_digit())
                    .collect::<String>()
                    .parse::<usize>()
                    .ok()
            })
            .unwrap_or_else(|| panic!("{} 필드를 찾을 수 없음: {}", key, json))
    }

    fn assert_json_text_color(json: &str, expected: &str) {
        let needle = format!("\"textcolor\":\"{}\"", expected.to_ascii_lowercase());
        assert!(
            json.to_ascii_lowercase().contains(&needle),
            "렌더/속성 JSON에 기대 색상 {}이 있어야 함: {}",
            expected,
            json
        );
    }

    #[test]
    fn set_para_shape_id_reflows_line_segs_when_restoring_line_spacing() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();

        let text =
            "Undo should restore line spacing without collapsing rendered lines. ".repeat(40);
        core.insert_text_native(0, 0, 0, &text).unwrap();

        let baseline_shape_id = core.document.sections[0].paragraphs[0].para_shape_id;
        let baseline_line_segs = core.document.sections[0].paragraphs[0].line_segs.clone();
        assert!(
            baseline_line_segs.len() >= 2,
            "테스트 문단은 줄바꿈이 있어야 함: {:?}",
            baseline_line_segs
        );

        core.apply_para_format_native(0, 0, r#"{"lineSpacing":300}"#)
            .unwrap();
        let wide_line_segs = core.document.sections[0].paragraphs[0].line_segs.clone();
        assert!(
            wide_line_segs[0].line_spacing > baseline_line_segs[0].line_spacing,
            "줄간격 확대가 LineSeg에 반영되어야 함"
        );

        core.set_para_shape_id_native(0, 0, baseline_shape_id)
            .unwrap();
        let restored_para = &core.document.sections[0].paragraphs[0];
        assert_eq!(restored_para.para_shape_id, baseline_shape_id);
        assert_eq!(
            restored_para.line_segs.len(),
            baseline_line_segs.len(),
            "원래 문단 모양 복원 후 줄 수가 원래 줄 수로 돌아와야 함"
        );
        for (restored, baseline) in restored_para.line_segs.iter().zip(&baseline_line_segs) {
            assert_eq!(restored.text_start, baseline.text_start);
            assert_eq!(restored.line_height, baseline.line_height);
            assert_eq!(restored.line_spacing, baseline.line_spacing);
        }
        assert_progressive_line_segs(&restored_para.line_segs);
    }

    #[test]
    fn set_cell_para_shape_id_reflows_line_segs_when_restoring_line_spacing() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();
        let table_result = core.create_table_native(0, 0, 0, 1, 1).unwrap();
        let parent_para_idx = json_usize_field(&table_result, "paraIdx");
        let control_idx = json_usize_field(&table_result, "controlIdx");

        let text = "Cell undo should use the cell width when restoring line spacing. ".repeat(24);
        core.insert_text_in_cell_native(0, parent_para_idx, control_idx, 0, 0, 0, &text)
            .unwrap();

        let baseline_para = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("cell paragraph");
        let baseline_shape_id = baseline_para.para_shape_id;
        let baseline_line_segs = baseline_para.line_segs.clone();
        assert!(
            baseline_line_segs.len() >= 2,
            "테스트 셀 문단은 줄바꿈이 있어야 함: {:?}",
            baseline_line_segs
        );

        core.apply_para_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            r#"{"lineSpacing":300}"#,
        )
        .unwrap();
        let wide_line_segs = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("cell paragraph after wide spacing")
            .line_segs
            .clone();
        assert!(
            wide_line_segs[0].line_spacing > baseline_line_segs[0].line_spacing,
            "셀 줄간격 확대가 LineSeg에 반영되어야 함"
        );

        core.set_cell_para_shape_id_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            baseline_shape_id,
        )
        .unwrap();
        let restored_para = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("restored cell paragraph");
        assert_eq!(restored_para.para_shape_id, baseline_shape_id);
        assert_eq!(
            restored_para.line_segs.len(),
            baseline_line_segs.len(),
            "셀 문단도 원래 줄 수로 돌아와야 함"
        );
        for (restored, baseline) in restored_para.line_segs.iter().zip(&baseline_line_segs) {
            assert_eq!(restored.text_start, baseline.text_start);
            assert_eq!(restored.line_height, baseline.line_height);
            assert_eq!(restored.line_spacing, baseline.line_spacing);
        }
        assert_progressive_line_segs(&restored_para.line_segs);
    }

    #[test]
    fn set_char_shape_id_preserves_color_and_reflows_after_line_spacing_undo() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();

        let marker = "BLUE ";
        let text = format!(
            "{}{}",
            marker,
            "Color restore should keep rendered text color after line spacing undo. ".repeat(32)
        );
        let marker_len = marker.chars().count();
        core.insert_text_native(0, 0, 0, &text).unwrap();
        core.apply_char_format_native(0, 0, 0, marker_len, r##"{"textColor":"#4962A0"}"##)
            .unwrap();

        let baseline_shape_id = core.document.sections[0].paragraphs[0].para_shape_id;
        let blue_props = core.get_char_properties_at_native(0, 0, 0).unwrap();
        let blue_char_shape_id = json_usize_field(&blue_props, "charShapeId") as u32;
        let baseline_line_segs = core.document.sections[0].paragraphs[0].line_segs.clone();
        assert_progressive_line_segs(&baseline_line_segs);
        assert_json_text_color(&blue_props, "#4962a0");
        assert_json_text_color(&core.get_page_text_layout_native(0).unwrap(), "#4962a0");

        core.apply_para_format_native(0, 0, r#"{"lineSpacing":300}"#)
            .unwrap();
        core.set_para_shape_id_native(0, 0, baseline_shape_id)
            .unwrap();
        core.apply_char_format_native(0, 0, 0, marker_len, r##"{"textColor":"#000000"}"##)
            .unwrap();

        core.set_char_shape_id_native(0, 0, 0, marker_len, blue_char_shape_id)
            .unwrap();
        let restored_para = &core.document.sections[0].paragraphs[0];
        assert_eq!(restored_para.line_segs.len(), baseline_line_segs.len());
        for (restored, baseline) in restored_para.line_segs.iter().zip(&baseline_line_segs) {
            assert_eq!(restored.text_start, baseline.text_start);
            assert_eq!(restored.line_height, baseline.line_height);
            assert_eq!(restored.line_spacing, baseline.line_spacing);
        }
        assert_progressive_line_segs(&restored_para.line_segs);
        assert_json_text_color(
            &core.get_char_properties_at_native(0, 0, 0).unwrap(),
            "#4962a0",
        );
        assert_json_text_color(&core.get_page_text_layout_native(0).unwrap(), "#4962a0");
    }

    #[test]
    fn set_cell_char_shape_id_preserves_color_and_reflows_after_line_spacing_undo() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();
        let table_result = core.create_table_native(0, 0, 0, 1, 1).unwrap();
        let parent_para_idx = json_usize_field(&table_result, "paraIdx");
        let control_idx = json_usize_field(&table_result, "controlIdx");

        let marker = "CELL ";
        let text = format!(
            "{}{}",
            marker,
            "Cell color restore should keep rendered text color after line spacing undo. "
                .repeat(18)
        );
        let marker_len = marker.chars().count();
        core.insert_text_in_cell_native(0, parent_para_idx, control_idx, 0, 0, 0, &text)
            .unwrap();
        core.apply_char_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            0,
            marker_len,
            r##"{"textColor":"#4962A0"}"##,
        )
        .unwrap();

        let baseline_para = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("cell paragraph");
        let baseline_shape_id = baseline_para.para_shape_id;
        let blue_props = core
            .get_cell_char_properties_at_native(0, parent_para_idx, control_idx, 0, 0, 0)
            .unwrap();
        let blue_char_shape_id = json_usize_field(&blue_props, "charShapeId") as u32;
        let baseline_line_segs = baseline_para.line_segs.clone();
        assert_progressive_line_segs(&baseline_line_segs);
        assert_json_text_color(&blue_props, "#4962a0");
        assert_json_text_color(&core.get_page_text_layout_native(0).unwrap(), "#4962a0");

        core.apply_para_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            r#"{"lineSpacing":300}"#,
        )
        .unwrap();
        core.set_cell_para_shape_id_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            baseline_shape_id,
        )
        .unwrap();
        core.apply_char_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            0,
            marker_len,
            r##"{"textColor":"#000000"}"##,
        )
        .unwrap();

        core.set_cell_char_shape_id_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            0,
            marker_len,
            blue_char_shape_id,
        )
        .unwrap();
        let restored_para = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("restored cell paragraph");
        assert_eq!(restored_para.line_segs.len(), baseline_line_segs.len());
        for (restored, baseline) in restored_para.line_segs.iter().zip(&baseline_line_segs) {
            assert_eq!(restored.text_start, baseline.text_start);
            assert_eq!(restored.line_height, baseline.line_height);
            assert_eq!(restored.line_spacing, baseline.line_spacing);
        }
        assert_progressive_line_segs(&restored_para.line_segs);
        assert_json_text_color(
            &core
                .get_cell_char_properties_at_native(0, parent_para_idx, control_idx, 0, 0, 0)
                .unwrap(),
            "#4962a0",
        );
        assert_json_text_color(&core.get_page_text_layout_native(0).unwrap(), "#4962a0");
    }

    #[test]
    fn apply_char_format_to_empty_cell_updates_insertion_char_shape() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();
        let table_result = core.create_table_native(0, 0, 0, 1, 1).unwrap();
        let parent_para_idx = json_usize_field(&table_result, "paraIdx");
        let control_idx = json_usize_field(&table_result, "controlIdx");

        core.apply_char_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            0,
            0,
            r#"{"fontSize":1200}"#,
        )
        .unwrap();

        let props = core
            .get_cell_char_properties_at_native(0, parent_para_idx, control_idx, 0, 0, 0)
            .unwrap();
        assert_eq!(json_usize_field(&props, "fontSize"), 1200);
    }

    #[test]
    fn char_spacing_undo_restores_mixed_colors_and_line_breaks() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();

        let marker = "BLUE ";
        let text = format!(
            "{}{}",
            marker,
            "Character spacing undo should restore mixed color runs and line breaks. ".repeat(28)
        );
        let text_len = text.chars().count();
        let marker_len = marker.chars().count();
        core.insert_text_native(0, 0, 0, &text).unwrap();
        core.apply_char_format_native(0, 0, 0, marker_len, r##"{"textColor":"#4962A0"}"##)
            .unwrap();

        let restore_runs =
            core.document.sections[0].paragraphs[0].char_shape_ranges_in_char_range(0, text_len);
        assert!(
            restore_runs.len() >= 2,
            "색상 구간이 섞인 CharShape run을 저장해야 함: {:?}",
            restore_runs
        );
        let baseline_line_segs = core.document.sections[0].paragraphs[0].line_segs.clone();
        assert!(
            baseline_line_segs.len() >= 2,
            "테스트 문단은 줄바꿈이 있어야 함: {:?}",
            baseline_line_segs
        );
        assert_json_text_color(
            &core.get_char_properties_at_native(0, 0, 0).unwrap(),
            "#4962a0",
        );

        core.apply_char_format_native(
            0,
            0,
            0,
            text_len,
            r#"{"spacings":[-24,-24,-24,-24,-24,-24,-24]}"#,
        )
        .unwrap();
        let tight_line_segs = core.document.sections[0].paragraphs[0].line_segs.clone();
        assert_progressive_line_segs(&tight_line_segs);
        assert!(
            tight_line_segs.len() <= baseline_line_segs.len(),
            "자간 축소 후 줄 수가 원래보다 늘면 안 됨"
        );

        for (start, end, char_shape_id) in restore_runs {
            core.set_char_shape_id_native(0, 0, start, end, char_shape_id)
                .unwrap();
        }
        let restored_para = &core.document.sections[0].paragraphs[0];
        assert_eq!(
            restored_para.line_segs.len(),
            baseline_line_segs.len(),
            "자간 undo 후 줄 수가 원래 줄 수로 돌아와야 함"
        );
        for (restored, baseline) in restored_para.line_segs.iter().zip(&baseline_line_segs) {
            assert_eq!(restored.text_start, baseline.text_start);
            assert_eq!(restored.line_height, baseline.line_height);
            assert_eq!(restored.line_spacing, baseline.line_spacing);
        }
        assert_progressive_line_segs(&restored_para.line_segs);
        assert_json_text_color(
            &core.get_char_properties_at_native(0, 0, 0).unwrap(),
            "#4962a0",
        );
        assert_json_text_color(&core.get_page_text_layout_native(0).unwrap(), "#4962a0");
    }

    #[test]
    fn cell_char_spacing_undo_restores_mixed_colors_and_line_breaks() {
        let mut core = DocumentCore::new_empty();
        core.create_blank_document_native().unwrap();
        let table_result = core.create_table_native(0, 0, 0, 1, 1).unwrap();
        let parent_para_idx = json_usize_field(&table_result, "paraIdx");
        let control_idx = json_usize_field(&table_result, "controlIdx");

        let marker = "CELL ";
        let text = format!(
            "{}{}",
            marker,
            "Cell character spacing undo should restore mixed color runs and line breaks. "
                .repeat(16)
        );
        let text_len = text.chars().count();
        let marker_len = marker.chars().count();
        core.insert_text_in_cell_native(0, parent_para_idx, control_idx, 0, 0, 0, &text)
            .unwrap();
        core.apply_char_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            0,
            marker_len,
            r##"{"textColor":"#4962A0"}"##,
        )
        .unwrap();

        let restore_runs = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("cell paragraph")
            .char_shape_ranges_in_char_range(0, text_len);
        assert!(
            restore_runs.len() >= 2,
            "셀에서도 색상 구간이 섞인 CharShape run을 저장해야 함: {:?}",
            restore_runs
        );
        let baseline_line_segs = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("cell paragraph")
            .line_segs
            .clone();
        assert!(
            baseline_line_segs.len() >= 2,
            "테스트 셀 문단은 줄바꿈이 있어야 함: {:?}",
            baseline_line_segs
        );
        assert_json_text_color(
            &core
                .get_cell_char_properties_at_native(0, parent_para_idx, control_idx, 0, 0, 0)
                .unwrap(),
            "#4962a0",
        );

        core.apply_char_format_in_cell_native(
            0,
            parent_para_idx,
            control_idx,
            0,
            0,
            0,
            text_len,
            r#"{"spacings":[-24,-24,-24,-24,-24,-24,-24]}"#,
        )
        .unwrap();
        let tight_line_segs = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("cell paragraph after tight spacing")
            .line_segs
            .clone();
        assert_progressive_line_segs(&tight_line_segs);
        assert!(
            tight_line_segs.len() <= baseline_line_segs.len(),
            "셀 자간 축소 후 줄 수가 원래보다 늘면 안 됨"
        );

        for (start, end, char_shape_id) in restore_runs {
            core.set_cell_char_shape_id_native(
                0,
                parent_para_idx,
                control_idx,
                0,
                0,
                start,
                end,
                char_shape_id,
            )
            .unwrap();
        }
        let restored_para = core
            .get_cell_paragraph_ref(0, parent_para_idx, control_idx, 0, 0)
            .expect("restored cell paragraph");
        assert_eq!(
            restored_para.line_segs.len(),
            baseline_line_segs.len(),
            "셀 자간 undo 후 줄 수가 원래 줄 수로 돌아와야 함"
        );
        for (restored, baseline) in restored_para.line_segs.iter().zip(&baseline_line_segs) {
            assert_eq!(restored.text_start, baseline.text_start);
            assert_eq!(restored.line_height, baseline.line_height);
            assert_eq!(restored.line_spacing, baseline.line_spacing);
        }
        assert_progressive_line_segs(&restored_para.line_segs);
        assert_json_text_color(
            &core
                .get_cell_char_properties_at_native(0, parent_para_idx, control_idx, 0, 0, 0)
                .unwrap(),
            "#4962a0",
        );
        assert_json_text_color(&core.get_page_text_layout_native(0).unwrap(), "#4962a0");
    }
}
