//! HWPX 양식 컨트롤 직렬화.

use std::collections::{BTreeMap, BTreeSet};

use quick_xml::events::{BytesEnd, BytesStart, BytesText, Event};
use quick_xml::Writer;

use crate::model::control::{FormObject, FormType};

use super::SerializeError;

const ROOT_ATTR_PREFIX: &str = "hwpx.attr.";
const FORM_CHAR_PR_PREFIX: &str = "hwpx.formCharPr.";
const SIZE_PREFIX: &str = "hwpx.sz.";
const POSITION_PREFIX: &str = "hwpx.pos.";
const OUT_MARGIN_PREFIX: &str = "hwpx.outMargin.";
const LIST_ITEM_PREFIX: &str = "hwpx.listItem.";
const TEXT_ATTR_PREFIX: &str = "hwpx.text.";

/// `FormObject::properties`에는 모델에 전용 슬롯이 없는 HWPX 속성만 보관한다.
/// 정해진 prefix 밖의 속성은 어느 XML 위치에 써야 할지 알 수 없으므로 저장을 중단한다.
pub(crate) fn render_form(form: &FormObject) -> Result<String, SerializeError> {
    let properties = FormProperties::from_form(form)?;
    validate_form_payload(form, &properties)?;

    let mut writer = Writer::new(Vec::new());
    let tag = form_tag(form.form_type);
    let mut root = BytesStart::new(tag);

    let mut root_attrs = standard_root_attributes(form);
    append_preserved_attributes(&mut root_attrs, properties.root, known_root_attributes())?;
    for (name, value) in &root_attrs {
        root.push_attribute((name.as_str(), value.as_str()));
    }
    writer
        .write_event(Event::Start(root))
        .map_err(|e| SerializeError::XmlError(e.to_string()))?;

    if !properties.form_char_pr.is_empty() {
        write_empty_element(&mut writer, "hp:formCharPr", properties.form_char_pr)?;
    }

    let mut size_attrs = BTreeMap::from([
        ("width".to_string(), form.width.to_string()),
        ("height".to_string(), form.height.to_string()),
    ]);
    append_preserved_attributes(
        &mut size_attrs,
        properties.size,
        BTreeSet::from(["width", "height"]),
    )?;
    write_empty_element(&mut writer, "hp:sz", size_attrs)?;

    if !properties.position.is_empty() {
        write_empty_element(&mut writer, "hp:pos", properties.position)?;
    }

    if !properties.out_margin.is_empty() {
        write_empty_element(&mut writer, "hp:outMargin", properties.out_margin)?;
    }

    for (_, attrs) in properties.list_items {
        write_empty_element(&mut writer, "hp:listItem", attrs)?;
    }

    if matches!(form.form_type, FormType::Edit) {
        let mut text = BytesStart::new("hp:text");
        for (name, value) in properties.text_attrs {
            validate_xml_attribute_name(&name)?;
            text.push_attribute((name.as_str(), value.as_str()));
        }
        writer
            .write_event(Event::Start(text))
            .map_err(|e| SerializeError::XmlError(e.to_string()))?;
        writer
            .write_event(Event::Text(BytesText::new(&form.text)))
            .map_err(|e| SerializeError::XmlError(e.to_string()))?;
        writer
            .write_event(Event::End(BytesEnd::new("hp:text")))
            .map_err(|e| SerializeError::XmlError(e.to_string()))?;
    }

    writer
        .write_event(Event::End(BytesEnd::new(tag)))
        .map_err(|e| SerializeError::XmlError(e.to_string()))?;
    String::from_utf8(writer.into_inner()).map_err(|e| SerializeError::XmlError(e.to_string()))
}

fn validate_form_payload(
    form: &FormObject,
    properties: &FormProperties,
) -> Result<(), SerializeError> {
    if !matches!(
        form.form_type,
        FormType::PushButton | FormType::CheckBox | FormType::RadioButton
    ) && !form.caption.is_empty()
    {
        return Err(SerializeError::UnsupportedInput(format!(
            "HWPX {:?} 양식은 caption 값을 직렬화할 수 없습니다",
            form.form_type
        )));
    }
    if !matches!(form.form_type, FormType::ComboBox | FormType::Edit) && !form.text.is_empty() {
        return Err(SerializeError::UnsupportedInput(format!(
            "HWPX {:?} 양식은 text 값을 직렬화할 수 없습니다",
            form.form_type
        )));
    }
    if !matches!(form.form_type, FormType::ComboBox) && !properties.list_items.is_empty() {
        return Err(SerializeError::UnsupportedInput(format!(
            "HWPX {:?} 양식에는 listItem을 직렬화할 수 없습니다",
            form.form_type
        )));
    }
    if !matches!(form.form_type, FormType::Edit) && !properties.text_attrs.is_empty() {
        return Err(SerializeError::UnsupportedInput(format!(
            "HWPX {:?} 양식에는 text 자식 속성을 직렬화할 수 없습니다",
            form.form_type
        )));
    }
    Ok(())
}

