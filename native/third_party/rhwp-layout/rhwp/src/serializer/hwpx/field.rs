//! 필드 컨트롤 직렬화 — Bookmark, Hyperlink, Field (fieldBegin/End).
//!
//! Stage 5 (#182): 인라인 필드 컨트롤의 `<hp:fieldBegin>` / `<hp:fieldEnd>` 및 `<hp:bookmark>`
//! 의 XML 뼈대를 제공한다. 각주(`<hp:fn>`) / 미주(`<hp:en>`) 는 향후 이슈에서 확장.
//!
#![allow(dead_code)]

use std::io::Write;

use quick_xml::Writer;

use crate::model::control::{Bookmark, Field, FieldType, Hyperlink};

use super::utils::{empty_tag, end_tag, start_tag, start_tag_attrs, text};
use super::SerializeError;

// =====================================================================
// <hp:bookmark>
// =====================================================================

pub fn write_bookmark<W: Write>(w: &mut Writer<W>, bm: &Bookmark) -> Result<(), SerializeError> {
    empty_tag(w, "hp:bookmark", &[("name", &bm.name)])
}

// =====================================================================
// <hp:fieldBegin> / <hp:fieldEnd>
// =====================================================================

/// `<hp:fieldBegin>` — 필드 시작 마커.
///
/// HWPX 필드는 텍스트 흐름 안에서 `<hp:fieldBegin>` ~ 텍스트 ~ `<hp:fieldEnd>` 쌍으로 표현된다.
pub fn write_field_begin<W: Write>(w: &mut Writer<W>, field: &Field) -> Result<(), SerializeError> {
    let id_str = field.field_id.to_string();
    let properties = field.properties.to_string();
    let ft = field_type_str(field.field_type);
    start_tag_attrs(
        w,
        "hp:fieldBegin",
        &[
            ("id", &id_str),
            ("type", ft),
            ("name", field.ctrl_data_name.as_deref().unwrap_or("")),
            ("editable", bool01(field.is_editable_in_form())),
        ],
    )?;
    start_tag_attrs(w, "hp:parameters", &[("cnt", "2"), ("name", "")])?;
    start_tag_attrs(w, "hp:integerParam", &[("name", "Prop")])?;
    text(w, &properties)?;
    end_tag(w, "hp:integerParam")?;
    start_tag_attrs(
        w,
        "hp:stringParam",
        &[("name", "Command"), ("xml:space", "preserve")],
    )?;
    text(w, &field.command)?;
    end_tag(w, "hp:stringParam")?;
    end_tag(w, "hp:parameters")?;
    end_tag(w, "hp:fieldBegin")
}

/// `<hp:fieldEnd>` — 필드 끝 마커.
pub fn write_field_end<W: Write>(w: &mut Writer<W>, field_id: u32) -> Result<(), SerializeError> {
    let id_str = field_id.to_string();
    empty_tag(w, "hp:fieldEnd", &[("beginIDRef", &id_str)])
}

// =====================================================================
// 하이퍼링크 (필드의 특수형) — <hp:fieldBegin type="HYPERLINK"> 변형
// =====================================================================

pub fn write_hyperlink_begin<W: Write>(
    w: &mut Writer<W>,
    link: &Hyperlink,
    field_id: u32,
) -> Result<(), SerializeError> {
    // command 에 URL 이 들어감. 실제 한컴은 별도 command 파싱 필요.
    let id_str = field_id.to_string();
    let url = &link.url;
    empty_tag(
        w,
        "hp:fieldBegin",
        &[
            ("id", &id_str),
            ("type", "HYPERLINK"),
            ("name", ""),
            ("editable", "0"),
            ("command", url),
        ],
    )
}

// =====================================================================
// 각주 / 미주 뼈대 — <hp:fn> / <hp:en>
// =====================================================================

/// `<hp:fn>` 각주 뼈대 (내부 문단 직렬화는 #186 에서 연결).
pub fn write_footnote_open<W: Write>(w: &mut Writer<W>, number: u16) -> Result<(), SerializeError> {
    let n = number.to_string();
    start_tag(w, "hp:fn")?;
    empty_tag(w, "hp:autoNum", &[("num", &n)])?;
    Ok(())
}

pub fn write_footnote_close<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    end_tag(w, "hp:fn")
}

pub fn write_endnote_open<W: Write>(w: &mut Writer<W>, number: u16) -> Result<(), SerializeError> {
    let n = number.to_string();
    start_tag(w, "hp:en")?;
    empty_tag(w, "hp:autoNum", &[("num", &n)])?;
    Ok(())
}

pub fn write_endnote_close<W: Write>(w: &mut Writer<W>) -> Result<(), SerializeError> {
    end_tag(w, "hp:en")
}

// =====================================================================
// 헬퍼
// =====================================================================

fn bool01(b: bool) -> &'static str {
    if b {
        "1"
    } else {
        "0"
    }
}

