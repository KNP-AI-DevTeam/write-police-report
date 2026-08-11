use std::io::{Cursor, Read};

use rhwp::model::control::Control;
use rhwp::model::document::{Document, Section};
use rhwp::model::paragraph::{LineSeg, Paragraph};
use rhwp::model::style::{BorderFill, CharShape, ParaShape, Style};
use rhwp::model::table::{Cell, Table};
use rhwp::parser::parse_document;
use rhwp::serializer::hwpx::serialize_hwpx;

fn serialized_cell_bytes(line_segs_from_source: bool) -> Vec<u8> {
    let mut cell_paragraph = Paragraph::default();
    cell_paragraph.text = "가운데 정렬 셀".to_string();
    cell_paragraph.line_segs_from_source = line_segs_from_source;
    cell_paragraph.line_segs = vec![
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
            text_start: 4,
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

    let mut cell = Cell::default();
    cell.col_span = 1;
    cell.row_span = 1;
    cell.width = 10000;
    cell.height = 5000;
    cell.border_fill_id = 1;
    cell.paragraphs.push(cell_paragraph);

    let mut table = Table::default();
    table.row_count = 1;
    table.col_count = 1;
    table.border_fill_id = 1;
    table.cells.push(cell);
    table.rebuild_grid();

    let mut host_paragraph = Paragraph::default();
    host_paragraph
        .controls
        .push(Control::Table(Box::new(table)));

    let mut document = Document::default();
    document.doc_info.para_shapes.push(ParaShape::default());
    document.doc_info.char_shapes.push(CharShape::default());
    document.doc_info.border_fills.push(BorderFill::default());
    document.doc_info.styles.push(Style::default());
    document.sections.push(Section {
        paragraphs: vec![host_paragraph],
        ..Default::default()
    });

    serialize_hwpx(&document).expect("serialize HWPX")
}

fn serialized_cell_xml(line_segs_from_source: bool) -> String {
    let bytes = serialized_cell_bytes(line_segs_from_source);
    let mut archive = zip::ZipArchive::new(Cursor::new(bytes)).expect("open HWPX");
    let mut section = archive
        .by_name("Contents/section0.xml")
        .expect("section XML");
    let mut xml = String::new();
    section.read_to_string(&mut xml).expect("read section XML");
    xml
}

#[test]
fn reflowed_cell_lineseg_remains_roundtrippable() {
    let xml = serialized_cell_xml(false);

    assert!(xml.contains(
        r#"<hp:lineseg textpos="0" vertpos="321" vertsize="4321" textheight="4000" baseline="3500" spacing="777" horzpos="12" horzsize="3456" flags="99"/>"#
    ), "{xml}");
}

#[test]
fn source_cell_lineseg_remains_roundtrippable() {
    let xml = serialized_cell_xml(true);

    assert!(xml.contains(
        r#"<hp:lineseg textpos="0" vertpos="321" vertsize="4321" textheight="4000" baseline="3500" spacing="777" horzpos="12" horzsize="3456" flags="99"/>"#
    ), "{xml}");
}

#[test]
fn reflowed_cell_linesegs_survive_serialize_and_parse() {
    let bytes = serialized_cell_bytes(false);
    let document = parse_document(&bytes).expect("parse serialized HWPX");
    let table = document.sections[0].paragraphs[0]
        .controls
        .iter()
        .find_map(|control| match control {
            Control::Table(table) => Some(table),
            _ => None,
        })
        .expect("parsed table control");
    let line_segs = &table.cells[0].paragraphs[0].line_segs;

    assert_eq!(line_segs.len(), 2);
    assert_eq!(line_segs[0].text_start, 0);
    assert_eq!(line_segs[0].vertical_pos, 321);
    assert_eq!(line_segs[1].text_start, 4);
    assert_eq!(line_segs[1].vertical_pos, 4642);
}
