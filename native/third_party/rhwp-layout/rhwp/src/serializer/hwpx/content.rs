//! Contents/content.hpf — OPF 패키지 매니페스트
//!
//! `parser::hwpx::content`의 역방향. 한컴 호환을 위해 14개 네임스페이스와
//! 기본 metadata를 선언한다.

use std::collections::{HashMap, HashSet};
use std::io::Cursor;

use quick_xml::events::{BytesStart, Event};
use quick_xml::{Reader, Writer};

use crate::model::document::HwpxBinDataBinding;

use super::utils::{empty_tag, end_tag, start_tag_attrs, text, write_xml_decl};
use super::SerializeError;

/// BinData 엔트리 (manifest 등록용)
#[derive(Debug, Clone)]
pub struct BinDataEntry {
    pub id: String,
    pub href: String,
    pub media_type: String,
}

#[derive(Debug, Clone)]
struct ManifestItem {
    id: String,
    href: String,
    media_type: String,
}

/// 원본 metadata/확장 manifest 항목을 유지하면서 동적 section/BinData 관계만 갱신한다.
pub fn merge_content_hpf(
    original: &[u8],
    original_section_hrefs: &[String],
    original_bin_data: &[HwpxBinDataBinding],
    section_hrefs: &[String],
    bin_data: &[BinDataEntry],
) -> Result<Vec<u8>, SerializeError> {
    if original_section_hrefs == section_hrefs
        && original_bin_data.len() == bin_data.len()
        && original_bin_data.iter().zip(bin_data).all(|(old, new)| {
            old.manifest_id == new.id && old.href == new.href && old.media_type == new.media_type
        })
    {
        return Ok(original.to_vec());
    }

    let manifest_items = read_manifest_items(original)?;
    let mut all_ids = manifest_items
        .iter()
        .map(|item| item.id.clone())
        .collect::<HashSet<_>>();
    let by_href = manifest_items
        .iter()
        .map(|item| (item.href.as_str(), item))
        .collect::<HashMap<_, _>>();
    let header_item = by_href.get("Contents/header.xml").copied();
    let header_id = header_item
        .map(|item| item.id.clone())
        .unwrap_or_else(|| "header".to_string());

    let mut desired = Vec::<ManifestItem>::new();
    desired.push(ManifestItem {
        id: header_id.clone(),
        href: "Contents/header.xml".to_string(),
        media_type: header_item
            .map(|item| item.media_type.clone())
            .unwrap_or_else(|| "application/xml".to_string()),
    });

    let original_section_ids = original_section_hrefs
        .iter()
        .filter_map(|href| {
            by_href
                .get(href.as_str())
                .map(|item| (href, item.id.clone()))
        })
        .collect::<HashMap<_, _>>();
    for (index, href) in section_hrefs.iter().enumerate() {
        let id = original_section_ids.get(href).cloned().unwrap_or_else(|| {
            let mut suffix = index;
            loop {
                let candidate = format!("section{suffix}");
                suffix += 1;
                if all_ids.insert(candidate.clone()) {
                    break candidate;
                }
            }
        });
        desired.push(ManifestItem {
            id,
            href: href.clone(),
            media_type: by_href
                .get(href.as_str())
                .map(|item| item.media_type.clone())
                .unwrap_or_else(|| "application/xml".to_string()),
        });
    }
    desired.extend(bin_data.iter().map(|entry| ManifestItem {
        id: entry.id.clone(),
        href: entry.href.clone(),
        media_type: entry.media_type.clone(),
    }));

    let mut desired_ids = HashSet::new();
    let mut desired_hrefs = HashSet::new();
    for item in &desired {
        if !desired_ids.insert(item.id.as_str()) || !desired_hrefs.insert(item.href.as_str()) {
            return Err(SerializeError::UnsupportedInput(format!(
                "content.hpf에 중복되는 동적 관계가 있어 안전하게 저장할 수 없어요: id={}, href={}",
                item.id, item.href
            )));
        }
        if manifest_items.iter().any(|old| {
            old.id == item.id
                && old.href != item.href
                && !is_original_dynamic_href(&old.href, original_section_hrefs, original_bin_data)
        }) {
            return Err(SerializeError::UnsupportedInput(format!(
                "content.hpf 확장 항목과 동적 관계 ID가 충돌해 저장하지 않았어요: {}",
                item.id
            )));
        }
    }

    rewrite_content_hpf(
        original,
        original_section_hrefs,
        original_bin_data,
        &desired,
        &header_id,
    )
}

