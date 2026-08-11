//! HWPX(ZIP+XML) 직렬화 모듈 — `parser::hwpx`의 역방향.
//!
//! ## 단계 (#182)
//! - Stage 0 (완료): 기반 공사 — SerializeContext, IrDiff 하네스, canonical_defaults
//! - Stage 1: header.xml IR 기반 동적 생성
//! - Stage 2: section.xml 동적화 + charPrIDRef 매핑
//! - Stage 3: 표(Table)
//! - Stage 4: 그림(Picture) + BinData
//! - Stage 5: 도형·필드 + 대형 실문서 스모크

pub mod canonical_defaults;
pub mod content;
pub mod context;
pub mod field;
pub mod fixtures;
pub mod form;
pub mod header;
pub mod picture;
pub mod roundtrip;
pub mod section;
pub mod shape;
pub mod static_assets;
pub mod support;
pub mod table;
mod text_runs;
pub mod utils;
pub mod writer;

use std::collections::HashSet;

use crate::model::document::Document;

use super::SerializeError;
use content::BinDataEntry as ContentBinDataEntry;
use context::SerializeContext;
use writer::HwpxZipWriter;

/// Document IR을 HWPX(ZIP+XML) 바이트로 직렬화한다.
///
/// Stage 0 이후: 빈 문서 특수 분기를 제거하고 **항상 동적 경로**를 탄다.
/// `SerializeContext`가 1-pass 스캔으로 ID 풀을 구성하고, 각 writer가 동일 컨텍스트를
/// 참조한다. 직렬화 종료 시 `assert_all_refs_resolved()`가 미등록 참조를 단언한다.
pub fn serialize_hwpx(doc: &Document) -> Result<Vec<u8>, SerializeError> {
    use static_assets::*;

    validate_preserved_package_policy(doc)?;

    // 1-pass: ID 풀 구성
    let mut ctx = SerializeContext::collect_from_document(doc);

    let mut z = HwpxZipWriter::new();

    // 1. mimetype (반드시 최초 엔트리, STORED, extra field 없음)
    z.write_stored("mimetype", b"application/hwp+zip")?;

    let mut written_parts: HashSet<String> = HashSet::from(["mimetype".to_string()]);

    // 2. version.xml
    write_preserved_or_default(&mut z, doc, "version.xml", VERSION_XML.as_bytes())?;
    written_parts.insert("version.xml".to_string());

    // 3. Contents/header.xml — Stage 1 동적 생성 (IR 기반)
    let header_xml = header::write_header(doc, &ctx)?;
    z.write_deflated("Contents/header.xml", &header_xml)?;
    written_parts.insert("Contents/header.xml".to_string());

    // 4. Contents/section{N}.xml — 실제 섹션만큼, 없으면 0개
    let section_hrefs = preserved_section_hrefs(doc).unwrap_or_else(|| {
        (0..doc.sections.len())
            .map(|i| format!("Contents/section{}.xml", i))
            .collect()
    });
    for (i, sec) in doc.sections.iter().enumerate() {
        let xml = section::write_section(sec, doc, i, &mut ctx)?;
        z.write_deflated(&section_hrefs[i], &xml)?;
        written_parts.insert(section_hrefs[i].clone());
    }

    // 5. Preview/PrvText.txt + Preview/PrvImage.png
    write_preserved_or_default(&mut z, doc, "Preview/PrvText.txt", PRV_TEXT)?;
    written_parts.insert("Preview/PrvText.txt".to_string());
    if doc.hwpx_package.is_none()
        || preserved_part(doc, "Preview/PrvImage.png").is_some()
    {
        write_preserved_or_default(&mut z, doc, "Preview/PrvImage.png", PRV_IMAGE_PNG)?;
        written_parts.insert("Preview/PrvImage.png".to_string());
    }

    // 6. settings.xml
    write_preserved_or_default(&mut z, doc, "settings.xml", SETTINGS_XML.as_bytes())?;
    written_parts.insert("settings.xml".to_string());

    // 7. META-INF/container.rdf
    write_preserved_or_default(
        &mut z,
        doc,
        "META-INF/container.rdf",
        META_INF_CONTAINER_RDF.as_bytes(),
    )?;
    written_parts.insert("META-INF/container.rdf".to_string());

    // 8. BinData ZIP 엔트리 (Stage 4)
    //    `ctx.bin_data_map` 의 엔트리 순서대로 실제 바이너리를 ZIP에 추가.
    //    3-way 단언(binaryItemIDRef ↔ manifest ↔ ZIP entry) 의 1차 출력 지점.
    let bin_entries = ctx.bin_data_entries();
    let mut zip_bin_entries: HashSet<String> = HashSet::new();
    for entry in &bin_entries {
        let data = doc
            .bin_data_content
            .iter()
            .find(|b| b.id == entry.bin_data_id)
            .ok_or_else(|| {
                SerializeError::XmlError(format!(
                    "BinDataContent 누락: bin_data_id={}",
                    entry.bin_data_id
                ))
            })?;
        z.write_deflated(&entry.href, &data.data)?;
        zip_bin_entries.insert(entry.href.clone());
        written_parts.insert(entry.href.clone());
    }

    // 9. Contents/content.hpf — 항상 동적 경로 + BinData 매니페스트 엔트리
    let content_bin_entries: Vec<ContentBinDataEntry> = bin_entries
        .iter()
        .map(|e| ContentBinDataEntry {
            id: e.manifest_id.clone(),
            href: e.href.clone(),
            media_type: e.media_type.clone(),
        })
        .collect();
    let content_hpf = if let Some(package) = &doc.hwpx_package {
        if let Some(original) = package.content_hpf.as_deref() {
            content::merge_content_hpf(
                original,
                &package.section_hrefs,
                &package.bin_data_bindings,
                &section_hrefs,
                &content_bin_entries,
            )?
        } else {
            content::write_content_hpf(&section_hrefs, &content_bin_entries)?
        }
    } else {
        content::write_content_hpf(&section_hrefs, &content_bin_entries)?
    };
    z.write_deflated("Contents/content.hpf", &content_hpf)?;
    written_parts.insert("Contents/content.hpf".to_string());

    // 10. META-INF/container.xml
    write_preserved_or_default(
        &mut z,
        doc,
        "META-INF/container.xml",
        META_INF_CONTAINER_XML.as_bytes(),
    )?;
    written_parts.insert("META-INF/container.xml".to_string());

    // 11. META-INF/manifest.xml
    write_preserved_or_default(
        &mut z,
        doc,
        "META-INF/manifest.xml",
        META_INF_MANIFEST_XML.as_bytes(),
    )?;
    written_parts.insert("META-INF/manifest.xml".to_string());

    // 알려지지 않은 확장 part와 메타데이터는 원본 경로와 bytes를 유지한다.
    if let Some(package) = &doc.hwpx_package {
        for (name, data) in &package.preserved_parts {
            if written_parts.contains(name) {
                continue;
            }
            if !is_safe_package_part_name(name) {
                return Err(SerializeError::ZipError(format!(
                    "안전하지 않은 HWPX 패키지 경로: {}",
                    name
                )));
            }
            z.write_deflated(name, data)?;
            written_parts.insert(name.clone());
        }
    }

    // 참조 정합성 단언 (Stage 1+)
    ctx.assert_all_refs_resolved()?;

    // 3-way BinData 단언 (Stage 4):
    //   - ctx.bin_data_map 의 manifest_id/href 집합
    //   - content.hpf opf:item (위에서 content_bin_entries 로 생성됨, 집합 동일)
    //   - ZIP entry (위에서 zip_bin_entries 로 기록됨)
    // 세 집합이 동일해야 한컴이 바인딩 오류 없이 그림을 표시함.
    assert_bin_data_3way(&bin_entries, &zip_bin_entries)?;

    z.finish()
}

