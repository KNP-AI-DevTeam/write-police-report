//! `<hp:tbl>` 표 직렬화.
//!
//! Stage 3 (#182): `Control::Table` IR → `<hp:tbl>` + `<hp:tr>` + `<hp:tc>` + `<hp:subList>` + 문단 재귀.
//!
//! 속성·자식 순서는 한컴 OWPML 공식 (hancom-io/hwpx-owpml-model, Apache 2.0)
//! `Class/Para/TableType.cpp` 의 `WriteElement()`, `InitMap()` 기준:
//!
//! ### `<hp:tbl>` 속성 순서 (부모 AbstractShapeObjectType + 자신)
//! id, zOrder, numberingType, textWrap, textFlow, lock, dropcapstyle,
//! pageBreak, repeatHeader, rowCnt, colCnt, cellSpacing, borderFillIDRef, noAdjust
//!
//! ### `<hp:tbl>` 자식 순서
//! sz, pos, outMargin, (caption, shapeComment, parameterset, metaTag — 옵셔널),
//! inMargin, (cellzoneList — 옵셔널), tr (루프), (label — 옵셔널)
//!
//! ### `<hp:tc>` 속성 순서
//! name, header, hasMargin, protect, editable, dirty, borderFillIDRef
//!
//! ### `<hp:tc>` 자식 순서
//! subList, cellAddr, cellSpan, cellSz, cellMargin
//!
//! ## 중요: table.attr 비트 연산 금지
//!
//! HWPX에서 `table.attr` 는 0인 경우가 많으므로 비트 연산으로 `textWrap/textFlow/pageBreak` 등을
//! 추출하면 안 된다. 반드시 `table.common.text_wrap`, `table.page_break` 등 파싱된 IR 필드를 사용.

use std::io::Write;

use quick_xml::Writer;

use crate::model::shape::{
    Caption, CaptionDirection, CommonObjAttr, HorzAlign, HorzRelTo, TextWrap, VertAlign, VertRelTo,
};
use crate::model::table::{Cell, Table, TablePageBreak, VerticalAlign};

use super::context::SerializeContext;
use super::text_runs;
use super::utils::{empty_tag, end_tag, start_tag, start_tag_attrs};
use super::SerializeError;

/// `<hp:tbl>` 직렬화.
pub fn write_table<W: Write>(
    w: &mut Writer<W>,
    table: &Table,
    ctx: &mut SerializeContext,
) -> Result<(), SerializeError> {
    // borderFillIDRef 참조 등록 (assert_all_refs_resolved 검증 대상)
    reference_optional_border_fill(ctx, table.border_fill_id);
    for zone in &table.zones {
        reference_optional_border_fill(ctx, zone.border_fill_id);
    }
    for cell in &table.cells {
        reference_optional_border_fill(ctx, cell.border_fill_id);
    }

    // --- <hp:tbl> 시작 태그 + 속성 ---
    let id_str = table.common.instance_id.to_string();
    let z_order = table.common.z_order.to_string();
    let text_wrap = text_wrap_str(table.common.text_wrap);
    let text_flow = text_flow_str(table.common.text_wrap);
    let lock = bool01(table.locked);
    let page_break = table_page_break_str(table.page_break);
    let repeat_header = bool01(table.repeat_header);
    let row_cnt = table.row_count.to_string();
    let col_cnt = table.col_count.to_string();
    let cell_spacing = table.cell_spacing.to_string();
    let border_fill_id_ref = table.border_fill_id.to_string();
    let mut attrs = vec![
        ("id", id_str.as_str()),
        ("zOrder", z_order.as_str()),
        ("numberingType", "TABLE"),
        ("textWrap", text_wrap),
        ("textFlow", text_flow),
        ("lock", lock),
        ("dropcapstyle", "None"),
        ("pageBreak", page_break),
        ("repeatHeader", repeat_header),
        ("rowCnt", row_cnt.as_str()),
        ("colCnt", col_cnt.as_str()),
        ("cellSpacing", cell_spacing.as_str()),
        ("borderFillIDRef", border_fill_id_ref.as_str()),
        ("noAdjust", "0"),
    ];
    if let Some(role) = table
        .table_role
        .as_deref()
        .filter(|value| !value.is_empty())
    {
        attrs.push(("data-hwp-pretext-table-role", role));
    }

    start_tag_attrs(w, "hp:tbl", &attrs)?;

    // --- 자식: sz, pos, outMargin, inMargin, tr[] ---
    write_sz(w, &table.common)?;
    write_pos(w, &table.common)?;
    write_out_margin(w, table)?;
    write_caption(w, table.caption.as_ref(), ctx)?;
    write_in_margin(w, table)?;
    write_cell_zones(w, table)?;

    // tr[]: 행 단위 반복. 각 행에 속한 셀 (cell.row == r) 을 col 오름차순으로 출력.
    for row_idx in 0..table.row_count {
        start_tag(w, "hp:tr")?;
        let mut row_cells: Vec<&Cell> = table.cells.iter().filter(|c| c.row == row_idx).collect();
        row_cells.sort_by_key(|c| c.col);
        for cell in row_cells {
            write_cell(w, cell, ctx, uses_fixed_unmeasured_line_policy(table))?;
        }
        end_tag(w, "hp:tr")?;
    }

    end_tag(w, "hp:tbl")?;
    Ok(())
}

