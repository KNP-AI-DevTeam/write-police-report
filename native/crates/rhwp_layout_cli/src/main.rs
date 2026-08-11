use std::collections::HashMap;
use std::io::{self, Read};
use std::path::PathBuf;
use std::time::Instant;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

const VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Deserialize)]
#[serde(tag = "operation")]
enum Request {
    #[serde(rename = "render_document")]
    RenderDocument { source_path: PathBuf },
    #[serde(rename = "measure_paragraph")]
    MeasureParagraph {
        source_path: PathBuf,
        target: ParagraphTarget,
    },
    #[serde(rename = "measure_text_run")]
    MeasureTextRun {
        source_path: PathBuf,
        target: ParagraphTarget,
        range_utf16: Vec<usize>,
    },
    #[serde(rename = "fit_spacing_candidates")]
    FitSpacingCandidates {
        source_path: PathBuf,
        target: ParagraphTarget,
        candidate_spacings: Vec<i32>,
        target_line_count: usize,
    },
}

#[derive(Debug, Clone, Deserialize, Serialize)]
struct ParagraphTarget {
    section_index: Option<usize>,
    paragraph_index: Option<usize>,
    json_path: Option<String>,
    target_text: Option<String>,
    content_start_utf16: Option<usize>,
}

#[derive(Debug, Clone, Serialize)]
struct LineOverlay {
    preview_id: Option<String>,
    json_path: Option<String>,
    paragraph_id: Option<String>,
    page_index: Option<usize>,
    section_index: Option<usize>,
    paragraph_index: Option<usize>,
    cell_context: Option<CellContext>,
    line_index: usize,
    bbox: Value,
    text_range_utf16: Vec<usize>,
    text: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    line_wrap_policy: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    squeeze_range_utf16: Option<Vec<usize>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    squeeze_natural_width_hwpunit: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    squeeze_adjustment_hwpunit: Option<i64>,
}

#[derive(Debug, Clone, Default)]
struct LineSqueezeMetadata {
    line_wrap_policy: Option<String>,
    range_utf16: Option<Vec<usize>>,
    natural_width_hwpunit: Option<i64>,
    adjustment_hwpunit: Option<i64>,
}

#[derive(Debug, Clone, Serialize)]
struct TextRunOverlay {
    page_index: Option<usize>,
    section_index: Option<usize>,
    paragraph_index: Option<usize>,
    cell_context: Option<CellContext>,
    line_index: usize,
    bbox: Value,
    line_bbox: Value,
    text_range_utf16: Vec<usize>,
    text: String,
    positions: Vec<f64>,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq, Hash)]
#[serde(rename_all = "camelCase")]
struct CellPathEntry {
    control_index: usize,
    cell_index: usize,
    cell_para_index: usize,
    #[serde(default)]
    text_direction: u8,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq, Hash)]