/// 저장 바이트를 다시 읽어 현재 문서와 의미·보존 패키지가 같은지 확인한 뒤 반환한다.
/// 저장기가 표현하지 못하는 요소가 하나라도 있으면 불완전한 파일을 내보내지 않는다.
pub fn serialize_hwpx_verified(doc: &Document) -> Result<Vec<u8>, SerializeError> {
    let bytes = serialize_hwpx(doc)?;
    let reparsed = crate::parser::hwpx::parse_hwpx(&bytes).map_err(|error| {
        SerializeError::UnsupportedInput(format!(
            "저장 결과를 다시 확인할 수 없어 파일을 만들지 않았어요: {error}"
        ))
    })?;

    let mut differences = roundtrip::diff_documents(doc, &reparsed).differences;
    differences.extend(roundtrip::diff_preserved_package(doc, &reparsed).differences);
    if differences.is_empty() {
        return Ok(bytes);
    }

    let examples = differences
        .iter()
        .take(8)
        .map(|difference| difference.path.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    Err(SerializeError::UnsupportedInput(format!(
        "저장하면 문서 요소 {}개가 달라질 수 있어 저장하지 않았어요. 확인 위치: {}",
        differences.len(),
        examples
    )))
}

fn validate_preserved_package_policy(doc: &Document) -> Result<(), SerializeError> {
    let Some(package) = &doc.hwpx_package else {
        return Ok(());
    };

    let protected_parts = package
        .preserved_parts
        .iter()
        .map(|(name, _)| name)
        .filter(|name| {
            let lower = name.to_ascii_lowercase();
            (lower.starts_with("meta-inf/") || lower.starts_with("_xmlsignatures/"))
                && (lower.contains("signature")
                    || lower.contains("encryption")
                    || lower.contains("rights")
                    || lower.contains("drm")
                    || lower.ends_with(".p7s"))
        })
        .cloned()
        .collect::<Vec<_>>();

    if protected_parts.is_empty() {
        return Ok(());
    }

    Err(SerializeError::UnsupportedInput(format!(
        "전자서명·암호화·권한 메타데이터가 있는 HWPX는 편집 저장 시 유효성을 보장할 수 없습니다: {}",
        protected_parts.join(", ")
    )))
}

fn preserved_part<'a>(doc: &'a Document, name: &str) -> Option<&'a [u8]> {
    doc.hwpx_package
        .as_ref()?
        .preserved_parts
        .iter()
        .find_map(|(part_name, data)| (part_name == name).then_some(data.as_slice()))
}

fn write_preserved_or_default(
    writer: &mut HwpxZipWriter,
    doc: &Document,
    name: &str,
    default: &[u8],
) -> Result<(), SerializeError> {
    writer.write_deflated(name, preserved_part(doc, name).unwrap_or(default))
}