fn reference_optional_border_fill(ctx: &mut SerializeContext, border_fill_id: u16) {
    // 0은 HWPX 표/셀에서 테두리 없음으로 쓰는 sentinel이며 header 정의를 참조하지 않는다.
    if border_fill_id != 0 {
        ctx.border_fill_ids.reference(border_fill_id);
    }
}

fn write_sz<W: Write>(w: &mut Writer<W>, c: &CommonObjAttr) -> Result<(), SerializeError> {
    let width = c.width.to_string();
    let height = c.height.to_string();
    empty_tag(
        w,
        "hp:sz",
        &[
            ("width", &width),
            ("widthRelTo", "ABSOLUTE"),
            ("height", &height),
            ("heightRelTo", "ABSOLUTE"),
            ("protect", "0"),
        ],
    )
}

fn write_pos<W: Write>(w: &mut Writer<W>, c: &CommonObjAttr) -> Result<(), SerializeError> {
    let treat = bool01(c.treat_as_char);
    let vert_offset = c.vertical_offset.to_string();
    let horz_offset = c.horizontal_offset.to_string();
    empty_tag(
        w,
        "hp:pos",
        &[
            ("treatAsChar", treat),
            ("affectLSpacing", "0"),
            ("flowWithText", "1"),
            ("allowOverlap", "0"),
            ("holdAnchorAndSO", "0"),
            ("vertRelTo", vert_rel_to_str(c.vert_rel_to)),
            ("horzRelTo", horz_rel_to_str(c.horz_rel_to)),
            ("vertAlign", vert_align_str(c.vert_align)),
            ("horzAlign", horz_align_str(c.horz_align)),
            ("vertOffset", &vert_offset),
            ("horzOffset", &horz_offset),
        ],
    )
}

fn write_out_margin<W: Write>(w: &mut Writer<W>, t: &Table) -> Result<(), SerializeError> {
    let left = t.outer_margin_left.to_string();
    let right = t.outer_margin_right.to_string();
    let top = t.outer_margin_top.to_string();
    let bottom = t.outer_margin_bottom.to_string();
    empty_tag(
        w,
        "hp:outMargin",
        &[
            ("left", &left),
            ("right", &right),
            ("top", &top),
            ("bottom", &bottom),
        ],
    )
}

fn write_in_margin<W: Write>(w: &mut Writer<W>, t: &Table) -> Result<(), SerializeError> {
    let left = t.padding.left.to_string();
    let right = t.padding.right.to_string();
    let top = t.padding.top.to_string();
    let bottom = t.padding.bottom.to_string();
    empty_tag(
        w,
        "hp:inMargin",
        &[
            ("left", &left),
            ("right", &right),
            ("top", &top),
            ("bottom", &bottom),
        ],
    )
}

fn write_caption<W: Write>(
    w: &mut Writer<W>,
    caption: Option<&Caption>,
    ctx: &mut SerializeContext,
) -> Result<(), SerializeError> {
    let Some(caption) = caption else {
        return Ok(());
    };

    let width = caption.width.to_string();
    let gap = caption.spacing.to_string();
    let last_width = caption.max_width.to_string();
    start_tag_attrs(
        w,
        "hp:caption",
        &[
            ("side", caption_direction_str(caption.direction)),
            ("fullSz", bool01(caption.include_margin)),
            ("width", &width),
            ("gap", &gap),
            ("lastWidth", &last_width),
        ],
    )?;
    start_tag_attrs(
        w,
        "hp:subList",
        &[
            ("id", ""),
            ("textDirection", "HORIZONTAL"),
            ("lineWrap", "BREAK"),
            ("vertAlign", "TOP"),
            ("linkListIDRef", "0"),
            ("linkListNextIDRef", "0"),
            ("textWidth", "0"),
            ("textHeight", "0"),
            ("hasTextRef", "0"),
            ("hasNumRef", "0"),
        ],
    )?;
    for (index, paragraph) in caption.paragraphs.iter().enumerate() {
        ctx.para_shape_ids.reference(paragraph.para_shape_id);
        ctx.style_ids.reference(paragraph.style_id as u16);
        text_runs::reference_explicit_char_shapes(paragraph, ctx);

        let id = index.to_string();
        let para_shape_id = paragraph.para_shape_id.to_string();
        let style_id = paragraph.style_id.to_string();
        start_tag_attrs(
            w,
            "hp:p",
            &[
                ("id", &id),
                ("paraPrIDRef", &para_shape_id),
                ("styleIDRef", &style_id),
                ("pageBreak", "0"),
                ("columnBreak", "0"),
                ("merged", "0"),
            ],
        )?;
        let runs = super::section::render_paragraph_runs(paragraph, ctx)?;
        w.get_mut()
            .write_all(runs.as_bytes())
            .map_err(|error| SerializeError::XmlError(error.to_string()))?;
        start_tag(w, "hp:linesegarray")?;
        if paragraph.line_segs.is_empty() {
            write_fallback_line_seg(w)?;
        } else {
            for line_seg in &paragraph.line_segs {
                write_line_seg(w, line_seg)?;
            }
        }
        end_tag(w, "hp:linesegarray")?;
        end_tag(w, "hp:p")?;
    }
    end_tag(w, "hp:subList")?;
    end_tag(w, "hp:caption")
}

