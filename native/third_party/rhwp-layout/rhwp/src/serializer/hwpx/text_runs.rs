//! HWPX text run helpers shared by section and table serializers.

use std::io::Write;

use quick_xml::Writer;

use crate::model::paragraph::Paragraph;

use super::context::SerializeContext;
use super::utils::xml_escape;
use super::SerializeError;

/// 탭 기본 폭 (한컴이 열면서 재계산하지만 초기값으로 필요).
const TAB_DEFAULT_WIDTH: u32 = 4000;

pub(crate) fn reference_explicit_char_shapes(para: &Paragraph, ctx: &mut SerializeContext) {
    for cs_ref in &para.char_shapes {
        ctx.char_shape_ids.reference(cs_ref.char_shape_id);
    }
}

pub(crate) fn render_text_runs(para: &Paragraph) -> String {
    if para.text.is_empty() {
        return render_hp_run(cursor_char_shape_id(para), "");
    }

    let mut out = String::new();
    let mut text_buf = String::new();
    let mut current_char_shape_id: Option<u32> = None;
    let mut expected_utf16_pos = 0u32;

    for (idx, c) in para.text.chars().enumerate() {
        let char_pos = para
            .char_offsets
            .get(idx)
            .copied()
            .unwrap_or(expected_utf16_pos);
        let char_shape_id = active_char_shape_id(para, char_pos);

        if current_char_shape_id.is_some_and(|current| current != char_shape_id) {
            flush_run(&mut out, current_char_shape_id.unwrap(), &mut text_buf);
        }

        current_char_shape_id = Some(char_shape_id);
        text_buf.push(c);

        let width = char_utf16_width(c);
        if char_pos >= expected_utf16_pos {
            expected_utf16_pos = char_pos.saturating_add(width);
        } else {
            expected_utf16_pos = expected_utf16_pos.saturating_add(width);
        }
    }

    if let Some(char_shape_id) = current_char_shape_id {
        flush_run(&mut out, char_shape_id, &mut text_buf);
        let cursor_char_shape_id = cursor_char_shape_id(para);
        if cursor_char_shape_id != char_shape_id {
            out.push_str(&render_hp_run(cursor_char_shape_id, ""));
        }
    }

    out
}

fn cursor_char_shape_id(para: &Paragraph) -> u32 {
    active_char_shape_id(para, para.char_count.saturating_sub(1))
}

pub(crate) fn write_text_runs<W: Write>(
    w: &mut Writer<W>,
    para: &Paragraph,
) -> Result<(), SerializeError> {
    let xml = render_text_runs(para);
    w.get_mut()
        .write_all(xml.as_bytes())
        .map_err(|e| SerializeError::XmlError(e.to_string()))
}

pub(crate) fn render_hp_t_content(text: &str) -> String {
    let mut t_xml = String::from("<hp:t>");
    let mut buf = String::new();
    for c in text.chars() {
        match c {
            '\t' => {
                flush_buf(&mut t_xml, &mut buf);
                t_xml.push_str(&format!(
                    r#"<hp:tab width="{}" leader="0" type="1"/>"#,
                    TAB_DEFAULT_WIDTH
                ));
            }
            '\n' => {
                flush_buf(&mut t_xml, &mut buf);
                t_xml.push_str("<hp:lineBreak/>");
            }
            '\u{2007}' => {
                flush_buf(&mut t_xml, &mut buf);
                t_xml.push_str("<hp:fwSpace/>");
            }
            c if (c as u32) < 0x20 => { /* 기타 제어문자 무시 */ }
            c => buf.push(c),
        }
    }
    flush_buf(&mut t_xml, &mut buf);
    t_xml.push_str("</hp:t>");
    t_xml
}

fn render_hp_run(char_shape_id: u32, text: &str) -> String {
    format!(
        r#"<hp:run charPrIDRef="{}">{}</hp:run>"#,
        char_shape_id,
        render_hp_t_content(text)
    )
}

fn flush_run(out: &mut String, char_shape_id: u32, text_buf: &mut String) {
    if text_buf.is_empty() {
        return;
    }
    out.push_str(&render_hp_run(char_shape_id, text_buf));
    text_buf.clear();
}

fn flush_buf(t_xml: &mut String, buf: &mut String) {
    if !buf.is_empty() {
        t_xml.push_str(&xml_escape(buf));
        buf.clear();
    }
}

fn first_char_shape_id(para: &Paragraph) -> u32 {
    para.char_shapes
        .first()
        .map(|r| r.char_shape_id)
        .unwrap_or(0)
}

pub(crate) fn active_char_shape_id(para: &Paragraph, utf16_pos: u32) -> u32 {
    let mut selected: Option<(u32, u32, usize)> = None;

    for (idx, cs_ref) in para.char_shapes.iter().enumerate() {
        if cs_ref.start_pos > utf16_pos {
            continue;
        }

        match selected {
            Some((best_pos, _, best_idx))
                if best_pos > cs_ref.start_pos
                    || (best_pos == cs_ref.start_pos && best_idx > idx) => {}
            _ => selected = Some((cs_ref.start_pos, cs_ref.char_shape_id, idx)),
        }
    }

    selected
        .map(|(_, char_shape_id, _)| char_shape_id)
        .unwrap_or_else(|| first_char_shape_id(para))
}

fn char_utf16_width(c: char) -> u32 {
    if c == '\t' {
        8
    } else if (c as u32) > 0xFFFF {
        2
    } else {
        1
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::paragraph::CharShapeRef;

    #[test]
    fn text_runs_follow_char_shape_offsets_across_soft_line_break() {
        let mut para = Paragraph::default();
        para.text = "AA\nBB".to_string();
        para.char_count = 6;
        para.char_offsets = vec![0, 1, 2, 3, 4];
        para.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 5,
        });
        para.char_shapes.push(CharShapeRef {
            start_pos: 3,
            char_shape_id: 6,
        });

        let xml = render_text_runs(&para);

        assert_eq!(
            xml,
            r#"<hp:run charPrIDRef="5"><hp:t>AA<hp:lineBreak/></hp:t></hp:run><hp:run charPrIDRef="6"><hp:t>BB</hp:t></hp:run>"#
        );
    }

    #[test]
    fn empty_text_keeps_active_char_shape_for_new_paragraph() {
        let mut para = Paragraph::default();
        para.char_shapes.push(CharShapeRef {
            start_pos: 0,
            char_shape_id: 9,
        });

        assert_eq!(
            render_text_runs(&para),
            r#"<hp:run charPrIDRef="9"><hp:t></hp:t></hp:run>"#
        );
    }

    #[test]
    fn trailing_empty_run_preserves_cursor_char_shape() {
        let para = Paragraph {
            char_count: 4,
            text: "본문".to_string(),
            char_offsets: vec![0, 1],
            char_shapes: vec![
                CharShapeRef {
                    start_pos: 0,
                    char_shape_id: 3,
                },
                CharShapeRef {
                    start_pos: 2,
                    char_shape_id: 7,
                },
            ],
            ..Default::default()
        };

        assert_eq!(
            render_text_runs(&para),
            r#"<hp:run charPrIDRef="3"><hp:t>본문</hp:t></hp:run><hp:run charPrIDRef="7"><hp:t></hp:t></hp:run>"#
        );
    }

    #[test]
    fn fixed_width_space_is_distinct_from_ascii_space() {
        let xml = render_hp_t_content("A \u{2007}B");

        assert_eq!(xml, "<hp:t>A <hp:fwSpace/>B</hp:t>");
        assert!(!xml.contains('\u{2007}'));
    }
}