fn read_manifest_items(original: &[u8]) -> Result<Vec<ManifestItem>, SerializeError> {
    let mut reader = Reader::from_reader(original);
    let mut buf = Vec::new();
    let mut in_manifest = false;
    let mut found_manifest = false;
    let mut items = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(event)) => {
                let name = event.name();
                let local = local_name(name.as_ref());
                if local == b"manifest" {
                    in_manifest = true;
                    found_manifest = true;
                } else if in_manifest && local == b"item" {
                    items.push(manifest_item(&event));
                }
            }
            Ok(Event::Empty(event))
                if in_manifest && local_name(event.name().as_ref()) == b"item" =>
            {
                items.push(manifest_item(&event));
            }
            Ok(Event::End(event)) if local_name(event.name().as_ref()) == b"manifest" => {
                in_manifest = false;
            }
            Ok(Event::Eof) => break,
            Err(error) => {
                return Err(SerializeError::UnsupportedInput(format!(
                    "원본 content.hpf를 읽을 수 없어 저장하지 않았어요: {error}"
                )))
            }
            _ => {}
        }
        buf.clear();
    }
    if !found_manifest {
        return Err(SerializeError::UnsupportedInput(
            "원본 content.hpf에 manifest가 없어 안전하게 저장할 수 없어요".to_string(),
        ));
    }
    Ok(items)
}