fn write_cell_zones<W: Write>(w: &mut Writer<W>, table: &Table) -> Result<(), SerializeError> {
    if table.zones.is_empty() {
        return Ok(());
    }
    start_tag(w, "hp:cellzoneList")?;
    for zone in &table.zones {
        let start_row = zone.start_row.to_string();
        let start_col = zone.start_col.to_string();
        let end_row = zone.end_row.to_string();
        let end_col = zone.end_col.to_string();
        let border_fill_id = zone.border_fill_id.to_string();
        empty_tag(
            w,
            "hp:cellzone",
            &[
                ("startRowAddr", start_row.as_str()),
                ("startColAddr", start_col.as_str()),
                ("endRowAddr", end_row.as_str()),
                ("endColAddr", end_col.as_str()),
                ("borderFillIDRef", border_fill_id.as_str()),
            ],
        )?;
    }
    end_tag(w, "hp:cellzoneList")?;
    Ok(())
}

fn write_cell<W: Write>(
    w: &mut Writer<W>,
    cell: &Cell,
    ctx: &mut SerializeContext,
    fixed_unmeasured_line_policy: bool,
) -> Result<(), SerializeError> {
    let name = cell.field_name.as_deref().unwrap_or("");
    let header = bool01(cell.is_header);
    let has_margin = bool01(cell.apply_inner_margin);
    let border_ref = cell.border_fill_id.to_string();

    start_tag_attrs(
        w,
        "hp:tc",
        &[
            ("name", name),
            ("header", header),
            ("hasMargin", has_margin),
            ("protect", bool01(cell.protected)),
            ("editable", bool01(cell.editable)),
            ("dirty", "0"),
            ("borderFillIDRef", &border_ref),
        ],
    )?;

    // 자식 순서: subList, cellAddr, cellSpan, cellSz, cellMargin
    write_sub_list(w, cell, ctx, fixed_unmeasured_line_policy)?;
    write_cell_addr(w, cell)?;
    write_cell_span(w, cell)?;
    write_cell_sz(w, cell)?;
    write_cell_margin(w, cell)?;

    end_tag(w, "hp:tc")?;
    Ok(())
}

fn write_sub_list<W: Write>(
    w: &mut Writer<W>,
    cell: &Cell,
    ctx: &mut SerializeContext,
    fixed_unmeasured_line_policy: bool,
) -> Result<(), SerializeError> {
    start_tag_attrs(
        w,
        "hp:subList",
        &[
            ("id", ""),
            (
                "textDirection",
                if cell.text_direction == 1 {
                    "VERTICAL"
                } else {
                    "HORIZONTAL"
                },
            ),
            ("lineWrap", "BREAK"),
            ("vertAlign", cell_vert_align_str(cell.vertical_align)),
            ("linkListIDRef", "0"),
            ("linkListNextIDRef", "0"),
            ("textWidth", "0"),
            ("textHeight", "0"),
            ("hasTextRef", "0"),
            ("hasNumRef", "0"),
        ],
    )?;

    // 셀 내부 문단 재귀 — 각 문단은 간단한 <hp:p><hp:run><hp:t>텍스트</hp:t></hp:run></hp:p> 구조
    for (pi, para) in cell.paragraphs.iter().enumerate() {
        ctx.para_shape_ids.reference(para.para_shape_id);
        ctx.style_ids.reference(para.style_id as u16);
        text_runs::reference_explicit_char_shapes(para, ctx);

        let pi_str = pi.to_string();
        let ppr = para.para_shape_id.to_string();
        let sp = para.style_id.to_string();
        start_tag_attrs(
            w,
            "hp:p",
            &[
                ("id", &pi_str),
                ("paraPrIDRef", &ppr),
                ("styleIDRef", &sp),
                ("pageBreak", "0"),
                ("columnBreak", "0"),
                ("merged", "0"),
            ],
        )?;

        let runs_xml = super::section::render_paragraph_runs(para, ctx)?;
        w.get_mut()
            .write_all(runs_xml.as_bytes())
            .map_err(|e| SerializeError::XmlError(e.to_string()))?;

        // 본문 표는 편집 뒤 다시 조판한 줄바꿈을 보존한다. 머리말 고정 표의
        // 합성 줄 높이는 원본 조판값이 아니므로, 재열기에서 폰트 기준으로 다시
        // 계산하도록 미측정 상태로 기록해야 세로 가운데 정렬이 흔들리지 않는다.
        start_tag(w, "hp:linesegarray")?;
        if fixed_unmeasured_line_policy
            && (!para.line_segs_from_source || para.line_segs.is_empty())
        {
            write_unmeasured_line_seg(w)?;
        } else if !para.line_segs.is_empty() {
            for line_seg in &para.line_segs {
                write_line_seg(w, line_seg)?;
            }
        } else {
            write_fallback_line_seg(w)?;
        }
        end_tag(w, "hp:linesegarray")?;

        end_tag(w, "hp:p")?;
    }

    end_tag(w, "hp:subList")?;
    Ok(())
}

