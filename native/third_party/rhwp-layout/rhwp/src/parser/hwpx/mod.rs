//! HWPX 파일 파서 모듈
//!
//! HWPX(XML 기반 HWP) 파일을 파싱하여 Document 모델로 변환한다.
//! HWPX는 ZIP 패키지 내 XML 파일로 구성된 KS X 6101:2024 표준 포맷이다.
//!
//! ## 파싱 순서
//! 1. ZIP 컨테이너 열기 (reader)
//! 2. content.hpf → 섹션 파일 목록 추출 (content)
//! 3. header.xml → DocInfo 변환 (header)
//! 4. section*.xml → Section 변환 (section)
//! 5. BinData → 이미지 로딩

pub mod content;
pub mod header;
pub mod reader;
pub mod section;
pub mod utils;

use crate::model::bin_data::{BinData, BinDataContent, BinDataType};
use std::collections::HashSet;

use crate::model::document::{
    Document, FileHeader, HwpVersion, HwpxBinDataBinding, HwpxPackageState,
};

const MAX_PRESERVED_PACKAGE_BYTES: usize = 256 * 1024 * 1024;

/// HWPX 파싱 에러
#[derive(Debug)]
pub enum HwpxError {
    /// ZIP 컨테이너 오류
    ZipError(String),
    /// XML 파싱 오류
    XmlError(String),
    /// 필수 파일 누락
    MissingFile(String),
    /// 데이터 변환 오류
    ConversionError(String),
    /// 섹션 파트 읽기/파싱 오류
    SectionPartError {
        part: String,
        action: &'static str,
        source: Box<HwpxError>,
    },
}

impl std::fmt::Display for HwpxError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            HwpxError::ZipError(e) => write!(f, "ZIP 오류: {}", e),
            HwpxError::XmlError(e) => write!(f, "XML 파싱 오류: {}", e),
            HwpxError::MissingFile(e) => write!(f, "필수 파일 누락: {}", e),
            HwpxError::ConversionError(e) => write!(f, "변환 오류: {}", e),
            HwpxError::SectionPartError {
                part,
                action,
                source,
            } => write!(f, "섹션 파트 '{}' {} 실패: {}", part, action, source),
        }
    }
}

impl std::error::Error for HwpxError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            HwpxError::SectionPartError { source, .. } => Some(source.as_ref()),
            _ => None,
        }
    }
}

impl From<zip::result::ZipError> for HwpxError {
    fn from(e: zip::result::ZipError) -> Self {
        HwpxError::ZipError(e.to_string())
    }
}

impl From<quick_xml::Error> for HwpxError {
    fn from(e: quick_xml::Error) -> Self {
        HwpxError::XmlError(e.to_string())
    }
}