fn field_type_str(t: FieldType) -> &'static str {
    use FieldType::*;
    match t {
        Unknown => "UNKNOWN",
        Date => "DATE",
        DocDate => "DOC_DATE",
        Path => "PATH",
        Bookmark => "BOOKMARK",
        MailMerge => "MAILMERGE",
        CrossRef => "CROSSREF",
        Formula => "FORMULA",
        ClickHere => "CLICK_HERE",
        Summary => "SUMMARY",
        UserInfo => "USER_INFO",
        Hyperlink => "HYPERLINK",
        Memo => "MEMO",
        PrivateInfoSecurity => "PRIVATE_INFO",
        TableOfContents => "TOC",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::control::{Bookmark, Control, Field, FieldType, Hyperlink};
    use crate::parser::hwpx::section::parse_hwpx_section;

    fn to_string<F: FnOnce(&mut Writer<Vec<u8>>) -> Result<(), SerializeError>>(f: F) -> String {
        let mut w: Writer<Vec<u8>> = Writer::new(Vec::new());
        f(&mut w).expect("write");
        String::from_utf8(w.into_inner()).unwrap()
    }

    fn section_with_field(begin: &str, end: &str) -> String {
        format!(
            r#"<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:ctrl>{begin}</hp:ctrl></hp:run>
    <hp:run charPrIDRef="0"><hp:t>필드 값</hp:t></hp:run>
    <hp:run charPrIDRef="0"><hp:ctrl>{end}</hp:ctrl></hp:run>
  </hp:p>
</hs:sec>"#
        )
    }

    fn parse_only_field(xml: &str) -> Field {
        let section = parse_hwpx_section(xml).expect("parse section");
        match &section.paragraphs[0].controls[0] {
            Control::Field(field) => field.clone(),
            other => panic!("expected field, got {other:?}"),
        }
    }

    #[test]
    fn bookmark_emits_name() {
        let bm = Bookmark {
            name: "chapter1".to_string(),
        };
        let xml = to_string(|w| write_bookmark(w, &bm));
        assert!(xml.contains(r#"<hp:bookmark name="chapter1"/>"#), "{}", xml);
    }

    #[test]
    fn field_begin_emits_type_attr() {
        let mut f = Field::default();
        f.field_type = FieldType::ClickHere;
        f.field_id = 42;
        let xml = to_string(|w| write_field_begin(w, &f));
        assert!(xml.contains(r#"id="42""#));
        assert!(xml.contains(r#"type="CLICK_HERE""#));
        assert!(xml.contains(r#"<hp:integerParam name="Prop">0</hp:integerParam>"#));
        assert!(xml.contains(r#"<hp:stringParam name="Command" xml:space="preserve">"#));
    }

    #[test]
    fn field_end_references_begin_id() {
        let xml = to_string(|w| write_field_end(w, 42));
        assert!(xml.contains(r#"<hp:fieldEnd beginIDRef="42"/>"#));
    }

    #[test]
    fn hyperlink_begin_uses_url_command() {
        let link = Hyperlink {
            url: "https://example.com".to_string(),
            text: "".to_string(),
        };
        let xml = to_string(|w| write_hyperlink_begin(w, &link, 7));
        assert!(xml.contains(r#"type="HYPERLINK""#));
        assert!(xml.contains(r#"command="https://example.com""#));
    }

    #[test]
    fn footnote_emits_autoNum() {
        let xml = to_string(|w| {
            write_footnote_open(w, 3)?;
            write_footnote_close(w)
        });
        assert!(xml.contains("<hp:fn>"));
        assert!(xml.contains(r#"<hp:autoNum num="3"/>"#));
        assert!(xml.contains("</hp:fn>"));
    }

    #[test]
    fn field_type_str_covers_main_variants() {
        assert_eq!(field_type_str(FieldType::Hyperlink), "HYPERLINK");
        assert_eq!(field_type_str(FieldType::Bookmark), "BOOKMARK");
        assert_eq!(field_type_str(FieldType::Date), "DATE");
        assert_eq!(field_type_str(FieldType::TableOfContents), "TOC");
    }

    #[test]
    fn field_parse_serialize_parse_preserves_supported_state_and_xml_text() {
        let source = section_with_field(
            r#"<hp:fieldBegin id="1191555207" type="CLICK_HERE" name="필드&lt;&amp;&quot;" editable="0">
  <hp:parameters cnt="2" name="">
    <hp:integerParam name="Prop">8</hp:integerParam>
    <hp:stringParam name="Command" xml:space="preserve">명령 &lt;값&gt; &amp; &quot;인용&quot;  </hp:stringParam>
  </hp:parameters>
</hp:fieldBegin>"#,
            r#"<hp:fieldEnd beginIDRef="1191555207"/>"#,
        );
        let first = parse_only_field(&source);

        let begin = to_string(|w| write_field_begin(w, &first));
        let end = to_string(|w| write_field_end(w, first.field_id));
        let second = parse_only_field(&section_with_field(&begin, &end));

        assert_eq!(second.field_id, first.field_id);
        assert_eq!(second.field_type, first.field_type);
        assert_eq!(second.ctrl_data_name, first.ctrl_data_name);
        assert_eq!(second.properties, first.properties);
        assert_eq!(second.command, first.command);
        assert!(begin.contains(r#"editable="0""#));
        assert!(begin.contains(r#"<hp:integerParam name="Prop">8</hp:integerParam>"#));
        assert!(begin.contains("명령 &lt;값&gt; &amp; &quot;인용&quot;  "));
    }
}