fn write_line_seg<W: Write>(
    w: &mut Writer<W>,
    line_seg: &crate::model::paragraph::LineSeg,
) -> Result<(), SerializeError> {
    let textpos = line_seg.text_start.to_string();
    let vertpos = line_seg.vertical_pos.to_string();
    let vertsize = line_seg.line_height.to_string();
    let textheight = line_seg.text_height.to_string();
    let baseline = line_seg.baseline_distance.to_string();
    let spacing = line_seg.line_spacing.to_string();
    let horzpos = line_seg.column_start.to_string();
    let horzsize = line_seg.segment_width.to_string();
    let flags = line_seg.tag.to_string();
    empty_tag(
        w,
        "hp:lineseg",
        &[
            ("textpos", &textpos),
            ("vertpos", &vertpos),
            ("vertsize", &vertsize),
            ("textheight", &textheight),
            ("baseline", &baseline),
            ("spacing", &spacing),
            ("horzpos", &horzpos),
            ("horzsize", &horzsize),
            ("flags", &flags),
        ],
    )
}

fn write_fallback_line_seg<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    empty_tag(
        w,
        "hp:lineseg",
        &[
            ("textpos", "0"),
            ("vertpos", "0"),
            ("vertsize", "1000"),
            ("textheight", "1000"),
            ("baseline", "850"),
            ("spacing", "600"),
            ("horzpos", "0"),
            ("horzsize", "12964"),
            ("flags", "393216"),
        ],
    )
}

fn write_unmeasured_line_seg<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    empty_tag(
        w,
        "hp:lineseg",
        &[
            ("textpos", "0"),
            ("vertpos", "0"),
            ("vertsize", "0"),
            ("textheight", "0"),
            ("baseline", "0"),
            ("spacing", "0"),
            ("horzpos", "0"),
            ("horzsize", "0"),
            ("flags", "393216"),
        ],
    )
}

fn write_cell_addr<W: Write>(w: &mut Writer<W>, cell: &Cell) -> Result<(), SerializeError> {
    let col = cell.col.to_string();
    let row = cell.row.to_string();
    empty_tag(w, "hp:cellAddr", &[("colAddr", &col), ("rowAddr", &row)])
}

fn write_cell_span<W: Write>(w: &mut Writer<W>, cell: &Cell) -> Result<(), SerializeError> {
    let cs = cell.col_span.max(1).to_string();
    let rs = cell.row_span.max(1).to_string();
    empty_tag(w, "hp:cellSpan", &[("colSpan", &cs), ("rowSpan", &rs)])
}

fn write_cell_sz<W: Write>(w: &mut Writer<W>, cell: &Cell) -> Result<(), SerializeError> {
    let w_s = cell.width.to_string();
    let h_s = cell.height.to_string();
    empty_tag(w, "hp:cellSz", &[("width", &w_s), ("height", &h_s)])
}

fn write_cell_margin<W: Write>(w: &mut Writer<W>, cell: &Cell) -> Result<(), SerializeError> {
    let l = cell.padding.left.to_string();
    let r = cell.padding.right.to_string();
    let t = cell.padding.top.to_string();
    let b = cell.padding.bottom.to_string();
    empty_tag(
        w,
        "hp:cellMargin",
        &[("left", &l), ("right", &r), ("top", &t), ("bottom", &b)],
    )
}

// ---------- enum 변환 헬퍼 ----------

fn bool01(b: bool) -> &'static str {
    if b {
        "1"
    } else {
        "0"
    }
}

fn text_wrap_str(w: TextWrap) -> &'static str {
    use TextWrap::*;
    match w {
        Square => "SQUARE",
        Tight => "TIGHT",
        Through => "THROUGH",
        TopAndBottom => "TOP_AND_BOTTOM",
        BehindText => "BEHIND_TEXT",
        InFrontOfText => "IN_FRONT_OF_TEXT",
    }
}

/// textFlow: TextWrap 에 따라 결정 (한컴 관찰값 기준).
fn text_flow_str(w: TextWrap) -> &'static str {
    use TextWrap::*;
    match w {
        Square | Tight | Through => "BOTH_SIDES",
        _ => "BOTH_SIDES",
    }
}

fn table_page_break_str(pb: TablePageBreak) -> &'static str {
    use TablePageBreak::*;
    match pb {
        None => "NONE",
        CellBreak => "CELL",
        RowBreak => "TABLE",
    }
}