fn rewrite_content_hpf(
    original: &[u8],
    original_section_hrefs: &[String],
    original_bin_data: &[HwpxBinDataBinding],
    desired: &[ManifestItem],
    header_id: &str,
) -> Result<Vec<u8>, SerializeError> {
    let desired_by_href = desired
        .iter()
        .map(|item| (item.href.as_str(), item))
        .collect::<HashMap<_, _>>();
    let desired_spine_ids = std::iter::once(header_id)
        .chain(
            desired
                .iter()
                .filter(|item| {
                    item.href != "Contents/header.xml" && item.media_type == "application/xml"
                })
                .filter(|item| item.href.contains("section"))
                .map(|item| item.id.as_str()),
        )
        .collect::<Vec<_>>();
    let old_dynamic_ids = read_manifest_items(original)?
        .into_iter()
        .filter(|item| {
            is_original_dynamic_href(&item.href, original_section_hrefs, original_bin_data)
        })
        .map(|item| item.id)
        .collect::<HashSet<_>>();

    let mut reader = Reader::from_reader(original);
    let mut writer = Writer::new(Vec::with_capacity(original.len()));
    let mut buf = Vec::new();
    let mut in_manifest = false;
    let mut in_spine = false;
    let mut found_spine = false;
    let mut skip_depth = 0usize;
    let mut emitted_hrefs = HashSet::<String>::new();
    let mut emitted_spine_ids = HashSet::<String>::new();

    loop {
        let event = reader.read_event_into(&mut buf).map_err(|error| {
            SerializeError::UnsupportedInput(format!(
                "원본 content.hpf를 갱신할 수 없어 저장하지 않았어요: {error}"
            ))
        })?;

        if skip_depth > 0 {
            match event {
                Event::Start(_) => skip_depth += 1,
                Event::End(_) => skip_depth -= 1,
                Event::Eof => break,
                _ => {}
            }
            buf.clear();
            continue;
        }

        match &event {
            Event::Start(start) if local_name(start.name().as_ref()) == b"manifest" => {
                in_manifest = true;
                write_event(&mut writer, event.into_owned())?;
            }
            Event::Start(start) if local_name(start.name().as_ref()) == b"spine" => {
                in_spine = true;
                found_spine = true;
                write_event(&mut writer, event.into_owned())?;
            }
            Event::Start(start) if in_manifest && local_name(start.name().as_ref()) == b"item" => {
                let item = manifest_item(start);
                if is_original_dynamic_href(&item.href, original_section_hrefs, original_bin_data) {
                    if desired_by_href
                        .get(item.href.as_str())
                        .is_some_and(|wanted| {
                            wanted.id == item.id && wanted.media_type == item.media_type
                        })
                    {
                        emitted_hrefs.insert(item.href);
                        write_event(&mut writer, event.into_owned())?;
                    } else {
                        skip_depth = 1;
                    }
                } else {
                    write_event(&mut writer, event.into_owned())?;
                }
            }
            Event::Empty(start) if in_manifest && local_name(start.name().as_ref()) == b"item" => {
                let item = manifest_item(start);
                if is_original_dynamic_href(&item.href, original_section_hrefs, original_bin_data) {
                    if desired_by_href
                        .get(item.href.as_str())
                        .is_some_and(|wanted| {
                            wanted.id == item.id && wanted.media_type == item.media_type
                        })
                    {
                        emitted_hrefs.insert(item.href);
                        write_event(&mut writer, event.into_owned())?;
                    }
                } else {
                    write_event(&mut writer, event.into_owned())?;
                }
            }
            Event::Start(start) if in_spine && local_name(start.name().as_ref()) == b"itemref" => {
                let idref = attr_value(start, b"idref");
                if old_dynamic_ids.contains(&idref) {
                    if desired_spine_ids.contains(&idref.as_str()) {
                        emitted_spine_ids.insert(idref);
                        write_event(&mut writer, event.into_owned())?;
                    } else {
                        skip_depth = 1;
                    }
                } else {
                    write_event(&mut writer, event.into_owned())?;
                }
            }
            Event::Empty(start) if in_spine && local_name(start.name().as_ref()) == b"itemref" => {
                let idref = attr_value(start, b"idref");
                if old_dynamic_ids.contains(&idref) {
                    if desired_spine_ids.contains(&idref.as_str()) {
                        emitted_spine_ids.insert(idref);
                        write_event(&mut writer, event.into_owned())?;
                    }
                } else {
                    write_event(&mut writer, event.into_owned())?;
                }
            }
            Event::End(end) if local_name(end.name().as_ref()) == b"manifest" => {
                for item in desired {
                    if !emitted_hrefs.contains(&item.href) {
                        write_manifest_item(&mut writer, item)?;
                    }
                }
                in_manifest = false;
                write_event(&mut writer, event.into_owned())?;
            }
            Event::End(end) if local_name(end.name().as_ref()) == b"spine" => {
                for idref in &desired_spine_ids {
                    if !emitted_spine_ids.contains(*idref) {
                        let mut itemref = BytesStart::new("opf:itemref");
                        itemref.push_attribute(("idref", *idref));
                        write_event(&mut writer, Event::Empty(itemref))?;
                    }
                }
                in_spine = false;
                write_event(&mut writer, event.into_owned())?;
            }
            Event::Eof => break,
            _ => write_event(&mut writer, event.into_owned())?,
        }
        buf.clear();
    }

    if !found_spine {
        return Err(SerializeError::UnsupportedInput(
            "원본 content.hpf에 spine이 없어 안전하게 저장할 수 없어요".to_string(),
        ));
    }
    Ok(writer.into_inner())
}

fn write_manifest_item(
    writer: &mut Writer<Vec<u8>>,
    item: &ManifestItem,
) -> Result<(), SerializeError> {
    let mut event = BytesStart::new("opf:item");
    event.push_attribute(("id", item.id.as_str()));
    event.push_attribute(("href", item.href.as_str()));
    event.push_attribute(("media-type", item.media_type.as_str()));
    write_event(writer, Event::Empty(event))
}

fn write_event(writer: &mut Writer<Vec<u8>>, event: Event<'static>) -> Result<(), SerializeError> {
    writer
        .write_event(event)
        .map_err(|error| SerializeError::XmlError(format!("content.hpf 쓰기 실패: {error}")))
}

fn manifest_item(event: &BytesStart<'_>) -> ManifestItem {
    ManifestItem {
        id: attr_value(event, b"id"),
        href: attr_value(event, b"href"),
        media_type: attr_value(event, b"media-type"),
    }
}