fn preserved_section_hrefs(doc: &Document) -> Option<Vec<String>> {
    let hrefs = &doc.hwpx_package.as_ref()?.section_hrefs;
    if hrefs.len() != doc.sections.len()
        || hrefs.iter().any(|href| !is_safe_package_part_name(href))
        || hrefs.iter().collect::<HashSet<_>>().len() != hrefs.len()
    {
        return None;
    }
    Some(hrefs.clone())
}

fn is_safe_package_part_name(name: &str) -> bool {
    !name.is_empty()
        && !name.starts_with('/')
        && !name.starts_with('\\')
        && name
            .split(['/', '\\'])
            .all(|component| !component.is_empty() && component != "." && component != "..")
}

/// 3-way BinData 동기화 단언: `ctx.bin_data_entries()`, content.hpf manifest,
/// ZIP entry 의 href 집합이 모두 일치하는지 확인.
fn assert_bin_data_3way(
    bin_entries: &[context::BinDataEntry],
    zip_entries: &HashSet<String>,
) -> Result<(), SerializeError> {
    let ctx_hrefs: HashSet<String> = bin_entries.iter().map(|e| e.href.clone()).collect();
    if ctx_hrefs != *zip_entries {
        let missing_zip: Vec<_> = ctx_hrefs.difference(zip_entries).cloned().collect();
        let orphan_zip: Vec<_> = zip_entries.difference(&ctx_hrefs).cloned().collect();
        return Err(SerializeError::XmlError(format!(
            "3-way BinData 불일치: ctx(href) vs zip_entries — ctx에만 있음: {:?}, zip에만 있음: {:?}",
            missing_zip, orphan_zip
        )));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::bin_data::BinDataContent;
    use crate::model::control::Control;
    use crate::model::document::{HwpxBinDataBinding, HwpxPackageState, Section};
    use crate::model::paragraph::Paragraph;
    use crate::parser::hwpx::parse_hwpx;
    use std::io::Read;

    #[test]
    fn verified_export_accepts_lossless_reference_document() {
        let source = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let document = parse_hwpx(source).expect("parse reference HWPX");

        let saved = serialize_hwpx_verified(&document).expect("verified HWPX export");
        parse_hwpx(&saved).expect("reopen verified HWPX export");
    }

    #[test]
    fn verified_export_repairs_legacy_raw_para_margin_namespaces() {
        let source = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let mut document = parse_hwpx(source).expect("parse reference HWPX");
        let mut replacements = 0usize;
        for para_shape in &mut document.doc_info.para_shapes {
            let Some(raw) = para_shape.raw_hwpx_xml.as_mut() else {
                continue;
            };
            for name in ["intent", "left", "right", "prev", "next"] {
                let canonical = format!("<hc:{name} ");
                let legacy = format!("<hh:{name} ");
                if raw.contains(&canonical) {
                    *raw = raw.replace(&canonical, &legacy);
                    replacements += 1;
                }
            }
        }
        assert!(
            replacements > 0,
            "fixture must contain para margin children"
        );

        let saved = serialize_hwpx_verified(&document).expect("verified legacy HWPX export");
        let header_xml = {
            let cursor = std::io::Cursor::new(&saved);
            let mut archive = zip::ZipArchive::new(cursor).expect("zip");
            let mut header = archive.by_name("Contents/header.xml").expect("header");
            let mut xml = String::new();
            header.read_to_string(&mut xml).expect("read header");
            xml
        };

        for name in ["intent", "left", "right", "prev", "next"] {
            assert!(!header_xml.contains(&format!("<hh:{name} ")));
        }
        parse_hwpx(&saved).expect("reopen repaired HWPX export");
    }

    #[test]
    fn verified_export_fails_closed_for_unserializable_picture() {
        let mut document = Document::default();
        document.sections.push(Section {
            paragraphs: vec![Paragraph {
                char_count: 9,
                controls: vec![Control::Picture(Box::default())],
                ..Default::default()
            }],
            ..Default::default()
        });

        let error = serialize_hwpx_verified(&document).unwrap_err();
        assert!(
            error
                .to_string()
                .contains("원본 HWPX XML이 없는 신규/변환 Picture"),
            "{error}"
        );
    }

    #[test]
    fn serialize_preserves_original_package_paths_bindings_and_opaque_parts() {
        let mut doc = Document::default();
        doc.sections.push(Section::default());
        doc.bin_data_content.push(BinDataContent {
            id: 7,
            data: b"original-image".to_vec(),
            extension: "png".to_string(),
        });
        doc.hwpx_package = Some(HwpxPackageState {
            content_hpf: Some(
                br#"<?xml version="1.0" encoding="UTF-8"?><opf:package xmlns:opf="http://www.idpf.org/2007/opf/"><opf:metadata><opf:meta name="creator">original creator</opf:meta></opf:metadata><opf:manifest><opf:item id="header" href="Contents/header.xml" media-type="application/xml"/><opf:item id="custom-section" href="Contents/custom-section.xml" media-type="application/xml"/><opf:item id="original-image-id" href="BinData/original-name.png" media-type="image/png"/></opf:manifest><opf:spine><opf:itemref idref="header"/><opf:itemref idref="custom-section"/></opf:spine></opf:package>"#.to_vec(),
            ),
            section_hrefs: vec!["Contents/custom-section.xml".to_string()],
            bin_data_bindings: vec![HwpxBinDataBinding {
                storage_id: 7,
                manifest_id: "original-image-id".to_string(),
                href: "BinData/original-name.png".to_string(),
                media_type: "image/png".to_string(),
            }],
            preserved_parts: vec![
                ("Preview/PrvText.txt".to_string(), b"original preview".to_vec()),
                ("Custom/opaque.bin".to_string(), b"opaque payload".to_vec()),
            ],
            ..Default::default()
        });

        let bytes = serialize_hwpx(&doc).expect("serialize package-preserving HWPX");
        let mut archive = zip::ZipArchive::new(std::io::Cursor::new(bytes)).expect("zip");

        assert!(archive.by_name("Contents/custom-section.xml").is_ok());
        assert!(archive.by_name("Contents/section0.xml").is_err());
        let mut content = String::new();
        archive
            .by_name("Contents/content.hpf")
            .expect("content.hpf")
            .read_to_string(&mut content)
            .expect("read content.hpf");
        assert!(content.contains(r#"id="original-image-id""#), "{content}");
        assert!(
            content.contains(r#"href="BinData/original-name.png""#),
            "{content}"
        );
        assert!(content.contains("original creator"), "{content}");
        assert!(!content.contains("BinData/image1.png"), "{content}");

        let mut image = Vec::new();
        archive
            .by_name("BinData/original-name.png")
            .expect("original BinData path")
            .read_to_end(&mut image)
            .expect("read BinData");
        assert_eq!(image, b"original-image");

        let mut preview = Vec::new();
        archive
            .by_name("Preview/PrvText.txt")
            .expect("preserved preview")
            .read_to_end(&mut preview)
            .expect("read preview");
        assert_eq!(preview, b"original preview");

        let mut opaque = Vec::new();
        archive
            .by_name("Custom/opaque.bin")
            .expect("opaque part")
            .read_to_end(&mut opaque)
            .expect("read opaque part");
        assert_eq!(opaque, b"opaque payload");
    }

    #[test]
    fn serialize_blocks_security_metadata_that_would_be_invalidated_by_editing() {
        let mut doc = Document::default();
        doc.hwpx_package = Some(HwpxPackageState {
            preserved_parts: vec![(
                "META-INF/signatures/document-signature.xml".to_string(),
                b"signed".to_vec(),
            )],
            ..Default::default()
        });

        let error = serialize_hwpx(&doc).expect_err("signed HWPX must fail closed");
        let message = error.to_string();
        assert!(message.contains("전자서명"), "{message}");
        assert!(message.contains("document-signature.xml"), "{message}");
    }

    #[test]
    fn serialize_empty_doc_parses_back() {
        let doc = Document::default();
        let bytes = serialize_hwpx(&doc).expect("serialize empty");
        let parsed = parse_hwpx(&bytes).expect("parse back");
        assert_eq!(parsed.sections.len(), 0);
        assert!(parsed.bin_data_content.is_empty());
    }

    #[test]
    fn serialize_with_one_section_parses_back() {
        let mut doc = Document::default();
        doc.sections
            .push(crate::model::document::Section::default());
        let bytes = serialize_hwpx(&doc).expect("serialize one-section");
        let parsed = parse_hwpx(&bytes).expect("parse back");
        assert_eq!(parsed.sections.len(), 1);
    }

    #[test]
    fn serialize_split_alignment_as_hwpx_justify() {
        use crate::model::style::{Alignment, ParaShape};

        let mut doc = Document::default();
        doc.doc_info.para_shapes.push(ParaShape {
            alignment: Alignment::Split,
            ..Default::default()
        });

        let bytes = serialize_hwpx(&doc).expect("serialize");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut header = archive.by_name("Contents/header.xml").expect("header");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut header, &mut xml).expect("read");

        assert!(
            xml.contains(r#"<hh:align horizontal="JUSTIFY" vertical="BASELINE"/>"#),
            "split alignment must be exported as HWPX justify: {}",
            xml
        );
        assert!(
            !xml.contains("DISTRIBUTE_SPACE"),
            "downloaded HWPX must not expose split-only alignment: {}",
            xml
        );
    }

    #[test]
    fn serialize_preserves_section_page_def_and_para_margin_children() {
        use crate::model::page::PageDef;
        use crate::model::paragraph::Paragraph;
        use crate::model::style::{LineSpacingType, ParaShape};

        let mut doc = Document::default();
        doc.doc_info.para_shapes.push(ParaShape {
            margin_left: 1000,
            margin_right: 500,
            indent: -3000,
            spacing_before: 2400,
            spacing_after: 800,
            line_spacing: 140,
            line_spacing_type: LineSpacingType::Percent,
            ..Default::default()
        });

        let mut section = crate::model::document::Section::default();
        section.section_def.page_def = PageDef {
            width: 59528,
            height: 84186,
            margin_left: 5669,
            margin_right: 5669,
            margin_top: 2834,
            margin_bottom: 2834,
            margin_header: 2834,
            margin_footer: 2834,
            ..Default::default()
        };
        section.paragraphs.push(Paragraph {
            text: "□ 시연회 개요".to_string(),
            para_shape_id: 0,
            ..Default::default()
        });
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize");
        let header_xml = {
            let cursor = std::io::Cursor::new(&bytes);
            let mut archive = zip::ZipArchive::new(cursor).expect("zip");
            let mut header = archive.by_name("Contents/header.xml").expect("header");
            let mut xml = String::new();
            std::io::Read::read_to_string(&mut header, &mut xml).expect("read header");
            xml
        };
        assert!(header_xml.contains(
            r#"<hh:margin><hc:intent unit="HWPUNIT" value="-3000"/><hc:left unit="HWPUNIT" value="1000"/><hc:right unit="HWPUNIT" value="500"/><hc:prev unit="HWPUNIT" value="2400"/><hc:next unit="HWPUNIT" value="800"/></hh:margin>"#
        ));
        assert!(!header_xml.contains("<hh:intent"));
        assert!(!header_xml.contains("<hh:left"));
        assert!(!header_xml.contains("<hh:right"));
        assert!(!header_xml.contains("<hh:prev"));
        assert!(!header_xml.contains("<hh:next"));
        let auto_spacing_offset = header_xml.find("<hh:autoSpacing").expect("autoSpacing");
        let margin_offset = header_xml.find("<hh:margin>").expect("margin");
        let line_spacing_offset = header_xml.find("<hh:lineSpacing").expect("lineSpacing");
        let border_offset = header_xml.find("<hh:border ").expect("paragraph border");
        assert!(auto_spacing_offset < margin_offset);
        assert!(margin_offset < line_spacing_offset);
        assert!(line_spacing_offset < border_offset);

        let parsed = parse_hwpx(&bytes).expect("parse back");
        let page_def = &parsed.sections[0].section_def.page_def;
        assert_eq!(page_def.margin_left, 5669);
        assert_eq!(page_def.margin_right, 5669);
        assert_eq!(page_def.margin_top, 2834);
        assert_eq!(page_def.margin_bottom, 2834);
        assert_eq!(page_def.margin_header, 2834);
        assert_eq!(page_def.margin_footer, 2834);

        let para_shape = &parsed.doc_info.para_shapes[0];
        assert_eq!(para_shape.margin_left, 1000);
        assert_eq!(para_shape.margin_right, 500);
        assert_eq!(para_shape.indent, -3000);
        assert_eq!(para_shape.spacing_before, 2400);
        assert_eq!(para_shape.spacing_after, 800);
    }

    #[test]
    fn serialize_text_paragraph_roundtrip() {
        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "안녕 Hello 123".to_string();
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize text");
        // 직렬화된 XML에 텍스트가 그대로 들어갔는지 ZIP에서 추출해 확인
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("valid zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");
        assert!(
            xml.contains("<hp:t>안녕 Hello 123</hp:t>"),
            "text not injected into section0.xml"
        );

        // 라운드트립도 확인
        drop(sec0);
        let parsed = parse_hwpx(&bytes).expect("parse back");
        assert_eq!(parsed.sections.len(), 1);
        let p0 = &parsed.sections[0].paragraphs[0];
        assert!(
            p0.text.contains("안녕 Hello 123"),
            "text roundtrip failed: {:?}",
            p0.text
        );
    }

    #[test]
    fn squeeze_policy_and_reflow_survive_full_hwpx_save_reopen() {
        use crate::model::paragraph::{CharShapeRef, LineSeg};
        use crate::model::style::CharShape;
        use crate::renderer::composer::reflow_line_segs;
        use crate::renderer::style_resolver::resolve_styles;

        let mut document = parse_hwpx(include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx"))
            .expect("parse reference HWPX");
        document.doc_info.para_shapes[0].hwpx_line_wrap = Some("SQUEEZE".to_string());
        document.doc_info.para_shapes[0].raw_hwpx_xml = None;
        document.doc_info.char_shapes[0] = CharShape {
            base_size: 3000,
            ratios: [100; 7],
            relative_sizes: [100; 7],
            raw_hwpx_xml: None,
            ..document.doc_info.char_shapes[0].clone()
        };
        document.sections[0].section_def.page_def.width = 42520;
        document.sections[0].section_def.page_def.margin_left = 0;
        document.sections[0].section_def.page_def.margin_right = 0;
        document.sections[0].paragraphs = vec![Paragraph {
            text: "AAAAAAAAAAAAAAAAAAAA.".to_string(),
            para_shape_id: 0,
            char_shapes: vec![CharShapeRef {
                start_pos: 0,
                char_shape_id: 0,
            }],
            line_segs: vec![LineSeg::default()],
            ..Default::default()
        }];

        let width_px = crate::renderer::hwpunit_to_px(42520, 96.0);
        let styles = resolve_styles(&document.doc_info, 96.0);
        reflow_line_segs(
            &mut document.sections[0].paragraphs[0],
            width_px,
            &styles,
            96.0,
        )
        .expect("reflow SQUEEZE before save");
        let expected_lines = document.sections[0].paragraphs[0].line_segs.clone();
        assert_eq!(expected_lines.len(), 1);
        assert_eq!(expected_lines[0].squeeze_start_utf16, Some(20));
        assert_eq!(expected_lines[0].squeeze_end_utf16, Some(21));

        let saved = serialize_hwpx(&document).expect("save SQUEEZE HWPX");
        let mut reopened = parse_hwpx(&saved).expect("reopen SQUEEZE HWPX");
        assert_eq!(
            reopened.doc_info.para_shapes[0].hwpx_line_wrap.as_deref(),
            Some("SQUEEZE")
        );
        let saved_lines = &reopened.sections[0].paragraphs[0].line_segs;
        assert_eq!(saved_lines.len(), expected_lines.len());
        assert_eq!(saved_lines[0].text_start, expected_lines[0].text_start);
        assert_eq!(
            saved_lines[0].segment_width,
            expected_lines[0].segment_width
        );

        reopened.sections[0].paragraphs[0].line_segs = vec![LineSeg::default()];
        let reopened_styles = resolve_styles(&reopened.doc_info, 96.0);
        reflow_line_segs(
            &mut reopened.sections[0].paragraphs[0],
            width_px,
            &reopened_styles,
            96.0,
        )
        .expect("reflow SQUEEZE after reopen");
        assert_eq!(reopened.sections[0].paragraphs[0].line_segs, expected_lines);
    }

    #[test]
    fn fixed_width_space_roundtrip_uses_hwpx_element() {
        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "A \u{2007}B".to_string();
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize fixed-width space");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("valid zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");

        assert!(
            xml.contains("<hp:t>A <hp:fwSpace/>B</hp:t>"),
            "fixed-width space must use hp:fwSpace while ASCII space stays text: {xml}"
        );
        assert!(!xml.contains('\u{2007}'));

        drop(sec0);
        let parsed = parse_hwpx(&bytes).expect("parse serialized HWPX");
        assert_eq!(parsed.sections[0].paragraphs[0].text, "A \u{2007}B");
    }

    #[test]
    fn tab_and_linebreak_emitted_inline() {
        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "A\tB\nC".to_string();
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");
        // Stage 2.3 (ref_mixed 기반): 혼합 콘텐츠 + tab 속성 포함
        assert!(
            xml.contains(
                r#"<hp:t>A<hp:tab width="4000" leader="0" type="1"/>B<hp:lineBreak/>C</hp:t>"#
            ),
            "mixed content not rendered: {}",
            xml
        );
    }

    #[test]
    fn equation_control_roundtrip_preserves_script() {
        use crate::model::control::{Control, Equation};
        use crate::model::shape::{
            CommonObjAttr, HorzAlign, HorzRelTo, TextWrap, VertAlign, VertRelTo,
        };
        use crate::model::Padding;

        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "AB".to_string();
        para.char_offsets = vec![0, 9];
        para.char_count = 11;
        para.controls.push(Control::Equation(Box::new(Equation {
            common: CommonObjAttr {
                instance_id: 7,
                z_order: 3,
                width: 2400,
                height: 1200,
                vertical_offset: 80,
                horizontal_offset: 160,
                margin: Padding {
                    left: 10,
                    right: 20,
                    top: 30,
                    bottom: 40,
                },
                treat_as_char: true,
                text_wrap: TextWrap::TopAndBottom,
                vert_rel_to: VertRelTo::Para,
                horz_rel_to: HorzRelTo::Para,
                vert_align: VertAlign::Bottom,
                horz_align: HorzAlign::Center,
                ..Default::default()
            },
            script: "x < y & z".to_string(),
            font_size: 1000,
            color: 0x000000FF,
            baseline: 120,
            font_name: "HYhwpEQ".to_string(),
            version_info: "Equation Version 60".to_string(),
            raw_ctrl_data: Vec::new(),
        })));
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize equation");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");
        assert!(
            xml.contains("<hp:equation "),
            "equation XML missing: {}",
            xml
        );
        assert!(
            xml.contains("<hp:script>x &lt; y &amp; z</hp:script>"),
            "script XML missing: {}",
            xml
        );
        drop(sec0);

        let parsed = parse_hwpx(&bytes).expect("parse back");
        let parsed_para = &parsed.sections[0].paragraphs[0];
        assert_eq!(parsed_para.text, "AB");
        let parsed_eq = parsed_para.controls.iter().find_map(|ctrl| match ctrl {
            Control::Equation(eq) => Some(eq),
            _ => None,
        });
        match parsed_eq {
            Some(eq) => {
                assert_eq!(eq.script, "x < y & z");
                assert_eq!(eq.font_size, 1000);
                assert_eq!(eq.color, 0x000000FF);
                assert_eq!(eq.baseline, 120);
                assert_eq!(eq.font_name, "HYhwpEQ");
                assert_eq!(eq.version_info, "Equation Version 60");
                assert!(eq.common.treat_as_char);
                assert_eq!(eq.common.width, 2400);
                assert_eq!(eq.common.height, 1200);
                assert_eq!(eq.common.instance_id, 7);
                assert_eq!(eq.common.z_order, 3);
                assert_eq!(eq.common.vertical_offset, 80);
                assert_eq!(eq.common.horizontal_offset, 160);
                assert_eq!(eq.common.margin.left, 10);
                assert_eq!(eq.common.margin.right, 20);
                assert_eq!(eq.common.margin.top, 30);
                assert_eq!(eq.common.margin.bottom, 40);
                assert_eq!(eq.common.text_wrap, TextWrap::TopAndBottom);
                assert_eq!(eq.common.vert_rel_to, VertRelTo::Para);
                assert_eq!(eq.common.horz_rel_to, HorzRelTo::Para);
                assert_eq!(eq.common.vert_align, VertAlign::Bottom);
                assert_eq!(eq.common.horz_align, HorzAlign::Center);
            }
            None => panic!("expected equation control, got {:?}", parsed_para.controls),
        }
    }

    #[test]
    fn equation_control_between_text_runs_roundtrips_position() {
        use crate::model::control::{Control, Equation};
        use crate::model::page::ColumnDef;
        use crate::model::shape::CommonObjAttr;
        use crate::model::table::Table;

        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "ACB".to_string();
        // 세 인라인 컨트롤 중 하나는 A-C 사이, 둘은 C-B 사이의 저장 슬롯을 쓴다.
        para.char_offsets = vec![0, 9, 26];
        para.char_count = 28;
        para.controls.push(Control::ColumnDef(ColumnDef::default()));
        para.controls
            .push(Control::Table(Box::new(Table::default())));
        para.controls.push(Control::Equation(Box::new(Equation {
            common: CommonObjAttr {
                width: 1000,
                height: 1000,
                treat_as_char: true,
                ..Default::default()
            },
            script: "a+b".to_string(),
            font_size: 1000,
            ..Default::default()
        })));
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize equation");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");

        let a_pos = xml.find("<hp:t>A</hp:t>").expect("A text run");
        let c_pos = xml.find("<hp:t>C</hp:t>").expect("C text run");
        let eq_pos = xml.find("<hp:equation ").expect("equation");
        let b_pos = xml.find("<hp:t>B</hp:t>").expect("B text run");
        assert!(
            a_pos < c_pos && c_pos < eq_pos && eq_pos < b_pos,
            "equation must stay after non-equation inline slots: {}",
            xml
        );
    }

    #[test]
    fn equation_control_rejects_ambiguous_unmapped_control_gap() {
        use crate::model::control::{Control, Equation};
        use crate::model::shape::CommonObjAttr;

        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "ACB".to_string();
        para.char_offsets = vec![0, 9, 18];
        para.char_count = 20;
        para.controls.push(Control::Equation(Box::new(Equation {
            common: CommonObjAttr {
                width: 1000,
                height: 1000,
                treat_as_char: true,
                ..Default::default()
            },
            script: "a+b".to_string(),
            font_size: 1000,
            ..Default::default()
        })));
        section.paragraphs.push(para);
        doc.sections.push(section);

        let err = serialize_hwpx(&doc).expect_err("ambiguous control gap must be rejected");
        assert!(
            err.to_string()
                .contains("paragraph storage exposes 2 inline control slots for 1 controls"),
            "unexpected error: {}",
            err
        );
    }

    /// 한컴 편집기가 만든 hwp 샘플(`samples/equation-lim.hwp`)의 수식 IR이
    /// HWPX 직렬화 → 재파싱 사이클에서 의미를 잃지 않는지 검증한다.
    ///
    /// 자체 IR 생성 패턴(Document::default + 수동 push)을 회피하고,
    /// 한컴 origin 데이터에서 추출한 Equation을 입력으로 사용한다.
    #[test]
    fn equation_roundtrip_from_hancom_origin_hwp_sample() {
        use crate::model::control::{Control, Equation};
        use crate::parser::parse_hwp;

        let bytes = std::fs::read("samples/equation-lim.hwp")
            .expect("samples/equation-lim.hwp must be readable");
        let original = parse_hwp(&bytes).expect("parse hancom origin hwp");

        let collect_equations = |doc: &Document| -> Vec<Equation> {
            doc.sections
                .iter()
                .flat_map(|s| s.paragraphs.iter())
                .flat_map(|p| p.controls.iter())
                .filter_map(|c| match c {
                    Control::Equation(eq) => Some((**eq).clone()),
                    _ => None,
                })
                .collect()
        };

        let original_eqs = collect_equations(&original);
        assert!(
            !original_eqs.is_empty(),
            "한컴 origin 샘플에 수식이 존재해야 회귀 비교가 의미있음"
        );

        let hwpx_bytes = serialize_hwpx(&original).expect("serialize to hwpx");
        let reparsed = parse_hwpx(&hwpx_bytes).expect("parse hwpx back");
        let reparsed_eqs = collect_equations(&reparsed);

        assert_eq!(
            reparsed_eqs.len(),
            original_eqs.len(),
            "수식 컨트롤 개수가 hwpx 라운드트립에서 유지되어야 함"
        );

        for (i, (orig, rep)) in original_eqs.iter().zip(reparsed_eqs.iter()).enumerate() {
            assert_eq!(
                rep.script, orig.script,
                "[#{}] script must roundtrip through hwpx",
                i
            );
            assert_eq!(
                rep.font_size, orig.font_size,
                "[#{}] font_size must roundtrip",
                i
            );
            assert_eq!(
                rep.baseline, orig.baseline,
                "[#{}] baseline must roundtrip",
                i
            );
            assert_eq!(
                rep.font_name, orig.font_name,
                "[#{}] font_name must roundtrip",
                i
            );
            assert_eq!(rep.color, orig.color, "[#{}] color must roundtrip", i);
            assert_eq!(
                rep.common.width, orig.common.width,
                "[#{}] common.width must roundtrip",
                i
            );
            assert_eq!(
                rep.common.height, orig.common.height,
                "[#{}] common.height must roundtrip",
                i
            );
            assert_eq!(
                rep.common.treat_as_char, orig.common.treat_as_char,
                "[#{}] common.treat_as_char must roundtrip",
                i
            );
        }
    }

    #[test]
    fn linesegs_emitted_per_linebreak() {
        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "A\nB\nC".to_string();
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");

        // 3줄(소프트) → lineseg 3개, textpos=0/2/4, vertpos=0/1600/3200
        let count = xml.matches("<hp:lineseg ").count();
        assert_eq!(count, 3, "expected 3 linesegs, got {}: {}", count, xml);
        assert!(xml.contains(r#"textpos="0" vertpos="0""#));
        assert!(xml.contains(r#"textpos="2" vertpos="1600""#));
        assert!(xml.contains(r#"textpos="4" vertpos="3200""#));
    }

    #[test]
    fn multi_paragraph_emits_multiple_hp_p() {
        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        for t in ["첫째 줄", "둘째", "끝"] {
            let mut p = crate::model::paragraph::Paragraph::default();
            p.text = t.to_string();
            section.paragraphs.push(p);
        }
        doc.sections.push(section);
        let bytes = serialize_hwpx(&doc).expect("serialize");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");
        let p_count = xml.matches("<hp:p ").count();
        assert_eq!(p_count, 3, "expected 3 <hp:p>, got {}", p_count);
        assert!(xml.contains("<hp:t>첫째 줄</hp:t>"));
        assert!(xml.contains("<hp:t>둘째</hp:t>"));
        assert!(xml.contains("<hp:t>끝</hp:t>"));
    }

    #[test]
    fn xml_escape_applied_to_section_text() {
        let mut doc = Document::default();
        let mut section = crate::model::document::Section::default();
        let mut para = crate::model::paragraph::Paragraph::default();
        para.text = "a & b < c".to_string();
        section.paragraphs.push(para);
        doc.sections.push(section);

        let bytes = serialize_hwpx(&doc).expect("serialize");
        let cursor = std::io::Cursor::new(&bytes);
        let mut archive = zip::ZipArchive::new(cursor).expect("zip");
        let mut sec0 = archive.by_name("Contents/section0.xml").expect("section0");
        let mut xml = String::new();
        std::io::Read::read_to_string(&mut sec0, &mut xml).expect("read");
        assert!(xml.contains("a &amp; b &lt; c"), "escape missing: {}", xml);
    }

    #[test]
    fn mimetype_is_first_entry() {
        let doc = Document::default();
        let bytes = serialize_hwpx(&doc).expect("serialize");
        assert_eq!(&bytes[0..4], b"PK\x03\x04", "ZIP signature");
        let name_len = u16::from_le_bytes([bytes[26], bytes[27]]) as usize;
        let name = &bytes[30..30 + name_len];
        assert_eq!(name, b"mimetype");
    }

    #[test]
    fn mimetype_stored_not_deflated() {
        let doc = Document::default();
        let bytes = serialize_hwpx(&doc).expect("serialize");
        let method = u16::from_le_bytes([bytes[8], bytes[9]]);
        assert_eq!(method, 0, "mimetype must be STORED (method=0)");
    }

    #[test]
    fn hancom_required_files_present() {
        let mut doc = Document::default();
        doc.sections
            .push(crate::model::document::Section::default());
        let bytes = serialize_hwpx(&doc).expect("serialize");
        // ZIP 파일 목록에 한컴 필수 11개가 모두 있는지 확인
        let cursor = std::io::Cursor::new(&bytes);
        let archive = zip::ZipArchive::new(cursor).expect("valid zip");
        let names: Vec<String> = archive.file_names().map(String::from).collect();
        let required = [
            "mimetype",
            "version.xml",
            "Contents/header.xml",
            "Contents/section0.xml",
            "Contents/content.hpf",
            "Preview/PrvText.txt",
            "Preview/PrvImage.png",
            "settings.xml",
            "META-INF/container.xml",
            "META-INF/container.rdf",
            "META-INF/manifest.xml",
        ];
        for r in &required {
            assert!(names.iter().any(|n| n == r), "missing required file: {}", r);
        }
    }

    #[test]
    fn solid_cell_fill_survives_full_hwpx_save_roundtrip() {
        use crate::model::style::FillType;

        let original = parse_hwpx(include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx"))
            .expect("parse ref_empty");
        let fill_index = original
            .doc_info
            .border_fills
            .iter()
            .position(|border_fill| border_fill.fill.fill_type == FillType::Solid)
            .expect("solid border fill");
        let expected = &original.doc_info.border_fills[fill_index].fill;

        let bytes = serialize_hwpx(&original).expect("save HWPX");
        let saved = parse_hwpx(&bytes).expect("parse saved HWPX");
        let actual = &saved.doc_info.border_fills[fill_index].fill;
        let expected_solid = expected.solid.as_ref().expect("expected solid");
        let actual_solid = actual.solid.as_ref().expect("actual solid");

        assert_eq!(actual.fill_type, FillType::Solid);
        assert_eq!(actual.alpha, expected.alpha);
        assert_eq!(
            actual_solid.background_color,
            expected_solid.background_color
        );
        assert_eq!(actual_solid.pattern_color, expected_solid.pattern_color);
        assert_eq!(actual_solid.pattern_type, expected_solid.pattern_type);
    }
}