/// HWPX 파일 바이트 데이터를 파싱하여 Document IR로 변환
pub fn parse_hwpx(data: &[u8]) -> Result<Document, HwpxError> {
    // 1. ZIP 컨테이너 열기
    let mut reader = reader::HwpxReader::open(data)?;
    let package_part_names = reader.file_names();

    // 2. content.hpf → 섹션 파일 목록 + BinData 목록
    let content_xml = reader.read_file("Contents/content.hpf")?;
    let package_info = content::parse_content_hpf(&content_xml)?;

    // 3. header.xml → DocInfo, DocProperties
    let header_xml = reader.read_file("Contents/header.xml")?;
    let (mut doc_info, doc_properties) = header::parse_hwpx_header(&header_xml)?;
    let header_preservation = header::extract_header_preservation(&header_xml)?;

    // BinData 목록을 DocInfo에 등록
    for (i, item) in package_info.bin_data_items.iter().enumerate() {
        let ext = item.href.rsplit('.').next().unwrap_or("dat").to_string();
        doc_info.bin_data_list.push(BinData {
            data_type: BinDataType::Embedding,
            storage_id: (i + 1) as u16,
            extension: Some(ext),
            ..Default::default()
        });
    }

    // 4. section*.xml → Section 변환
    let mut sections = Vec::new();
    for section_href in &package_info.section_files {
        let section_xml =
            reader
                .read_file(section_href)
                .map_err(|source| HwpxError::SectionPartError {
                    part: section_href.clone(),
                    action: "읽기",
                    source: Box::new(source),
                })?;
        let parsed_section = section::parse_hwpx_section(&section_xml).map_err(|source| {
            HwpxError::SectionPartError {
                part: section_href.clone(),
                action: "파싱",
                source: Box::new(source),
            }
        })?;
        sections.push(parsed_section);
    }

    // 5. BinData 이미지 로딩
    let mut bin_data_content = Vec::new();
    for (i, item) in package_info.bin_data_items.iter().enumerate() {
        match reader.read_file_bytes(&item.href) {
            Ok(data) => {
                let ext = item.href.rsplit('.').next().unwrap_or("dat").to_string();
                bin_data_content.push(BinDataContent {
                    id: (i + 1) as u16,
                    data,
                    extension: ext,
                });
            }
            Err(e) => {
                eprintln!("경고: BinData '{}' 로드 실패: {}", item.href, e);
            }
        }
    }

    // 5-1. Chart/*.xml (OOXML 차트) 로딩 — bin_data_id = 60000+N, extension="ooxml_chart"
    // section 파서에서 <hp:chart chartIDRef="Chart/chartN.xml">를 만나면 동일 ID의 OleShape 생성
    for n in 1..=64u16 {
        let path = format!("Chart/chart{}.xml", n);
        match reader.read_file_bytes(&path) {
            Ok(data) => {
                bin_data_content.push(BinDataContent {
                    id: 60000 + n,
                    data,
                    extension: "ooxml_chart".to_string(),
                });
            }
            Err(_) => break,
        }
    }

    // serializer가 재생성하는 동적 part를 제외한 원본 패키지 항목을 보존한다.
    // 알 수 없는 part를 조용히 버리면 세션 저장만으로 메타데이터·확장 자산이
    // 사라지므로, 읽을 수 없는 항목은 문서 로드를 실패시켜 손실을 드러낸다.
    let mut regenerated_parts: HashSet<String> = HashSet::from([
        "mimetype".to_string(),
        "Contents/content.hpf".to_string(),
        "Contents/header.xml".to_string(),
    ]);
    regenerated_parts.extend(package_info.section_files.iter().cloned());
    regenerated_parts.extend(
        package_info
            .bin_data_items
            .iter()
            .map(|item| item.href.clone()),
    );
    let mut preserved_parts = Vec::new();
    let mut preserved_bytes = 0usize;
    for part_name in package_part_names {
        if part_name.ends_with('/') || regenerated_parts.contains(&part_name) {
            continue;
        }
        if !is_safe_package_part_name(&part_name) {
            return Err(HwpxError::ZipError(format!(
                "안전하지 않은 HWPX 패키지 경로: {}",
                part_name
            )));
        }
        let bytes = reader.read_file_bytes(&part_name)?;
        preserved_bytes = preserved_bytes.checked_add(bytes.len()).ok_or_else(|| {
            HwpxError::ZipError("HWPX 보존 패키지 크기 합계를 계산할 수 없어요.".to_string())
        })?;
        if preserved_bytes > MAX_PRESERVED_PACKAGE_BYTES {
            return Err(HwpxError::ZipError(format!(
                "HWPX 보존 패키지가 {}MB 제한을 넘었어요.",
                MAX_PRESERVED_PACKAGE_BYTES / (1024 * 1024)
            )));
        }
        preserved_parts.push((part_name, bytes));
    }

    let bin_data_bindings = package_info
        .bin_data_items
        .iter()
        .enumerate()
        .map(|(index, item)| HwpxBinDataBinding {
            storage_id: (index + 1) as u16,
            manifest_id: item.id.clone(),
            href: item.href.clone(),
            media_type: item.media_type.clone(),
        })
        .collect();

    // Document 조립
    let model_header = FileHeader {
        version: HwpVersion {
            major: 5,
            minor: 1,
            build: 0,
            revision: 0,
        },
        flags: 0,
        compressed: false,
        encrypted: false,
        distribution: false,
        raw_data: None,
    };

    let doc = Document {
        header: model_header,
        doc_properties,
        doc_info,
        sections,
        preview: None,
        bin_data_content,
        extra_streams: Vec::new(),
        hwpx_package: Some(HwpxPackageState {
            content_hpf: Some(content_xml.into_bytes()),
            section_hrefs: package_info.section_files,
            bin_data_bindings,
            header_preservation,
            preserved_parts,
        }),
    };

    Ok(doc)
}