fn attr_value(event: &BytesStart<'_>, name: &[u8]) -> String {
    event
        .attributes()
        .flatten()
        .find(|attribute| local_name(attribute.key.as_ref()) == name)
        .map(|attribute| String::from_utf8_lossy(attribute.value.as_ref()).into_owned())
        .unwrap_or_default()
}

fn local_name(name: &[u8]) -> &[u8] {
    name.rsplit(|byte| *byte == b':').next().unwrap_or(name)
}

fn is_original_dynamic_href(
    href: &str,
    original_section_hrefs: &[String],
    original_bin_data: &[HwpxBinDataBinding],
) -> bool {
    href == "Contents/header.xml"
        || original_section_hrefs.iter().any(|section| section == href)
        || original_bin_data.iter().any(|binding| binding.href == href)
}

/// content.hpf XML 생성
pub fn write_content_hpf(
    section_hrefs: &[String],
    bin_data: &[BinDataEntry],
) -> Result<Vec<u8>, SerializeError> {
    let buf = Cursor::new(Vec::new());
    let mut w = Writer::new(buf);

    write_xml_decl(&mut w)?;

    // 한컴 HWPX 2011/2016 네임스페이스 + 표준 스키마
    start_tag_attrs(
        &mut w,
        "opf:package",
        &[
            ("xmlns:ha", "http://www.hancom.co.kr/hwpml/2011/app"),
            ("xmlns:hp", "http://www.hancom.co.kr/hwpml/2011/paragraph"),
            ("xmlns:hp10", "http://www.hancom.co.kr/hwpml/2016/paragraph"),
            ("xmlns:hs", "http://www.hancom.co.kr/hwpml/2011/section"),
            ("xmlns:hc", "http://www.hancom.co.kr/hwpml/2011/core"),
            ("xmlns:hh", "http://www.hancom.co.kr/hwpml/2011/head"),
            ("xmlns:hhs", "http://www.hancom.co.kr/hwpml/2011/history"),
            ("xmlns:hm", "http://www.hancom.co.kr/hwpml/2011/master-page"),
            ("xmlns:hpf", "http://www.hancom.co.kr/schema/2011/hpf"),
            ("xmlns:dc", "http://purl.org/dc/elements/1.1/"),
            ("xmlns:opf", "http://www.idpf.org/2007/opf/"),
            (
                "xmlns:ooxmlchart",
                "http://www.hancom.co.kr/hwpml/2016/ooxmlchart",
            ),
            ("xmlns:epub", "http://www.idpf.org/2007/ops"),
            (
                "xmlns:config",
                "urn:oasis:names:tc:opendocument:xmlns:config:1.0",
            ),
            ("version", ""),
            ("unique-identifier", ""),
            ("id", ""),
        ],
    )?;

    // <opf:metadata>
    start_tag_attrs(&mut w, "opf:metadata", &[])?;
    empty_tag(&mut w, "opf:title", &[])?;
    start_tag_attrs(&mut w, "opf:language", &[])?;
    text(&mut w, "ko")?;
    end_tag(&mut w, "opf:language")?;
    start_tag_attrs(
        &mut w,
        "opf:meta",
        &[("name", "creator"), ("content", "text")],
    )?;
    text(&mut w, "rhwp")?;
    end_tag(&mut w, "opf:meta")?;
    empty_tag(
        &mut w,
        "opf:meta",
        &[("name", "CreatedDate"), ("content", "text")],
    )?;
    empty_tag(
        &mut w,
        "opf:meta",
        &[("name", "ModifiedDate"), ("content", "text")],
    )?;
    end_tag(&mut w, "opf:metadata")?;

    // <opf:manifest>
    start_tag_attrs(&mut w, "opf:manifest", &[])?;

    empty_tag(
        &mut w,
        "opf:item",
        &[
            ("id", "header"),
            ("href", "Contents/header.xml"),
            ("media-type", "application/xml"),
        ],
    )?;

    for (i, href) in section_hrefs.iter().enumerate() {
        let id = format!("section{}", i);
        empty_tag(
            &mut w,
            "opf:item",
            &[
                ("id", id.as_str()),
                ("href", href.as_str()),
                ("media-type", "application/xml"),
            ],
        )?;
    }

    // settings.xml 등록
    empty_tag(
        &mut w,
        "opf:item",
        &[
            ("id", "settings"),
            ("href", "settings.xml"),
            ("media-type", "application/xml"),
        ],
    )?;

    for entry in bin_data {
        empty_tag(
            &mut w,
            "opf:item",
            &[
                ("id", entry.id.as_str()),
                ("href", entry.href.as_str()),
                ("media-type", entry.media_type.as_str()),
            ],
        )?;
    }

    end_tag(&mut w, "opf:manifest")?;

    // <opf:spine>
    start_tag_attrs(&mut w, "opf:spine", &[])?;
    empty_tag(&mut w, "opf:itemref", &[("idref", "header")])?;
    for i in 0..section_hrefs.len() {
        let id = format!("section{}", i);
        empty_tag(&mut w, "opf:itemref", &[("idref", id.as_str())])?;
    }
    end_tag(&mut w, "opf:spine")?;

    end_tag(&mut w, "opf:package")?;

    Ok(w.into_inner().into_inner())
}