fn form_tag(form_type: FormType) -> &'static str {
    match form_type {
        FormType::PushButton => "hp:btn",
        FormType::CheckBox => "hp:checkBtn",
        FormType::RadioButton => "hp:radioBtn",
        FormType::ComboBox => "hp:comboBox",
        FormType::Edit => "hp:edit",
    }
}

fn standard_root_attributes(form: &FormObject) -> BTreeMap<String, String> {
    let mut attrs = BTreeMap::from([
        ("name".to_string(), form.name.clone()),
        ("foreColor".to_string(), color_ref_to_hwpx(form.fore_color)),
        ("backColor".to_string(), color_ref_to_hwpx(form.back_color)),
        (
            "enabled".to_string(),
            if form.enabled { "1" } else { "0" }.to_string(),
        ),
    ]);
    match form.form_type {
        FormType::PushButton => {
            attrs.insert("caption".to_string(), form.caption.clone());
        }
        FormType::CheckBox | FormType::RadioButton => {
            attrs.insert("caption".to_string(), form.caption.clone());
            attrs.insert("value".to_string(), form_value_to_hwpx(form.value));
        }
        FormType::ComboBox => {
            attrs.insert("selectedValue".to_string(), form.text.clone());
        }
        FormType::Edit => {}
    }
    attrs
}

fn known_root_attributes() -> BTreeSet<&'static str> {
    BTreeSet::from([
        "name",
        "caption",
        "foreColor",
        "backColor",
        "enabled",
        "value",
        "selectedValue",
    ])
}

fn form_value_to_hwpx(value: i32) -> String {
    match value {
        0 => "UNCHECKED".to_string(),
        1 => "CHECKED".to_string(),
        2 => "INDETERMINATE".to_string(),
        other => other.to_string(),
    }
}

fn color_ref_to_hwpx(color: u32) -> String {
    if color == 0xFFFF_FFFF {
        return "none".to_string();
    }
    let r = color & 0xFF;
    let g = (color >> 8) & 0xFF;
    let b = (color >> 16) & 0xFF;
    format!("#{r:02X}{g:02X}{b:02X}")
}

fn append_preserved_attributes(
    target: &mut BTreeMap<String, String>,
    preserved: BTreeMap<String, String>,
    reserved: BTreeSet<&str>,
) -> Result<(), SerializeError> {
    for (name, value) in preserved {
        validate_xml_attribute_name(&name)?;
        if reserved.contains(name.as_str()) || target.contains_key(&name) {
            return Err(SerializeError::UnsupportedInput(format!(
                "HWPX 양식 속성 '{}'은 모델 필드와 중복됩니다",
                name
            )));
        }
        target.insert(name, value);
    }
    Ok(())
}

fn write_empty_element(
    writer: &mut Writer<Vec<u8>>,
    tag: &str,
    attrs: BTreeMap<String, String>,
) -> Result<(), SerializeError> {
    let mut element = BytesStart::new(tag);
    for (name, value) in &attrs {
        validate_xml_attribute_name(name)?;
        element.push_attribute((name.as_str(), value.as_str()));
    }
    writer
        .write_event(Event::Empty(element))
        .map_err(|e| SerializeError::XmlError(e.to_string()))
}