fn caption_direction_str(direction: CaptionDirection) -> &'static str {
    match direction {
        CaptionDirection::Left => "LEFT",
        CaptionDirection::Right => "RIGHT",
        CaptionDirection::Top => "TOP",
        CaptionDirection::Bottom => "BOTTOM",
    }
}

fn vert_rel_to_str(v: VertRelTo) -> &'static str {
    use VertRelTo::*;
    match v {
        Paper => "PAPER",
        Page => "PAGE",
        Para => "PARA",
    }
}

fn horz_rel_to_str(h: HorzRelTo) -> &'static str {
    use HorzRelTo::*;
    match h {
        Paper => "PAPER",
        Page => "PAGE",
        Column => "COLUMN",
        Para => "PARA",
    }
}

fn vert_align_str(v: VertAlign) -> &'static str {
    use VertAlign::*;
    match v {
        Top => "TOP",
        Center => "CENTER",
        Bottom => "BOTTOM",
        Inside => "INSIDE",
        Outside => "OUTSIDE",
    }
}

fn horz_align_str(h: HorzAlign) -> &'static str {
    use HorzAlign::*;
    match h {
        Left => "LEFT",
        Center => "CENTER",
        Right => "RIGHT",
        Inside => "INSIDE",
        Outside => "OUTSIDE",
    }
}

fn cell_vert_align_str(v: VerticalAlign) -> &'static str {
    use VerticalAlign::*;
    match v {
        Top => "TOP",
        Center => "CENTER",
        Bottom => "BOTTOM",
    }
}