#[cfg(test)]
mod tests {
    use super::*;

    const ORIGINAL: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<opf:package xmlns:opf="http://www.idpf.org/2007/opf/" xmlns:ext="urn:test">
  <opf:metadata><opf:meta name="creator">원본 작성자</opf:meta><ext:custom value="keep"/></opf:metadata>
  <opf:manifest>
    <opf:item id="header" href="Contents/header.xml" media-type="application/xml"/>
    <opf:item id="section0" href="Contents/section0.xml" media-type="application/xml" linear="yes"/>
    <opf:item id="settings" href="settings.xml" media-type="application/xml"/>
    <opf:item id="custom" href="Custom/data.xml" media-type="application/xml" ext:flag="keep"/>
    <opf:item id="image1" href="BinData/original.png" media-type="image/png" isEmbeded="1"/>
  </opf:manifest>
  <opf:spine><opf:itemref idref="header"/><opf:itemref idref="section0"/><opf:itemref idref="custom"/></opf:spine>
</opf:package>"#;

    fn original_binding() -> HwpxBinDataBinding {
        HwpxBinDataBinding {
            storage_id: 1,
            manifest_id: "image1".to_string(),
            href: "BinData/original.png".to_string(),
            media_type: "image/png".to_string(),
        }
    }

    #[test]
    fn unchanged_content_hpf_is_byte_identical() {
        let merged = merge_content_hpf(
            ORIGINAL.as_bytes(),
            &["Contents/section0.xml".to_string()],
            &[original_binding()],
            &["Contents/section0.xml".to_string()],
            &[BinDataEntry {
                id: "image1".to_string(),
                href: "BinData/original.png".to_string(),
                media_type: "image/png".to_string(),
            }],
        )
        .unwrap();

        assert_eq!(merged, ORIGINAL.as_bytes());
    }

    #[test]
    fn relationship_changes_preserve_metadata_and_unknown_manifest_items() {
        let merged = merge_content_hpf(
            ORIGINAL.as_bytes(),
            &["Contents/section0.xml".to_string()],
            &[original_binding()],
            &[
                "Contents/section0.xml".to_string(),
                "Contents/section1.xml".to_string(),
            ],
            &[],
        )
        .unwrap();
        let xml = String::from_utf8(merged).unwrap();

        assert!(xml.contains("원본 작성자"), "{xml}");
        assert!(xml.contains(r#"<ext:custom value="keep"/>"#), "{xml}");
        assert!(xml.contains(r#"href="Custom/data.xml""#), "{xml}");
        assert!(xml.contains(r#"ext:flag="keep""#), "{xml}");
        assert!(xml.contains(r#"href="Contents/section1.xml""#), "{xml}");
        assert!(!xml.contains("BinData/original.png"), "{xml}");

        let parsed = crate::parser::hwpx::content::parse_content_hpf(&xml).unwrap();
        assert_eq!(
            parsed.section_files,
            vec![
                "Contents/section0.xml".to_string(),
                "Contents/section1.xml".to_string()
            ]
        );
        assert!(parsed.bin_data_items.is_empty());
    }
}