fn validate_xml_attribute_name(name: &str) -> Result<(), SerializeError> {
    let (prefix, local) = match name.split_once(':') {
        Some((prefix, local))
            if matches!(
                prefix,
                "xml"
                    | "ha"
                    | "hp"
                    | "hp10"
                    | "hs"
                    | "hc"
                    | "hh"
                    | "hhs"
                    | "hm"
                    | "hpf"
                    | "dc"
                    | "opf"
                    | "ooxmlchart"
                    | "epub"
                    | "config"
            ) =>
        {
            (Some(prefix), local)
        }
        Some(_) => {
            return Err(SerializeError::UnsupportedInput(format!(
                "HWPX 양식 속성 이름 '{}'은 직렬화 템플릿에 선언되지 않은 namespace를 사용합니다",
                name
            )));
        }
        None => (None, name),
    };
    let valid_component = |component: &str| {
        let mut chars = component.chars();
        chars
            .next()
            .is_some_and(|ch| ch == '_' || ch.is_ascii_alphabetic())
            && chars.all(|ch| ch == '_' || ch == '-' || ch == '.' || ch.is_ascii_alphanumeric())
    };
    let valid_prefix = prefix.is_none_or(valid_component);
    let mut chars = local.chars();
    let valid_start = chars
        .next()
        .is_some_and(|ch| ch == '_' || ch.is_ascii_alphabetic());
    let valid_rest =
        chars.all(|ch| ch == '_' || ch == '-' || ch == '.' || ch.is_ascii_alphanumeric());
    if valid_prefix && valid_start && valid_rest {
        Ok(())
    } else {
        Err(SerializeError::UnsupportedInput(format!(
            "HWPX 양식 속성 이름 '{}'을 안전하게 직렬화할 수 없습니다",
            name
        )))
    }
}

#[derive(Default)]
struct FormProperties {
    root: BTreeMap<String, String>,
    form_char_pr: BTreeMap<String, String>,
    size: BTreeMap<String, String>,
    position: BTreeMap<String, String>,
    out_margin: BTreeMap<String, String>,
    list_items: BTreeMap<usize, BTreeMap<String, String>>,
    text_attrs: BTreeMap<String, String>,
}

impl FormProperties {
    fn from_form(form: &FormObject) -> Result<Self, SerializeError> {
        let mut parsed = Self::default();
        for (key, value) in &form.properties {
            if let Some(name) = key.strip_prefix(ROOT_ATTR_PREFIX) {
                parsed.root.insert(name.to_string(), value.clone());
            } else if let Some(name) = key.strip_prefix(FORM_CHAR_PR_PREFIX) {
                parsed.form_char_pr.insert(name.to_string(), value.clone());
            } else if let Some(name) = key.strip_prefix(SIZE_PREFIX) {
                parsed.size.insert(name.to_string(), value.clone());
            } else if let Some(name) = key.strip_prefix(POSITION_PREFIX) {
                parsed.position.insert(name.to_string(), value.clone());
            } else if let Some(name) = key.strip_prefix(OUT_MARGIN_PREFIX) {
                parsed.out_margin.insert(name.to_string(), value.clone());
            } else if let Some(rest) = key.strip_prefix(LIST_ITEM_PREFIX) {
                let (index, name) = rest.split_once('.').ok_or_else(|| {
                    SerializeError::UnsupportedInput(format!(
                        "HWPX listItem 속성 경로 '{}'이 올바르지 않습니다",
                        key
                    ))
                })?;
                let index = index.parse::<usize>().map_err(|_| {
                    SerializeError::UnsupportedInput(format!(
                        "HWPX listItem 인덱스 '{}'가 올바르지 않습니다",
                        index
                    ))
                })?;
                parsed
                    .list_items
                    .entry(index)
                    .or_default()
                    .insert(name.to_string(), value.clone());
            } else if let Some(name) = key.strip_prefix(TEXT_ATTR_PREFIX) {
                parsed.text_attrs.insert(name.to_string(), value.clone());
            } else {
                return Err(SerializeError::UnsupportedInput(format!(
                    "HWPX 양식 속성 '{}'의 XML 위치를 알 수 없습니다",
                    key
                )));
            }
        }
        for (expected, actual) in parsed.list_items.keys().copied().enumerate() {
            if expected != actual {
                return Err(SerializeError::UnsupportedInput(format!(
                    "HWPX listItem 인덱스는 0부터 연속이어야 합니다: expected={}, actual={}",
                    expected, actual
                )));
            }
        }
        Ok(parsed)
    }
}

#[cfg(test)]
mod tests {
    use std::collections::{BTreeMap, HashMap};

    use super::*;
    use crate::model::control::Control;
    use crate::model::paragraph::Paragraph;

