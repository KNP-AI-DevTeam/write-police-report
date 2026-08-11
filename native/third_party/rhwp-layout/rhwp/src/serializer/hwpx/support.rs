//! HWPX 세션 저장 지원 계약.
//!
//! 저장 경로의 요소는 편집 가능, 원본 보존, 명시적 차단 중 하나여야 한다.
//! parser가 읽었다는 이유만으로 저장 가능하다고 간주하거나 조용히 버리는 상태는 없다.

use crate::model::control::Control;

pub const SAVE_SUPPORT_CONTRACT_VERSION: &str = "semantic-package-v1";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SaveSupportLevel {
    Editable,
    Preserved,
    Blocked,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum FeatureFamily {
    Package,
    DocInfo,
    Section,
    Paragraph,
    Table,
    Object,
    RepeatedRegion,
    Session,
}

impl FeatureFamily {
    pub const ALL: [Self; 8] = [
        Self::Package,
        Self::DocInfo,
        Self::Section,
        Self::Paragraph,
        Self::Table,
        Self::Object,
        Self::RepeatedRegion,
        Self::Session,
    ];
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SaveSupportEntry {
    pub id: &'static str,
    pub family: FeatureFamily,
    pub level: SaveSupportLevel,
    pub contract: &'static str,
}

macro_rules! entry {
    ($id:literal, $family:ident, $level:ident, $contract:literal) => {
        SaveSupportEntry {
            id: $id,
            family: FeatureFamily::$family,
            level: SaveSupportLevel::$level,
            contract: $contract,
        }
    };
}

/// 사용자 세션 저장 경로가 다루는 전체 feature family의 감사 기준표.
pub const SAVE_SUPPORT_MATRIX: &[SaveSupportEntry] = &[
    entry!(
        "package.required-parts",
        Package,
        Editable,
        "mimetype, version, header, section, content manifest를 유효한 HWPX 관계로 재생성"
    ),
    entry!(
        "package.relationships",
        Package,
        Editable,
        "section과 BinData의 기존 id/href/media-type을 유지하고 의도한 추가·삭제만 반영"
    ),
    entry!(
        "package.opaque-parts",
        Package,
        Preserved,
        "settings, preview, history, embedded font와 미모델 ZIP part를 이름과 바이트로 보존"
    ),
    entry!(
        "package.security-signature",
        Package,
        Blocked,
        "편집으로 무효화되는 전자서명·암호 메타데이터가 있으면 저장 전 경로를 표시하고 차단"
    ),
    entry!(
        "docinfo.font-char-para-style",
        DocInfo,
        Editable,
        "font, charPr, paraPr, style의 모델 필드와 참조를 의미값으로 검증"
    ),
    entry!(
        "docinfo.font-char-extensions",
        DocInfo,
        Preserved,
        "HWPX 글꼴 substFont/typeInfo와 편집 모델 밖 charPr 속성은 개별 요소 원문으로 보존"
    ),
    entry!(
        "docinfo.hwp-font-extensions",
        DocInfo,
        Blocked,
        "HWP 원본 대체·기본 글꼴처럼 변환 writer가 없는 정의는 semantic 검증에서 저장 차단"
    ),
    entry!(
        "docinfo.numbering-text-bullet-tab-border",
        DocInfo,
        Editable,
        "numbering, 문자 bullet, tabDef, borderFill의 값과 참조를 재출력"
    ),
    entry!(
        "docinfo.image-bullet",
        DocInfo,
        Blocked,
        "이미지 bullet은 binaryItemIDRef와 효과를 손실 없이 표현할 때까지 위치를 표시하고 저장 차단"
    ),
    entry!(
        "docinfo.header-options-extensions",
        DocInfo,
        Preserved,
        "compatibleDocument, docOption, track-change 설정과 벤더 확장 top-level XML을 원문 보존"
    ),
    entry!(
        "section.basic-layout-start-number",
        Section,
        Editable,
        "다중 section, 용지 크기·여백, 단 기본 속성, 시작 번호와 첫 쪽 감춤 값을 모델에서 재출력"
    ),
    entry!(
        "section.opaque-column-extension",
        Section,
        Preserved,
        "HWPX 원본의 단별 colSz와 colLine 등 세부 단 정의를 ctrl 원문과 namespace로 보존"
    ),
    entry!(
        "section.custom-column-hwp-origin",
        Section,
        Blocked,
        "HWP 원본의 비균등 단 너비·간격과 구분선은 손실 없는 변환 writer가 없으면 저장 차단"
    ),
    entry!(
        "section.opaque-secpr-extension",
        Section,
        Preserved,
        "HWPX 원본의 각주·미주 모양, 쪽 테두리, grid, 줄 번호, 바탕쪽 참조와 벤더 확장 XML을 secPr 원문에 보존"
    ),
    entry!(
        "section.custom-note-border-master-hwp-origin",
        Section,
        Blocked,
        "HWP 원본의 비기본 각주·미주 모양, 쪽 테두리, 바탕쪽과 구역 확장 레코드는 위치를 표시하고 변환 저장 차단"
    ),
    entry!(
        "section.orientation-binding-unmodeled-visibility",
        Section,
        Blocked,
        "원문 보존 없이 용지 방향·제책 또는 미모델 visibility 값을 추정해 재생성하지 않음"
    ),
    entry!(
        "paragraph.text-runs-cursor-style",
        Paragraph,
        Editable,
        "본문 텍스트, run별 charPr, 빈 문단과 마지막 입력 커서 글자 모양을 보존"
    ),
    entry!(
        "paragraph.para-style-layout",
        Paragraph,
        Editable,
        "paraPr/style 참조, 정렬, 들여쓰기·내어쓰기, 위아래·좌우 여백, 줄간격과 줄바꿈 속성을 보존"
    ),
    entry!(
        "paragraph.fields-inline-controls",
        Paragraph,
        Editable,
        "field, bookmark, hyperlink, ruby, char-overlap, 번호와 숨은 설명을 순서와 payload로 재출력"
    ),
    entry!(
        "table.dynamic-body",
        Table,
        Editable,
        "행·열·span·cell 크기·여백·배경·테두리·cellzone·caption·중첩 문단/표를 재출력"
    ),
    entry!(
        "table.template-header",
        Table,
        Editable,
        "머리말 고정 표를 반복 영역 내부 구조로 보존하며 본문 표 자동 보정과 분리"
    ),
    entry!(
        "table.cell-text-spacing",
        Table,
        Editable,
        "셀 텍스트 자간 자동 압축은 설정 하한을 넘지 않고 명시된 기존 값은 임의 초기화하지 않음"
    ),
    entry!(
        "object.equation-form-inline",
        Object,
        Editable,
        "equation과 모든 지원 form 종류 및 inline object payload를 재출력"
    ),
    entry!(
        "object.picture-shape-hwpx-origin",
        Object,
        Preserved,
        "HWPX에서 읽은 picture, shape/group XML과 namespace를 모델 snapshot이 같을 때 원문 보존"
    ),
    entry!(
        "object.picture-shape-new-or-edited",
        Object,
        Blocked,
        "손실 없는 writer가 없는 신규·변환·모델 변경 picture/shape는 종류와 위치를 표시하고 차단"
    ),
    entry!(
        "object.unknown-hwpx-origin",
        Object,
        Preserved,
        "원본 anchor와 payload가 유지되는 unknown control은 XML과 namespace를 그대로 보존"
    ),
    entry!(
        "object.unknown-new-or-edited",
        Object,
        Blocked,
        "원본 XML이 없거나 모델 snapshot이 달라진 unknown control은 조용히 버리지 않고 차단"
    ),
    entry!(
        "repeated.header-footer",
        RepeatedRegion,
        Editable,
        "header/footer의 문단·표·필드·개체를 본문과 같은 writer와 semantic diff로 검증"
    ),
    entry!(
        "repeated.footnote-endnote",
        RepeatedRegion,
        Editable,
        "footnote/endnote의 번호 속성, 문단과 내부 control 순서를 재출력"
    ),
    entry!(
        "session.pending-input",
        Session,
        Editable,
        "IME, textarea, form overlay를 export 전에 현재 Document IR에 확정"
    ),
    entry!(
        "session.dirty-generation-race",
        Session,
        Editable,
        "모든 영속 mutation을 dirty로 만들고 저장 snapshot 이후 편집은 clean 처리하거나 재로드로 덮지 않음"
    ),
    entry!(
        "session.verified-save-reload-download",
        Session,
        Editable,
        "semantic-package-v1 검증 bytes만 PUT하고 dirty 다운로드는 이전 artifact 대신 명시적으로 차단"
    ),
];

/// Control enum에 새 variant가 추가되면 이 exhaustive match가 컴파일 오류를 내어
/// 저장 지원 분류와 serializer dispatch를 함께 갱신하게 한다.
pub fn control_save_support(control: &Control) -> SaveSupportLevel {
    match control {
        Control::Picture(picture) => preservation_level(picture.common.raw_hwpx.is_some()),
        Control::Shape(shape) => preservation_level(shape.common().raw_hwpx.is_some()),
        Control::Unknown(unknown) => preservation_level(unknown.raw_hwpx.is_some()),
        Control::SectionDef(section) => match section.raw_hwpx.is_some() {
            true => SaveSupportLevel::Preserved,
            false => SaveSupportLevel::Editable,
        },
        Control::ColumnDef(column) => match column.raw_hwpx.is_some() {
            true => SaveSupportLevel::Preserved,
            false => SaveSupportLevel::Editable,
        },
        Control::Table(_)
        | Control::Header(_)
        | Control::Footer(_)
        | Control::Footnote(_)
        | Control::Endnote(_)
        | Control::AutoNumber(_)
        | Control::NewNumber(_)
        | Control::PageNumberPos(_)
        | Control::Bookmark(_)
        | Control::Hyperlink(_)
        | Control::Ruby(_)
        | Control::CharOverlap(_)
        | Control::PageHide(_)
        | Control::HiddenComment(_)
        | Control::Equation(_)
        | Control::Field(_)
        | Control::Form(_) => SaveSupportLevel::Editable,
    }
}

fn preservation_level(has_unchanged_source_xml: bool) -> SaveSupportLevel {
    if has_unchanged_source_xml {
        SaveSupportLevel::Preserved
    } else {
        SaveSupportLevel::Blocked
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::control::UnknownControl;
    use crate::model::HwpxRawFragment;
    use std::collections::HashSet;

    #[test]
    fn support_matrix_covers_every_family_without_duplicate_or_empty_entries() {
        let mut ids = HashSet::new();
        let families = SAVE_SUPPORT_MATRIX
            .iter()
            .map(|entry| entry.family)
            .collect::<HashSet<_>>();

        assert_eq!(SAVE_SUPPORT_CONTRACT_VERSION, "semantic-package-v1");
        assert_eq!(families.len(), FeatureFamily::ALL.len());
        for family in FeatureFamily::ALL {
            assert!(families.contains(&family), "missing family: {family:?}");
        }
        for entry in SAVE_SUPPORT_MATRIX {
            assert!(ids.insert(entry.id), "duplicate feature id: {}", entry.id);
            assert!(
                !entry.contract.trim().is_empty(),
                "empty contract: {}",
                entry.id
            );
        }
    }

    #[test]
    fn opaque_controls_are_preserved_only_with_original_xml() {
        let without_source = Control::Unknown(UnknownControl::default());
        assert_eq!(
            control_save_support(&without_source),
            SaveSupportLevel::Blocked
        );

        let with_source = Control::Unknown(UnknownControl {
            raw_hwpx: Some(HwpxRawFragment {
                xml: "<hp:unknown/>".to_string(),
                ..Default::default()
            }),
            ..Default::default()
        });
        assert_eq!(
            control_save_support(&with_source),
            SaveSupportLevel::Preserved
        );
    }
}