fn is_safe_package_part_name(name: &str) -> bool {
    !name.is_empty()
        && !name.starts_with('/')
        && !name.starts_with('\\')
        && name
            .split(['/', '\\'])
            .all(|component| !component.is_empty() && component != "." && component != "..")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::serializer::hwpx::serialize_hwpx;
    use std::io::{Cursor, Write};

    fn build_hwpx(section_parts: &[(&str, &str)]) -> Vec<u8> {
        let header = r#"<?xml version="1.0" encoding="UTF-8"?>
<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head">
  <hh:beginNum page="1" footnote="1" endnote="1" pic="1" tbl="1" equation="1"/>
</hh:head>"#;
        build_hwpx_with_header(section_parts, header)
    }

    fn build_hwpx_with_header(section_parts: &[(&str, &str)], header: &str) -> Vec<u8> {
        let manifest = section_parts
            .iter()
            .enumerate()
            .map(|(index, (path, _))| {
                format!(
                    r#"<opf:item id="section{index}" href="{path}" media-type="application/xml"/>"#
                )
            })
            .collect::<Vec<_>>()
            .join("");
        let spine = section_parts
            .iter()
            .enumerate()
            .map(|(index, _)| format!(r#"<opf:itemref idref="section{index}"/>"#))
            .collect::<Vec<_>>()
            .join("");
        let content = format!(
            r#"<?xml version="1.0" encoding="UTF-8"?>
<opf:package xmlns:opf="http://www.idpf.org/2007/opf/">
  <opf:manifest>
    <opf:item id="header" href="Contents/header.xml" media-type="application/xml"/>
    {manifest}
  </opf:manifest>
  <opf:spine><opf:itemref idref="header"/>{spine}</opf:spine>
</opf:package>"#
        );
        let cursor = Cursor::new(Vec::new());
        let mut archive = zip::ZipWriter::new(cursor);
        let options = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated);

        archive.start_file("Contents/content.hpf", options).unwrap();
        archive.write_all(content.as_bytes()).unwrap();
        archive.start_file("Contents/header.xml", options).unwrap();
        archive.write_all(header.as_bytes()).unwrap();
        for (path, xml) in section_parts {
            archive.start_file(path, options).unwrap();
            archive.write_all(xml.as_bytes()).unwrap();
        }
        archive.start_file("Custom/opaque.bin", options).unwrap();
        archive.write_all(b"opaque-package-payload").unwrap();

        archive.finish().unwrap().into_inner()
    }

    fn section_xml(text: &str) -> String {
        format!(
            r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:t>{text}</hp:t></hp:run>
  </hp:p>
</hs:sec>"#
        )
    }

    #[test]
    fn test_parse_hwpx_invalid_data() {
        let result = parse_hwpx(&[0u8; 10]);
        assert!(result.is_err());
    }

    #[test]
    fn test_parse_hwpx_not_zip() {
        // CFB/HWP 데이터로 시도
        let result = parse_hwpx(&[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1]);
        assert!(result.is_err());
    }

    #[test]
    fn test_parse_hwpx_preserves_all_sections() {
        let first = section_xml("첫째");
        let second = section_xml("둘째");
        let data = build_hwpx(&[
            ("Contents/section0.xml", &first),
            ("Contents/section1.xml", &second),
        ]);

        let document = parse_hwpx(&data).unwrap();

        assert_eq!(document.sections.len(), 2);
        assert_eq!(document.sections[0].paragraphs.len(), 1);
        assert_eq!(document.sections[0].paragraphs[0].text, "첫째");
        assert_eq!(document.sections[1].paragraphs.len(), 1);
        assert_eq!(document.sections[1].paragraphs[0].text, "둘째");
        let package = document.hwpx_package.as_ref().expect("HWPX package state");
        assert_eq!(
            package.section_hrefs,
            vec![
                "Contents/section0.xml".to_string(),
                "Contents/section1.xml".to_string(),
            ]
        );
        assert!(package.preserved_parts.iter().any(|(name, data)| {
            name == "Custom/opaque.bin" && data == b"opaque-package-payload"
        }));
    }

    #[test]
    fn test_parse_hwpx_rejects_malformed_section_instead_of_defaulting_it() {
        let malformed = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section">
  <hp:p paraPrIDRef="0" styleIDRef="0">
    <hp:run charPrIDRef="0"><hp:t>깨진 문단</hp:t></hp:run>
  </hp:wrong>
</hs:sec>"#;
        let data = build_hwpx(&[("Contents/section1.xml", malformed)]);

        let error = parse_hwpx(&data).unwrap_err();

        assert!(matches!(
            error,
            HwpxError::SectionPartError {
                ref part,
                action: "파싱",
                ..
            } if part == "Contents/section1.xml"
        ));
        assert!(error.to_string().contains("Contents/section1.xml"));
        let source = std::error::Error::source(&error).expect("원인 오류가 보존되어야 한다");
        assert!(source.to_string().contains("XML 파싱 오류"));
    }

    #[test]
    fn save_preserves_unmodeled_header_options_and_extensions() {
        let header = r#"<?xml version="1.0" encoding="UTF-8"?>
<hh:head xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head"
         xmlns:ext="urn:rhwp:save-regression"
         version="1.2" secCnt="1">
  <hh:beginNum page="1" footnote="1" endnote="1" pic="1" tbl="1" equation="1"/>
  <hh:refList/>
  <hh:compatibleDocument targetProgram="HWP201X"><hh:layoutCompatibility><hh:paragraph useInnerMargin="1"/></hh:layoutCompatibility></hh:compatibleDocument>
  <hh:docOption><hh:linkinfo path="original/path" pageInherit="1" footnoteInherit="1"/></hh:docOption>
  <hh:trackchageConfig flags="37"/>
  <ext:session-metadata ext:mode="preserve"><ext:value>A&amp;B</ext:value></ext:session-metadata>
</hh:head>"#;
        let section = r#"<?xml version="1.0" encoding="UTF-8"?>
<hs:sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"
        xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"/>"#
            .to_string();
        let source = build_hwpx_with_header(&[("Contents/section0.xml", &section)], header);
        let mut document = parse_hwpx(&source).expect("parse custom header HWPX");
        document.doc_properties.table_start_num = 9;

        let saved = serialize_hwpx(&document).expect("save with preserved header state");
        let reopened = parse_hwpx(&saved).expect("reopen saved HWPX");
        let preservation = &reopened
            .hwpx_package
            .as_ref()
            .expect("package state")
            .header_preservation;
        let elements = preservation
            .top_level_elements
            .iter()
            .map(|element| std::str::from_utf8(element).unwrap())
            .collect::<Vec<_>>()
            .join("");

        assert!(elements.contains(r#"<hh:trackchageConfig flags="37"/>"#));
        assert!(elements.contains("original/path"));
        assert!(elements.contains("useInnerMargin=\"1\""));
        assert!(elements.contains("<ext:session-metadata"));
        assert!(elements.contains("A&amp;B"));
        assert!(preservation.root_attributes.contains(&(
            "xmlns:ext".to_string(),
            "urn:rhwp:save-regression".to_string()
        )));
        assert_eq!(reopened.doc_properties.table_start_num, 9);
    }
}