    #[test]
    fn renders_all_form_types_and_sorts_preserved_attributes() {
        for (form_type, expected_tag) in [
            (FormType::PushButton, "hp:btn"),
            (FormType::CheckBox, "hp:checkBtn"),
            (FormType::RadioButton, "hp:radioBtn"),
            (FormType::ComboBox, "hp:comboBox"),
            (FormType::Edit, "hp:edit"),
        ] {
            let mut form = FormObject {
                form_type,
                name: "이름<&".to_string(),
                caption: "캡션".to_string(),
                text: "텍스트<&".to_string(),
                width: 3200,
                height: 900,
                fore_color: 0x0033_2211,
                back_color: 0x0066_5544,
                value: 1,
                enabled: true,
                ..Default::default()
            };
            if matches!(form_type, FormType::ComboBox | FormType::Edit) {
                form.caption.clear();
            } else {
                form.text.clear();
            }
            if matches!(form_type, FormType::ComboBox) {
                form.properties = HashMap::from([
                    ("hwpx.listItem.0.value".to_string(), "둘".to_string()),
                    ("hwpx.listItem.1.value".to_string(), "하나".to_string()),
                ]);
            }

            let xml = render_form(&form).expect("serialize form");
            assert!(xml.starts_with(&format!("<{expected_tag} ")), "{xml}");
            assert!(xml.ends_with(&format!("</{expected_tag}>")), "{xml}");
            assert!(xml.contains(r#"name="이름&lt;&amp;""#), "{xml}");
        }
    }

    #[test]
    fn rejects_unmapped_properties_instead_of_dropping_them() {
        let form = FormObject {
            properties: HashMap::from([("futureProperty".to_string(), "value".to_string())]),
            ..Default::default()
        };
        let error = render_form(&form).expect_err("unknown property must fail closed");
        assert!(error.to_string().contains("futureProperty"));
    }

    #[test]
    fn ref_empty_save_preserves_all_180_checkboxes() {
        let source = include_bytes!("../../../samples/hwpx/ref/ref_empty.hwpx");
        let expected = crate::parser::hwpx::parse_hwpx(source).expect("parse ref_empty");
        let saved = crate::serializer::hwpx::serialize_hwpx(&expected).expect("save ref_empty");
        let actual = crate::parser::hwpx::parse_hwpx(&saved).expect("parse saved ref_empty");

        let expected_forms = collect_document_forms(&expected);
        let actual_forms = collect_document_forms(&actual);
        assert_eq!(expected_forms.len(), 180);
        assert_eq!(actual_forms, expected_forms);
    }

    #[derive(Debug, PartialEq)]
    struct FormSnapshot {
        form_type: FormType,
        name: String,
        caption: String,
        text: String,
        width: u32,
        height: u32,
        fore_color: u32,
        back_color: u32,
        value: i32,
        enabled: bool,
        properties: BTreeMap<String, String>,
    }

    fn collect_document_forms(document: &crate::model::document::Document) -> Vec<FormSnapshot> {
        let mut forms = Vec::new();
        for section in &document.sections {
            collect_paragraph_forms(&section.paragraphs, &mut forms);
        }
        forms
    }

    fn collect_paragraph_forms(paragraphs: &[Paragraph], forms: &mut Vec<FormSnapshot>) {
        for paragraph in paragraphs {
            for control in &paragraph.controls {
                match control {
                    Control::Form(form) => forms.push(FormSnapshot {
                        form_type: form.form_type,
                        name: form.name.clone(),
                        caption: form.caption.clone(),
                        text: form.text.clone(),
                        width: form.width,
                        height: form.height,
                        fore_color: form.fore_color,
                        back_color: form.back_color,
                        value: form.value,
                        enabled: form.enabled,
                        properties: form
                            .properties
                            .iter()
                            .map(|(key, value)| (key.clone(), value.clone()))
                            .collect(),
                    }),
                    Control::Table(table) => {
                        for cell in &table.cells {
                            collect_paragraph_forms(&cell.paragraphs, forms);
                        }
                    }
                    Control::Header(header) => collect_paragraph_forms(&header.paragraphs, forms),
                    Control::Footer(footer) => collect_paragraph_forms(&footer.paragraphs, forms),
                    Control::Footnote(note) => collect_paragraph_forms(&note.paragraphs, forms),
                    Control::Endnote(note) => collect_paragraph_forms(&note.paragraphs, forms),
                    Control::HiddenComment(comment) => {
                        collect_paragraph_forms(&comment.paragraphs, forms)
                    }
                    _ => {}
                }
            }
        }
    }
}
