//! 머리말/꼬리말/바탕쪽 (Header, Footer, MasterPage)

use super::paragraph::Paragraph;
use super::HwpxRawFragment;

/// A paragraph inside a header/footer table selected by the persistent edit API.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct HeaderFooterParagraphPath {
    pub header_footer_paragraph_index: usize,
    pub cell_path: Vec<(usize, usize, usize)>,
}

/// 머리말 ('head' 컨트롤)
#[derive(Debug, Default, Clone)]
pub struct Header {
    /// HWPX control id. The empty value is valid for legacy/generated documents.
    pub control_id: String,
    /// HWPX subList id.
    pub sublist_id: String,
    pub text_direction: String,
    pub line_wrap: String,
    pub vertical_align: String,
    pub link_list_id_ref: String,
    pub link_list_next_id_ref: String,
    /// 적용 범위
    pub apply_to: HeaderFooterApply,
    /// 문단 리스트
    pub paragraphs: Vec<Paragraph>,
    /// subList textWidth (HWPUNIT)
    pub text_width: u32,
    /// subList textHeight (HWPUNIT)
    pub text_height: u32,
    /// subList hasTextRef
    pub has_text_ref: bool,
    /// subList hasNumRef
    pub has_num_ref: bool,
    /// 원본 attr u32 전체 (라운드트립 보존용)
    pub raw_attr: u32,
    /// CTRL_HEADER ctrl_data의 4바이트(attr) 이후 추가 바이트 (라운드트립 보존용)
    pub raw_ctrl_extra: Vec<u8>,
    /// Parsed HWPX `<hp:ctrl>` preserved until a supported descendant is edited.
    pub raw_hwpx: Option<HwpxRawFragment>,
    /// Supported descendant paragraphs that must be materialized into `raw_hwpx`.
    pub edited_paragraph_paths: Vec<HeaderFooterParagraphPath>,
}

/// 꼬리말 ('foot' 컨트롤)
#[derive(Debug, Default, Clone)]
pub struct Footer {
    pub control_id: String,
    pub sublist_id: String,
    pub text_direction: String,
    pub line_wrap: String,
    pub vertical_align: String,
    pub link_list_id_ref: String,
    pub link_list_next_id_ref: String,
    /// 적용 범위
    pub apply_to: HeaderFooterApply,
    /// 문단 리스트
    pub paragraphs: Vec<Paragraph>,
    /// subList textWidth (HWPUNIT)
    pub text_width: u32,
    /// subList textHeight (HWPUNIT)
    pub text_height: u32,
    /// subList hasTextRef
    pub has_text_ref: bool,
    /// subList hasNumRef
    pub has_num_ref: bool,
    /// 원본 attr u32 전체 (라운드트립 보존용)
    pub raw_attr: u32,
    /// CTRL_HEADER ctrl_data의 4바이트(attr) 이후 추가 바이트 (라운드트립 보존용)
    pub raw_ctrl_extra: Vec<u8>,
    pub raw_hwpx: Option<HwpxRawFragment>,
    pub edited_paragraph_paths: Vec<HeaderFooterParagraphPath>,
}

/// 머리말/꼬리말 적용 범위
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub enum HeaderFooterApply {
    #[default]
    /// 양쪽 (모든 페이지)
    Both,
    /// 짝수 쪽
    Even,
    /// 홀수 쪽
    Odd,
}

/// 바탕쪽 (Master Page)
///
/// 구역 단위 페이지 템플릿. 양쪽/홀수/짝수 3종류 설정 가능.
/// SectionDef의 자식 LIST_HEADER 레코드에서 파싱.
#[derive(Debug, Default, Clone)]
pub struct MasterPage {
    /// 적용 범위 (양쪽/홀수/짝수)
    pub apply_to: HeaderFooterApply,
    /// 확장 바탕쪽 여부 (마지막 쪽/임의 쪽 — 두 번째 이후 Both)
    pub is_extension: bool,
    /// 겹치게 하기 (확장 바탕쪽이 기존 바탕쪽 위에 겹쳐 표시)
    pub overlap: bool,
    /// 확장 플래그 raw 값 (LIST_HEADER byte 18-19)
    pub ext_flags: u16,
    /// 문단 리스트
    pub paragraphs: Vec<Paragraph>,
    /// 텍스트 영역 폭 (HWPUNIT)
    pub text_width: u32,
    /// 텍스트 영역 높이 (HWPUNIT)
    pub text_height: u32,
    /// 텍스트 참조 비트맵
    pub text_ref: u8,
    /// 번호 참조 비트맵
    pub num_ref: u8,
    /// LIST_HEADER raw data (라운드트립 보존용)
    pub raw_list_header: Vec<u8>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_header_default() {
        let header = Header::default();
        assert_eq!(header.apply_to, HeaderFooterApply::Both);
        assert!(header.paragraphs.is_empty());
    }

    #[test]
    fn test_footer_default() {
        let footer = Footer::default();
        assert_eq!(footer.apply_to, HeaderFooterApply::Both);
    }
}