#[serde(rename_all = "camelCase")]
struct CellContext {
    parent_para_index: usize,
    #[serde(alias = "path")]
    cell_path: Vec<CellPathEntry>,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct ParagraphIdentity {
    section_index: usize,
    paragraph_index: usize,
    cell_context: Option<CellContext>,
}

#[derive(Debug, Default)]
struct ExtractState {
    current_section: Option<usize>,
    current_para: Option<usize>,
    current_line_bbox: Option<Value>,
    current_line_metadata: Option<LineSqueezeMetadata>,
    line_counts: HashMap<ParagraphIdentity, usize>,
    char_offsets: HashMap<ParagraphIdentity, usize>,
    lines: Vec<LineOverlay>,
    text_runs: Vec<TextRunOverlay>,
}

fn main() {
    if matches!(std::env::args().nth(1).as_deref(), Some("--version" | "-V")) {
        println!("rhwp_layout_cli {VERSION}");
        return;
    }

    if let Err(err) = run() {
        eprintln!("rhwp_layout_cli error: {}", err);
        println!(
            "{}",
            json!({
                "status": "error",
                "code": "rhwp_render_failed",
                "message": err.to_string(),
            })
        );
        std::process::exit(1);
    }
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let mut input = String::new();
    io::stdin().read_to_string(&mut input)?;
    let request: Request = serde_json::from_str(&input)?;
    match request {
        Request::RenderDocument { source_path } => render_document(source_path),
        Request::MeasureParagraph {
            source_path,
            target,
        } => measure_paragraph(source_path, target),
        Request::MeasureTextRun {
            source_path,
            target,
            range_utf16,
        } => measure_text_run(source_path, target, range_utf16),
        Request::FitSpacingCandidates {
            source_path,
            target,
            candidate_spacings,
            target_line_count,
        } => fit_spacing_candidates(source_path, target, candidate_spacings, target_line_count),
    }
}

fn render_document(source_path: PathBuf) -> Result<(), Box<dyn std::error::Error>> {
    let started_at = Instant::now();
    let core = load_core(&source_path)?;
    let page_count = core.page_count();
    let mut pages = Vec::new();
    for page_index in 0..page_count {
        let layer_json = core
            .get_page_layer_tree_native(page_index)
            .map_err(|err| format!("render page layer failed: {err}"))?;
        let layer: Value = serde_json::from_str(&layer_json)?;
        let line_overlays = extract_line_overlays(&layer, page_index as usize);
        pages.push(json!({
            "page_index": page_index,
            "render_layer": layer,
            "line_overlays": line_overlays,
        }));
    }
    println!(
        "{}",
        json!({
            "backend": "rhwp_layer",
            "status": "ok",
            "pages": pages,
            "diagnostics": {
                "source_path": source_path,
                "page_count": page_count,
                "unit": "px",
                "coordinateSystem": "page-top-left",
                "timing_ms": started_at.elapsed().as_secs_f64() * 1000.0
            }
        })
    );
    Ok(())
}

fn measure_paragraph(
    source_path: PathBuf,
    target: ParagraphTarget,
) -> Result<(), Box<dyn std::error::Error>> {
    let started_at = Instant::now();
    let render = render_detail(&source_path)?;
    let target_lines = filter_target_lines(&render.lines, &target);
    if target_lines.is_empty() {
        return Err(format!("target paragraph was not found: {:?}", target).into());
    }
    let line_content_starts_hwpunit = measure_line_content_starts_hwpunit(
        &target_lines,
        &render.text_runs,
        target.content_start_utf16,
    );
    println!(
        "{}",
        json!({
            "backend": "rhwp_layer",
            "status": "ok",
            "target": target,
            "line_count": target_lines.len(),
            "line_starts_utf16": target_lines.iter()
                .filter_map(|line| line.text_range_utf16.first().copied())
                .collect::<Vec<_>>(),
            "line_ranges_utf16": target_lines.iter()
                .map(|line| line.text_range_utf16.clone())
                .collect::<Vec<_>>(),
            "line_widths_px": target_lines.iter()
                .map(|line| bbox_width_px(&line.bbox))
                .collect::<Vec<_>>(),
            "line_content_starts_hwpunit": line_content_starts_hwpunit,
            "line_wrap_policies": target_lines.iter()
                .map(|line| line.line_wrap_policy.clone())
                .collect::<Vec<_>>(),
            "squeezed_ranges_utf16": target_lines.iter()
                .map(|line| line.squeeze_range_utf16.clone())
                .collect::<Vec<_>>(),
            "squeeze_natural_widths_hwpunit": target_lines.iter()
                .map(|line| line.squeeze_natural_width_hwpunit)
                .collect::<Vec<_>>(),
            "squeeze_adjustments_hwpunit": target_lines.iter()
                .map(|line| line.squeeze_adjustment_hwpunit)
                .collect::<Vec<_>>(),
            "line_bboxes": target_lines.iter().map(|line| line.bbox.clone()).collect::<Vec<_>>(),
            "page_index": target_lines.first().and_then(|line| line.page_index),
            "column_index": null,
            "diagnostics": {
                "unit": "px",
                "timing_ms": started_at.elapsed().as_secs_f64() * 1000.0
            }
        })
    );
    Ok(())
}

fn measure_line_content_starts_hwpunit(
    lines: &[LineOverlay],
    text_runs: &[TextRunOverlay],
    content_start_utf16: Option<usize>,
) -> Vec<i64> {
    lines
        .iter()
        .map(|line| {
            let mut runs = text_runs
                .iter()
                .filter(|run| {
                    run.page_index == line.page_index
                        && run.section_index == line.section_index
                        && run.paragraph_index == line.paragraph_index
                        && run.cell_context == line.cell_context
                        && run.line_index == line.line_index
                })
                .collect::<Vec<_>>();
            runs.sort_by_key(|run| run.text_range_utf16.first().copied().unwrap_or(usize::MAX));
            let joined = runs.iter().map(|run| run.text.as_str()).collect::<String>();
            let content_offset_utf16 = if line.line_index == 0 {
                content_start_utf16.unwrap_or_else(|| leading_whitespace_utf16(&joined))
            } else {
                leading_whitespace_utf16(&joined)
            };
            px_to_hwpunit(glyph_x_px_at_utf16_offset(&runs, content_offset_utf16))
        })
        .collect()
}

fn leading_whitespace_utf16(text: &str) -> usize {
    text.chars()
        .take_while(|character| character.is_whitespace())
        .map(char::len_utf16)
        .sum()
}

fn glyph_x_px_at_utf16_offset(runs: &[&TextRunOverlay], offset_utf16: usize) -> f64 {
    let mut consumed = 0usize;
    for (index, run) in runs.iter().enumerate() {
        let run_len = run.text.encode_utf16().count();
        if offset_utf16 < consumed + run_len || index + 1 == runs.len() {
            let local_offset = offset_utf16.saturating_sub(consumed).min(run_len);
            let run_x = bbox_x_px(&run.bbox);
            return run
                .positions
                .get(local_offset)
                .map(|position| run_x + position)
                .unwrap_or(run_x);
        }
        consumed += run_len;
    }
    runs.last().map(|run| bbox_x_px(&run.bbox)).unwrap_or(0.0)
}

fn px_to_hwpunit(value: f64) -> i64 {
    (value * 75.0).round() as i64
}

fn measure_text_run(
    source_path: PathBuf,
    target: ParagraphTarget,
    range_utf16: Vec<usize>,
) -> Result<(), Box<dyn std::error::Error>> {
    let started_at = Instant::now();
    if range_utf16.len() != 2 || range_utf16[1] < range_utf16[0] {
        return Err(format!("invalid range_utf16: {:?}", range_utf16).into());
    }
    let render = render_detail(&source_path)?;
    let target_lines = filter_target_lines(&render.lines, &target);
    if target_lines.is_empty() {
        return Err(format!("target paragraph was not found: {:?}", target).into());
    }
    let first_line = target_lines
        .first()
        .ok_or("target paragraph was not found after filtering")?;
    let section_index = first_line.section_index;
    let paragraph_index = first_line.paragraph_index;
    let cell_context = first_line.cell_context.clone();
    let start = range_utf16[0];
    let end = range_utf16[1];
    let mut matched_runs: Vec<TextRunOverlay> = render
        .text_runs
        .into_iter()
        .filter(|run| {
            run.section_index == section_index
                && run.paragraph_index == paragraph_index
                && run.cell_context == cell_context
        })
        .filter(|run| {
            if run.text_range_utf16.len() != 2 {
                return false;
            }
            run.text_range_utf16[1] > start && run.text_range_utf16[0] < end
        })
        .collect();
    matched_runs.sort_by_key(|run| run.text_range_utf16.first().copied().unwrap_or(usize::MAX));
    if matched_runs.is_empty() {
        return Err(format!(
            "target text run was not found: {:?} {:?}",
            target, range_utf16
        )
        .into());
    }
    let text = slice_joined_text(&matched_runs, start, end);
    let width_px = matched_runs
        .iter()
        .map(|run| clipped_text_run_width_px(run, start, end))
        .sum::<f64>();
    let positions = merge_clipped_positions(&matched_runs, start, end);
    let page_index = matched_runs.first().and_then(|run| run.page_index);
    let line_index = matched_runs.first().map(|run| run.line_index);
    println!(
        "{}",
        json!({
            "backend": "rhwp_layer",
            "status": "ok",
            "target": target,
            "text": text,
            "range_utf16": range_utf16,
            "text_run_width_px": width_px,
            "glyph_positions_px": positions,
            "page_index": page_index,
            "line_index": line_index,
            "line_bbox": matched_runs.first().map(|run| run.line_bbox.clone()),
            "run_bboxes": matched_runs.iter().map(|run| run.bbox.clone()).collect::<Vec<_>>(),
            "diagnostics": {
                "unit": "px",
                "timing_ms": started_at.elapsed().as_secs_f64() * 1000.0
            }
        })
    );
    Ok(())
}

fn fit_spacing_candidates(
    source_path: PathBuf,
    target: ParagraphTarget,
    candidate_spacings: Vec<i32>,
    target_line_count: usize,
) -> Result<(), Box<dyn std::error::Error>> {
    let _ = (source_path, target, candidate_spacings, target_line_count);
    Err("fit_spacing_candidates is handled by the Python hwp-pretext orchestrator".into())
}

struct RenderDetail {
    lines: Vec<LineOverlay>,
    text_runs: Vec<TextRunOverlay>,
}

fn render_detail(source_path: &PathBuf) -> Result<RenderDetail, Box<dyn std::error::Error>> {
    let core = load_core(source_path)?;
    let mut lines = Vec::new();
    let mut text_runs = Vec::new();
    for page_index in 0..core.page_count() {
        let layer_json = core
            .get_page_layer_tree_native(page_index)
            .map_err(|err| format!("render page layer failed: {err}"))?;
        let layer: Value = serde_json::from_str(&layer_json)?;
        let detail = extract_layout_overlays(&layer, page_index as usize);
        lines.extend(detail.lines);
        text_runs.extend(detail.text_runs);
    }
    Ok(RenderDetail { lines, text_runs })
}

fn load_core(source_path: &PathBuf) -> Result<rhwp::DocumentCore, Box<dyn std::error::Error>> {
    let data = std::fs::read(source_path)?;
    let core = rhwp::DocumentCore::from_bytes(&data)
        .map_err(|err| format!("parse document failed: {err}"))?;
    Ok(core)
}

fn filter_target_lines(lines: &[LineOverlay], target: &ParagraphTarget) -> Vec<LineOverlay> {
    lines
        .iter()
        .filter(|line| {
            if let Some(section_index) = target.section_index {
                if line.section_index != Some(section_index) {
                    return false;
                }
            }
            if let Some(paragraph_index) = target.paragraph_index {
                if line.paragraph_index != Some(paragraph_index) {
                    return false;
                }
                // Paragraph targets address body-flow paragraphs. Cell paragraphs carry a
                // separate identity so a repeated raw paraIndex cannot hijack measurement.
                if line.cell_context.is_some() {
                    return false;
                }
            }
            if let Some(json_path) = &target.json_path {
                if line.json_path.as_ref() != Some(json_path) {
                    return false;
                }
            }
            if let Some(target_text) = &target.target_text {
                let line_text = line.text.trim();
                let target_text = target_text.trim();
                if line_text.is_empty()
                    || (line_text != target_text && !target_text.contains(line_text))
                {
                    return false;
                }
            }
            true
        })
        .cloned()
        .collect()
}

fn extract_line_overlays(layer: &Value, page_index: usize) -> Vec<LineOverlay> {
    extract_layout_overlays(layer, page_index).lines
}

fn extract_layout_overlays(layer: &Value, page_index: usize) -> RenderDetail {
    let mut state = ExtractState::default();
    if let Some(root) = layer.get("root") {
        walk_layer_node(root, &mut state);
    }
    for line in &mut state.lines {
        line.page_index = Some(page_index);
    }
    for run in &mut state.text_runs {
        run.page_index = Some(page_index);
    }
    RenderDetail {
        lines: state.lines,
        text_runs: state.text_runs,
    }
}

fn walk_layer_node(node: &Value, state: &mut ExtractState) {
    let previous_section = state.current_section;
    let previous_para = state.current_para;
    let previous_line_bbox = state.current_line_bbox.clone();
    let previous_line_metadata = state.current_line_metadata.clone();
    if let Some(group_kind) = node.get("groupKind") {
        if let Some(section_index) = group_kind.get("sectionIndex").and_then(Value::as_u64) {
            state.current_section = Some(section_index as usize);
        }
        if let Some(para_index) = group_kind.get("paraIndex").and_then(Value::as_u64) {
            state.current_para = Some(para_index as usize);
        }
        if group_kind.get("kind").and_then(Value::as_str) == Some("textLine") {
            state.current_line_bbox = node.get("bounds").cloned();
            state.current_line_metadata = Some(LineSqueezeMetadata {
                line_wrap_policy: group_kind
                    .get("lineWrapPolicy")
                    .and_then(Value::as_str)
                    .map(str::to_string),
                range_utf16: group_kind
                    .get("squeezeRangeUtf16")
                    .and_then(Value::as_array)
                    .map(|values| {
                        values
                            .iter()
                            .filter_map(Value::as_u64)
                            .map(|value| value as usize)
                            .collect()
                    }),
                natural_width_hwpunit: group_kind
                    .get("squeezeNaturalWidthHwpunit")
                    .and_then(Value::as_i64),
                adjustment_hwpunit: group_kind
                    .get("squeezeAdjustmentHwpunit")
                    .and_then(Value::as_i64),
            });
        }
    }
    match node.get("kind").and_then(Value::as_str) {
        Some("leaf") => {
            if let Some(ops) = node.get("ops").and_then(Value::as_array) {
                for op in ops {
                    if op.get("type").and_then(Value::as_str) == Some("textRun") {
                        push_text_run(op, state);
                    }
                }
            }
        }
        Some("clipRect") => {
            if let Some(child) = node.get("child") {
                walk_layer_node(child, state);
            }
        }
        _ => {
            if let Some(children) = node.get("children").and_then(Value::as_array) {
                for child in children {
                    walk_layer_node(child, state);
                }
            }
        }
    }
    state.current_section = previous_section;
    state.current_para = previous_para;
    state.current_line_bbox = previous_line_bbox;
    state.current_line_metadata = previous_line_metadata;
}

fn push_text_run(op: &Value, state: &mut ExtractState) {
    let Some(text) = op.get("text").and_then(Value::as_str) else {
        return;
    };
    let run_section = op
        .get("sectionIndex")
        .and_then(Value::as_u64)
        .map(|value| value as usize);
    let run_para = op
        .get("paraIndex")
        .and_then(Value::as_u64)
        .map(|value| value as usize);
    let Some(section_index) = run_section.or(state.current_section) else {
        return;
    };
    let Some(paragraph_index) = run_para.or(state.current_para) else {
        return;
    };
    let cell_context = op
        .get("cellContext")
        .and_then(|value| serde_json::from_value::<CellContext>(value.clone()).ok());
    let key = ParagraphIdentity {
        section_index,
        paragraph_index,
        cell_context: cell_context.clone(),
    };
    let start = op
        .get("charStart")
        .and_then(Value::as_u64)
        .map(|value| value as usize)
        .unwrap_or_else(|| *state.char_offsets.get(&key).unwrap_or(&0));
    let len = text.encode_utf16().count();
    let end = start + len;
    state.char_offsets.insert(key.clone(), end);
    let line_bbox = state
        .current_line_bbox
        .clone()
        .or_else(|| op.get("bbox").cloned())
        .unwrap_or_else(|| json!({}));
    let run_bbox = op.get("bbox").cloned().unwrap_or_else(|| line_bbox.clone());
    let line_metadata = state.current_line_metadata.clone().unwrap_or_default();
    let positions = op
        .get("positions")
        .and_then(Value::as_array)
        .map(|items| items.iter().filter_map(Value::as_f64).collect::<Vec<_>>())
        .unwrap_or_default();
    if let Some(existing) = state.lines.iter_mut().find(|line| {
        line.section_index == Some(section_index)
            && line.paragraph_index == Some(paragraph_index)
            && line.cell_context == cell_context
            && same_line_bbox(&line.bbox, &line_bbox)
    }) {
        existing.text.push_str(text);
        if existing.text_range_utf16.len() == 2 {
            existing.text_range_utf16[0] = existing.text_range_utf16[0].min(start);
            existing.text_range_utf16[1] = existing.text_range_utf16[1].max(end);
        }
        state.text_runs.push(TextRunOverlay {
            page_index: None,
            section_index: Some(section_index),
            paragraph_index: Some(paragraph_index),
            cell_context: cell_context.clone(),
            line_index: existing.line_index,
            bbox: run_bbox,
            line_bbox,
            text_range_utf16: vec![start, end],
            text: text.to_string(),
            positions,
        });
        return;
    }
    let line_index = *state.line_counts.get(&key).unwrap_or(&0);
    state.line_counts.insert(key.clone(), line_index + 1);
    state.lines.push(LineOverlay {
        preview_id: None,
        json_path: None,
        paragraph_id: Some(paragraph_identity_id(&key)),
        page_index: None,
        section_index: Some(section_index),
        paragraph_index: Some(paragraph_index),
        cell_context: cell_context.clone(),
        line_index,
        bbox: line_bbox.clone(),
        text_range_utf16: vec![start, end],
        text: text.to_string(),
        line_wrap_policy: line_metadata.line_wrap_policy,
        squeeze_range_utf16: line_metadata.range_utf16,
        squeeze_natural_width_hwpunit: line_metadata.natural_width_hwpunit,
        squeeze_adjustment_hwpunit: line_metadata.adjustment_hwpunit,
    });
    state.text_runs.push(TextRunOverlay {
        page_index: None,
        section_index: Some(section_index),
        paragraph_index: Some(paragraph_index),
        cell_context,
        line_index,
        bbox: run_bbox,
        line_bbox,
        text_range_utf16: vec![start, end],
        text: text.to_string(),
        positions,
    });
}

fn paragraph_identity_id(identity: &ParagraphIdentity) -> String {
    let Some(cell_context) = &identity.cell_context else {
        return format!("s{}-p{}", identity.section_index, identity.paragraph_index);
    };
    let path = cell_context
        .cell_path
        .iter()
        .map(|entry| {
            format!(
                "c{}-i{}-p{}",
                entry.control_index, entry.cell_index, entry.cell_para_index
            )
        })
        .collect::<Vec<_>>()
        .join("_");
    format!(
        "s{}-p{}-cell-{}",
        identity.section_index, cell_context.parent_para_index, path
    )
}

fn same_line_bbox(left: &Value, right: &Value) -> bool {
    let ly = left.get("y").and_then(Value::as_f64).unwrap_or(-1.0);
    let ry = right.get("y").and_then(Value::as_f64).unwrap_or(-2.0);
    let lh = left
        .get("height")
        .or_else(|| left.get("h"))
        .and_then(Value::as_f64)
        .unwrap_or(-1.0);
    let rh = right
        .get("height")
        .or_else(|| right.get("h"))
        .and_then(Value::as_f64)
        .unwrap_or(-2.0);
    (ly - ry).abs() < 0.01 && (lh - rh).abs() < 0.01
}

fn bbox_width_px(bbox: &Value) -> f64 {
    bbox.get("width")
        .or_else(|| bbox.get("w"))
        .and_then(Value::as_f64)
        .unwrap_or(0.0)
}

fn bbox_x_px(bbox: &Value) -> f64 {
    bbox.get("x").and_then(Value::as_f64).unwrap_or(0.0)
}

fn text_run_width_px(run: &TextRunOverlay) -> f64 {
    let positions_width = match (run.positions.first(), run.positions.last()) {
        (Some(first), Some(last)) => Some(last - first),
        _ => None,
    };
    positions_width.unwrap_or_else(|| bbox_width_px(&run.bbox))
}

fn clipped_text_run_width_px(run: &TextRunOverlay, start: usize, end: usize) -> f64 {
    if run.text_range_utf16.len() != 2 {
        return text_run_width_px(run);
    }
    let run_start = run.text_range_utf16[0];
    let run_end = run.text_range_utf16[1];
    let local_start = start.saturating_sub(run_start).min(run_end - run_start);
    let local_end = end
        .min(run_end)
        .saturating_sub(run_start)
        .min(run_end - run_start);
    if local_end <= local_start {
        return 0.0;
    }
    if run.positions.len() > local_end {
        return run.positions[local_end] - run.positions[local_start];
    }
    let total_units = (run_end - run_start).max(1) as f64;
    text_run_width_px(run) * ((local_end - local_start) as f64 / total_units)
}

fn merge_clipped_positions(runs: &[TextRunOverlay], start: usize, end: usize) -> Vec<f64> {
    let mut positions = Vec::new();
    let mut offset = 0.0;
    for run in runs {
        if run.text_range_utf16.len() != 2 {
            continue;
        }
        let run_start = run.text_range_utf16[0];
        let run_end = run.text_range_utf16[1];
        let local_start = start.saturating_sub(run_start).min(run_end - run_start);
        let local_end = end
            .min(run_end)
            .saturating_sub(run_start)
            .min(run_end - run_start);
        if local_end <= local_start {
            continue;
        }
        if run.positions.len() > local_end {
            let first = run.positions[local_start];
            for position in &run.positions[local_start..=local_end] {
                let normalized = offset + (*position - first);
                if positions
                    .last()
                    .map(|previous: &f64| (*previous - normalized).abs() >= 0.01)
                    .unwrap_or(true)
                {
                    positions.push(normalized);
                }
            }
            offset += run.positions[local_end] - first;
            continue;
        }
        if positions.is_empty() {
            positions.push(offset);
        }
        offset += clipped_text_run_width_px(run, start, end);
        positions.push(offset);
    }
    positions
}

fn slice_joined_text(runs: &[TextRunOverlay], start: usize, end: usize) -> String {
    let mut text = String::new();
    for run in runs {
        if run.text_range_utf16.len() != 2 {
            continue;
        }
        let run_start = run.text_range_utf16[0];
        let run_end = run.text_range_utf16[1];
        let local_start = start.saturating_sub(run_start);
        let local_end = end.min(run_end).saturating_sub(run_start);
        if local_end <= local_start {
            continue;
        }
        text.push_str(&slice_utf16(&run.text, local_start, local_end));
    }
    text
}

fn slice_utf16(text: &str, start: usize, end: usize) -> String {
    let units = text.encode_utf16().collect::<Vec<_>>();
    let bounded_start = start.min(units.len());
    let bounded_end = end.min(units.len()).max(bounded_start);
    String::from_utf16_lossy(&units[bounded_start..bounded_end])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text_run(line_index: usize, text: &str, x: f64) -> TextRunOverlay {
        TextRunOverlay {
            page_index: Some(0),
            section_index: Some(0),
            paragraph_index: Some(0),
            cell_context: None,
            line_index,
            bbox: json!({"x": x, "width": 30.0}),
            line_bbox: json!({"x": x, "width": 30.0}),
            text_range_utf16: vec![],
            text: text.to_string(),
            positions: vec![0.0, 10.0, 20.0, 30.0],
        }
    }

    fn line(line_index: usize, text: &str) -> LineOverlay {
        LineOverlay {
            preview_id: None,
            json_path: None,
            paragraph_id: None,
            page_index: Some(0),
            section_index: Some(0),
            paragraph_index: Some(0),
            cell_context: None,
            line_index,
            bbox: json!({}),
            text_range_utf16: vec![],
            text: text.to_string(),
            line_wrap_policy: None,
            squeeze_range_utf16: None,
            squeeze_natural_width_hwpunit: None,
            squeeze_adjustment_hwpunit: None,
        }
    }

    #[test]
    fn extracts_squeeze_metadata_from_text_line_group() {
        let layer = json!({
            "root": {
                "kind": "group",
                "groupKind": {
                    "kind": "textLine",
                    "sectionIndex": 0,
                    "paraIndex": 0,
                    "lineWrapPolicy": "SQUEEZE",
                    "squeezeRangeUtf16": [5, 6],
                    "squeezeNaturalWidthHwpunit": 321,
                    "squeezeAdjustmentHwpunit": 123
                },
                "bounds": {"x": 10.0, "y": 20.0, "width": 40.0, "height": 12.0},
                "children": [{
                    "kind": "leaf",
                    "ops": [{
                        "type": "textRun",
                        "text": "ABCDE.",
                        "sectionIndex": 0,
                        "paraIndex": 0,
                        "charStart": 0,
                        "bbox": {"x": 10.0, "y": 20.0, "width": 40.0, "height": 12.0},
                        "positions": [0.0, 8.0, 16.0, 24.0, 32.0, 37.0, 40.0]
                    }]
                }]
            }
        });

        let detail = extract_layout_overlays(&layer, 0);

        assert_eq!(detail.lines.len(), 1);
        assert_eq!(detail.lines[0].line_wrap_policy.as_deref(), Some("SQUEEZE"));
        assert_eq!(detail.lines[0].squeeze_range_utf16, Some(vec![5, 6]));
        assert_eq!(detail.lines[0].squeeze_natural_width_hwpunit, Some(321));
        assert_eq!(detail.lines[0].squeeze_adjustment_hwpunit, Some(123));
    }

    #[test]
    fn measures_body_glyph_after_prefix_and_wrapped_line_from_rhwp_positions() {
        let lines = vec![line(0, " ◦ 본문"), line(1, "계속")];
        let runs = vec![
            text_run(0, " ◦ ", 100.0),
            text_run(0, "본문", 130.0),
            text_run(1, "계속", 130.0),
        ];

        assert_eq!(
            measure_line_content_starts_hwpunit(&lines, &runs, Some(3)),
            vec![9750, 9750]
        );
    }

    #[test]
    fn keeps_body_and_cell_paragraphs_with_same_raw_index_separate() {
        let layer = json!({
            "root": {
                "kind": "group",
                "groupKind": {"sectionIndex": 0, "paraIndex": 0},
                "children": [{
                    "kind": "leaf",
                    "ops": [
                        {
                            "type": "textRun",
                            "text": "body",
                            "bbox": {"x": 10.0, "y": 10.0, "width": 40.0, "height": 10.0}
                        },
                        {
                            "type": "textRun",
                            "text": "cell",
                            "bbox": {"x": 10.0, "y": 100.0, "width": 40.0, "height": 10.0},
                            "cellContext": {
                                "parentParaIndex": 7,
                                "cellPath": [{
                                    "controlIndex": 1,
                                    "cellIndex": 2,
                                    "cellParaIndex": 0,
                                    "textDirection": 0
                                }]
                            }
                        }
                    ]
                }]
            }
        });

        let detail = extract_layout_overlays(&layer, 0);

        assert_eq!(detail.lines.len(), 2);
        assert_eq!(detail.lines[0].paragraph_id.as_deref(), Some("s0-p0"));
        assert_eq!(detail.lines[0].text_range_utf16, vec![0, 4]);
        assert!(detail.lines[0].cell_context.is_none());
        assert_eq!(
            detail.lines[1].paragraph_id.as_deref(),
            Some("s0-p7-cell-c1-i2-p0")
        );
        assert_eq!(detail.lines[1].text_range_utf16, vec![0, 4]);
        assert!(detail.lines[1].cell_context.is_some());
        assert_eq!(
            filter_target_lines(
                &detail.lines,
                &ParagraphTarget {
                    section_index: Some(0),
                    paragraph_index: Some(0),
                    json_path: None,
                    target_text: None,
                    content_start_utf16: None,
                }
            )
            .len(),
            1
        );
    }
}