fn uses_fixed_unmeasured_line_policy(table: &Table) -> bool {
    matches!(
        table.table_role.as_deref(),
        Some("header_table" | "header_meta_table" | "title_table")
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::control::{Control, Field, FieldType};
    use crate::model::document::Document;
    use crate::model::paragraph::{CharShapeRef, FieldRange, LineSeg, Paragraph};
    use crate::model::table::{Cell, Table, TableZone};
    use crate::serializer::hwpx::context::SerializeContext;

    fn empty_table(rows: u16, cols: u16) -> Table {
        let mut t = Table::default();
        t.row_count = rows;
        t.col_count = cols;
        for r in 0..rows {
            for c in 0..cols {
                let mut cell = Cell::default();
                cell.col = c;
                cell.row = r;
                cell.col_span = 1;
                cell.row_span = 1;
                cell.width = 1000;
                cell.height = 300;
                cell.paragraphs.push(Paragraph::default());
                t.cells.push(cell);
            }
        }
        t.rebuild_grid();
        t
    }

    fn serialize(table: &Table) -> String {
        let doc = Document::default();
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let mut w: Writer<Vec<u8>> = Writer::new(Vec::new());
        write_table(&mut w, table, &mut ctx).expect("write_table");
        String::from_utf8(w.into_inner()).unwrap()
    }

    #[test]
    fn tbl_root_attrs_in_canonical_order() {
        let t = empty_table(2, 3);
        let xml = serialize(&t);
        assert!(xml.contains("<hp:tbl "), "should emit <hp:tbl>: {}", xml);
        // id → zOrder → numberingType → textWrap → textFlow → lock → dropcapstyle →
        // pageBreak → repeatHeader → rowCnt → colCnt → cellSpacing → borderFillIDRef → noAdjust
        let ip = xml.find("id=").unwrap();
        let zp = xml.find("zOrder=").unwrap();
        let nt = xml.find("numberingType=").unwrap();
        let tw = xml.find("textWrap=").unwrap();
        let tf = xml.find("textFlow=").unwrap();
        let rc = xml.find("rowCnt=").unwrap();
        let cc = xml.find("colCnt=").unwrap();
        let bf = xml.find("borderFillIDRef=").unwrap();
        let na = xml.find("noAdjust=").unwrap();
        assert!(
            ip < zp && zp < nt && nt < tw && tw < tf && tf < rc && rc < cc && cc < bf && bf < na
        );
    }

    #[test]
    fn tr_count_matches_row_count() {
        let t = empty_table(4, 2);
        let xml = serialize(&t);
        assert_eq!(xml.matches("<hp:tr>").count(), 4);
    }

    #[test]
    fn tc_count_matches_cell_count() {
        let t = empty_table(2, 3);
        let xml = serialize(&t);
        assert_eq!(xml.matches("<hp:tc ").count(), 6);
    }

    #[test]
    fn cells_have_canonical_child_order() {
        let t = empty_table(1, 1);
        let xml = serialize(&t);
        // subList → cellAddr → cellSpan → cellSz → cellMargin
        let sl = xml.find("<hp:subList ").unwrap();
        let ca = xml.find("<hp:cellAddr ").unwrap();
        let cs = xml.find("<hp:cellSpan ").unwrap();
        let cz = xml.find("<hp:cellSz ").unwrap();
        let cm = xml.find("<hp:cellMargin ").unwrap();
        assert!(sl < ca && ca < cs && cs < cz && cz < cm);
    }

    #[test]
    fn cell_addr_reflects_coordinates() {
        let t = empty_table(2, 2);
        let xml = serialize(&t);
        assert!(xml.contains(r#"<hp:cellAddr colAddr="0" rowAddr="0"/>"#));
        assert!(xml.contains(r#"<hp:cellAddr colAddr="1" rowAddr="0"/>"#));
        assert!(xml.contains(r#"<hp:cellAddr colAddr="0" rowAddr="1"/>"#));
        assert!(xml.contains(r#"<hp:cellAddr colAddr="1" rowAddr="1"/>"#));
    }

    #[test]
    fn cell_span_defaults_to_one() {
        let t = empty_table(1, 1);
        let xml = serialize(&t);
        assert!(xml.contains(r#"<hp:cellSpan colSpan="1" rowSpan="1"/>"#));
    }

    #[test]
    fn border_fill_id_ref_registered_in_ctx() {
        let doc = Document::default();
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let mut t = empty_table(1, 1);
        t.border_fill_id = 99;
        t.cells[0].border_fill_id = 99;
        let mut w: Writer<Vec<u8>> = Writer::new(Vec::new());
        write_table(&mut w, &t, &mut ctx).unwrap();
        // 99 는 등록되지 않은 borderFill → unresolved
        assert!(ctx.border_fill_ids.unresolved().contains(&99u16));
    }

    #[test]
    fn zero_border_fill_sentinel_does_not_require_header_definition() {
        let doc = Document::default();
        let mut ctx = SerializeContext::collect_from_document(&doc);
        let t = empty_table(1, 1);
        let mut w: Writer<Vec<u8>> = Writer::new(Vec::new());

        write_table(&mut w, &t, &mut ctx).unwrap();

        assert!(ctx.border_fill_ids.unresolved().is_empty());
    }

    #[test]
    fn table_zones_are_serialized_before_rows() {
        let mut t = empty_table(2, 2);
        t.zones.push(TableZone {
            start_col: 0,
            start_row: 0,
            end_col: 1,
            end_row: 0,
            border_fill_id: 3,
        });

        let xml = serialize(&t);
        let zone_list = xml.find("<hp:cellzoneList>").expect("cellzoneList");
        let first_row = xml.find("<hp:tr>").expect("first row");

        assert!(zone_list < first_row);
        assert!(xml.contains(
            r#"<hp:cellzone startRowAddr="0" startColAddr="0" endRowAddr="0" endColAddr="1" borderFillIDRef="3"/>"#
        ));
    }

    #[test]
    fn table_caption_serializes_geometry_and_paragraphs_before_inner_margin() {
        let mut table = empty_table(1, 1);
        table.caption = Some(Caption {
            direction: CaptionDirection::Top,
            width: 7200,
            spacing: 240,
            max_width: 6800,
            include_margin: true,
            paragraphs: vec![Paragraph {
                text: "표 제목".to_string(),
                char_offsets: vec![0, 1, 2, 3],
                ..Default::default()
            }],
            ..Default::default()
        });

        let xml = serialize(&table);
        let caption = xml.find("<hp:caption ").expect("caption");
        let inner_margin = xml.find("<hp:inMargin ").expect("inMargin");

        assert!(caption < inner_margin);
        assert!(xml.contains(
            r#"<hp:caption side="TOP" fullSz="1" width="7200" gap="240" lastWidth="6800">"#
        ));
        assert!(xml.contains("<hp:t>표 제목</hp:t>"));
    }

    #[test]
    fn cell_metadata_is_serialized_from_ir() {
        let mut t = empty_table(1, 1);
        let cell = &mut t.cells[0];
        cell.field_name = Some("입력셀".to_string());
        cell.apply_inner_margin = true;
        cell.text_direction = 1;
        cell.vertical_align = VerticalAlign::Bottom;
        cell.protected = true;
        cell.editable = true;

        let xml = serialize(&t);

        assert!(xml
            .contains(r#"<hp:tc name="입력셀" header="0" hasMargin="1" protect="1" editable="1""#));
        assert!(xml.contains(r#"textDirection="VERTICAL""#));
        assert!(xml.contains(r#"vertAlign="BOTTOM""#));
    }

    #[test]
    fn cell_text_runs_preserve_char_shapes_across_soft_line_break() {
        let mut t = empty_table(1, 1);
        let para = &mut t.cells[0].paragraphs[0];
        para.text = "셀A\n셀B".to_string();
        para.char_offsets = vec![0, 1, 2, 3, 4];
        para.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 7,
        });
        para.char_shapes.push(CharShapeRef {
            start_pos: 3,
            char_shape_id: 8,
        });

        let xml = serialize(&t);

        assert!(
            xml.contains(r#"<hp:run charPrIDRef="7"><hp:t>셀A<hp:lineBreak/></hp:t></hp:run><hp:run charPrIDRef="8"><hp:t>셀B</hp:t></hp:run>"#),
            "cell soft line break must preserve char shape runs: {}",
            xml
        );
    }

    #[test]
    fn cell_inline_control_preserves_adjacent_char_shapes() {
        let mut t = empty_table(1, 1);
        t.cells[0].paragraphs[0] = Paragraph {
            text: "앞뒤".to_string(),
            char_count: 11,
            char_offsets: vec![0, 9],
            char_shapes: vec![
                CharShapeRef {
                    start_pos: 0,
                    char_shape_id: 5,
                },
                CharShapeRef {
                    start_pos: 9,
                    char_shape_id: 6,
                },
            ],
            controls: vec![Control::Table(Box::default())],
            has_para_text: true,
            ..Default::default()
        };

        let xml = serialize(&t);
        let first_run = xml
            .find(r#"<hp:run charPrIDRef="5"><hp:t>앞</hp:t>"#)
            .expect("first styled run");
        let nested_table = xml[first_run..]
            .find("<hp:tbl ")
            .map(|offset| first_run + offset)
            .expect("nested table control");
        let second_run = xml[nested_table..]
            .find(r#"<hp:run charPrIDRef="6"><hp:t>뒤</hp:t></hp:run>"#)
            .map(|offset| nested_table + offset)
            .expect("second styled run");

        assert!(first_run < nested_table);
        assert!(nested_table < second_run);
    }

    #[test]
    fn cell_field_end_precedes_control_at_the_same_text_boundary() {
        let mut t = empty_table(1, 1);
        t.cells[0].paragraphs[0] = Paragraph {
            text: "앞".to_string(),
            char_count: 26,
            char_offsets: vec![8],
            controls: vec![
                Control::Field(Field {
                    field_type: FieldType::ClickHere,
                    field_id: 42,
                    ..Default::default()
                }),
                Control::Table(Box::default()),
            ],
            field_ranges: vec![FieldRange {
                start_char_idx: 0,
                end_char_idx: 1,
                control_idx: 0,
            }],
            has_para_text: true,
            ..Default::default()
        };

        let xml = serialize(&t);
        let field_begin = xml.find("<hp:fieldBegin ").expect("field begin");
        let text = xml[field_begin..]
            .find("<hp:t>앞</hp:t>")
            .map(|offset| field_begin + offset)
            .expect("field text");
        let field_end = xml[text..]
            .find("<hp:fieldEnd ")
            .map(|offset| text + offset)
            .expect("field end");
        let nested_table = xml[field_end..]
            .find("<hp:tbl ")
            .map(|offset| field_end + offset)
            .expect("nested table control");

        assert!(field_begin < text);
        assert!(text < field_end);
        assert!(field_end < nested_table);
    }

    #[test]
    fn cell_line_segs_preserve_ir_values_and_order() {
        let mut t = empty_table(1, 1);
        t.cells[0].paragraphs[0].line_segs_from_source = true;
        t.cells[0].paragraphs[0].line_segs = vec![
            LineSeg {
                text_start: 0,
                vertical_pos: 120,
                line_height: 900,
                text_height: 810,
                baseline_distance: 700,
                line_spacing: 90,
                column_start: 30,
                segment_width: 7200,
                tag: 11,
                ..Default::default()
            },
            LineSeg {
                text_start: 4,
                vertical_pos: 1110,
                line_height: 950,
                text_height: 820,
                baseline_distance: 710,
                line_spacing: 130,
                column_start: 40,
                segment_width: 7100,
                tag: 12,
                ..Default::default()
            },
        ];

        let xml = serialize(&t);

        assert_eq!(xml.matches("<hp:lineseg ").count(), 2);
        let first = r#"<hp:lineseg textpos="0" vertpos="120" vertsize="900" textheight="810" baseline="700" spacing="90" horzpos="30" horzsize="7200" flags="11"/>"#;
        let second = r#"<hp:lineseg textpos="4" vertpos="1110" vertsize="950" textheight="820" baseline="710" spacing="130" horzpos="40" horzsize="7100" flags="12"/>"#;
        assert!(
            xml.contains(first),
            "first cell lineseg must be preserved: {xml}"
        );
        assert!(
            xml.contains(second),
            "second cell lineseg must be preserved: {xml}"
        );
        assert!(xml.find(first).unwrap() < xml.find(second).unwrap());
    }

    #[test]
    fn cell_reflowed_line_segs_are_serialized_for_roundtrip_layout() {
        let mut t = empty_table(1, 1);
        let para = &mut t.cells[0].paragraphs[0];
        para.line_segs_from_source = false;
        para.line_segs = vec![
            LineSeg {
                text_start: 0,
                vertical_pos: 321,
                line_height: 4321,
                text_height: 4000,
                baseline_distance: 3500,
                line_spacing: 777,
                column_start: 12,
                segment_width: 3456,
                tag: 99,
                ..Default::default()
            },
            LineSeg {
                text_start: 8,
                vertical_pos: 4642,
                line_height: 4321,
                text_height: 4000,
                baseline_distance: 3500,
                line_spacing: 777,
                column_start: 12,
                segment_width: 3456,
                tag: 100,
                ..Default::default()
            },
        ];

        let xml = serialize(&t);

        assert_eq!(xml.matches("<hp:lineseg ").count(), 2);
        assert!(xml.contains(r#"<hp:lineseg textpos="0" vertpos="321" vertsize="4321" textheight="4000" baseline="3500" spacing="777" horzpos="12" horzsize="3456" flags="99"/>"#));
        assert!(xml.contains(r#"<hp:lineseg textpos="8" vertpos="4642" vertsize="4321" textheight="4000" baseline="3500" spacing="777" horzpos="12" horzsize="3456" flags="100"/>"#));
    }

    #[test]
    fn fixed_tables_export_reflowed_lines_as_unmeasured() {
        for role in ["header_table", "header_meta_table", "title_table"] {
            let mut t = empty_table(1, 1);
            t.table_role = Some(role.to_string());
            let para = &mut t.cells[0].paragraphs[0];
            para.line_segs_from_source = false;
            para.line_segs = vec![LineSeg {
                text_start: 0,
                vertical_pos: 321,
                line_height: 1600,
                text_height: 1000,
                baseline_distance: 850,
                line_spacing: 600,
                column_start: 12,
                segment_width: 3456,
                tag: 99,
                ..Default::default()
            }];

            let xml = serialize(&t);

            assert_eq!(xml.matches("<hp:lineseg ").count(), 1, "role={role}");
            assert!(
                xml.contains(r#"<hp:lineseg textpos="0" vertpos="0" vertsize="0" textheight="0" baseline="0" spacing="0" horzpos="0" horzsize="0" flags="393216"/>"#),
                "fixed header cells must reflow from font metrics after reopen: role={role}, xml={xml}"
            );
        }
    }

    #[test]
    fn fixed_tables_export_empty_source_lines_as_unmeasured() {
        for role in ["header_table", "header_meta_table", "title_table"] {
            let mut t = empty_table(1, 1);
            t.table_role = Some(role.to_string());
            let para = &mut t.cells[0].paragraphs[0];
            para.line_segs_from_source = true;
            para.line_segs.clear();

            let xml = serialize(&t);

            assert_eq!(xml.matches("<hp:lineseg ").count(), 1, "role={role}");
            assert!(
                xml.contains(r#"<hp:lineseg textpos="0" vertpos="0" vertsize="0" textheight="0" baseline="0" spacing="0" horzpos="0" horzsize="0" flags="393216"/>"#),
                "an empty source line cache must not become a measured fallback: role={role}, xml={xml}"
            );
        }
    }

    #[test]
    fn fixed_tables_preserve_nonempty_source_lines() {
        let mut t = empty_table(1, 1);
        t.table_role = Some("title_table".to_string());
        let para = &mut t.cells[0].paragraphs[0];
        para.line_segs_from_source = true;
        para.line_segs = vec![LineSeg {
            text_start: 0,
            vertical_pos: 0,
            line_height: 1400,
            text_height: 1400,
            baseline_distance: 1190,
            line_spacing: 840,
            column_start: 0,
            segment_width: 12964,
            tag: 393216,
            ..Default::default()
        }];

        let xml = serialize(&t);

        assert!(
            xml.contains(r#"<hp:lineseg textpos="0" vertpos="0" vertsize="1400" textheight="1400" baseline="1190" spacing="840" horzpos="0" horzsize="12964" flags="393216"/>"#),
            "genuine template line metrics must survive roundtrip: {xml}"
        );
    }

    #[test]
    fn payload_body_tables_preserve_reflowed_lines() {
        let mut t = empty_table(1, 1);
        t.table_role = Some("payload_table".to_string());
        let para = &mut t.cells[0].paragraphs[0];
        para.line_segs_from_source = false;
        para.line_segs = vec![LineSeg {
            text_start: 0,
            vertical_pos: 321,
            line_height: 4321,
            text_height: 4000,
            baseline_distance: 3500,
            line_spacing: 777,
            column_start: 12,
            segment_width: 3456,
            tag: 99,
            ..Default::default()
        }];

        let xml = serialize(&t);

        assert_eq!(xml.matches("<hp:lineseg ").count(), 1);
        assert!(
            xml.contains(r#"<hp:lineseg textpos="0" vertpos="321" vertsize="4321" textheight="4000" baseline="3500" spacing="777" horzpos="12" horzsize="3456" flags="99"/>"#),
            "payload body table reflowed metrics must survive roundtrip: {xml}"
        );
    }

    #[test]
    fn cell_line_seg_uses_fallback_only_when_ir_is_empty() {
        let t = empty_table(1, 1);
        let xml = serialize(&t);

        assert_eq!(xml.matches("<hp:lineseg ").count(), 1);
        assert!(xml.contains(r#"<hp:lineseg textpos="0" vertpos="0" vertsize="1000" textheight="1000" baseline="850" spacing="600" horzpos="0" horzsize="12964" flags="393216"/>"#));
    }
}
