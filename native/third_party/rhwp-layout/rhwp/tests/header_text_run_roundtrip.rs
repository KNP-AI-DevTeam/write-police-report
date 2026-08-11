use std::io::{Cursor, Read};

use rhwp::model::control::Control;
use rhwp::model::document::{Document, Section};
use rhwp::model::header_footer::Header;
use rhwp::model::paragraph::{CharShapeRef, Paragraph};
use rhwp::model::style::CharShape;
use rhwp::serializer::hwpx::serialize_hwpx;

#[test]
fn header_char_shape_runs_are_adjacent_in_exported_hwpx() {
    let mut header_paragraph = Paragraph::default();
    header_paragraph.text = "머리말A\n머리말B".to_string();
    header_paragraph.char_offsets = vec![0, 1, 2, 3, 4, 5, 6, 7, 8];
    header_paragraph.char_shapes = vec![
        CharShapeRef {
            start_pos: 0,
            char_shape_id: 0,
        },
        CharShapeRef {
            start_pos: 5,
            char_shape_id: 1,
        },
    ];

    let mut host_paragraph = Paragraph::default();
    host_paragraph
        .controls
        .push(Control::Header(Box::new(Header {
            paragraphs: vec![header_paragraph],
            ..Default::default()
        })));
    let mut document = Document::default();
    document.doc_info.char_shapes = vec![CharShape::default(), CharShape::default()];
    document.sections.push(Section {
        paragraphs: vec![host_paragraph],
        ..Default::default()
    });

    let bytes = serialize_hwpx(&document).expect("serialize HWPX");
    let mut archive = zip::ZipArchive::new(Cursor::new(bytes)).expect("open HWPX");
    let mut section = archive
        .by_name("Contents/section0.xml")
        .expect("section XML");
    let mut xml = String::new();
    section.read_to_string(&mut xml).expect("read section XML");

    assert!(xml.contains(
        r#"<hp:run charPrIDRef="0"><hp:t>머리말A<hp:lineBreak/></hp:t></hp:run><hp:run charPrIDRef="1"><hp:t>머리말B</hp:t></hp:run>"#
    ));
    assert!(!xml.contains(r#"<hp:run charPrIDRef="0"><hp:run"#));
}
