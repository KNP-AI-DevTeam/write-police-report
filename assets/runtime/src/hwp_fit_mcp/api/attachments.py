"""Session-scoped attachments for the interactive editor."""

from __future__ import annotations

import re
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from hwp_fit_mcp.api.session_store import EditorSession
from hwp_fit_mcp.api.transient_attachments import (
    REATTACH_SOURCE_MESSAGE,
    TransientAttachment,
    cleanup_transient_attachments,
    delete_transient_attachment,
    get_transient_attachment,
    link_transient_attachments_to_session,
    list_transient_attachments,
    merge_transient_attachment_metadata,
    put_transient_attachment,
    update_transient_attachment,
)
from hwp_fit_mcp.parser.hwp_sidecar_parser import extract_hwp_text_with_sidecar

SUPPORTED_TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json"}
SUPPORTED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
MAX_ATTACHMENT_COUNT = 5
MAX_ATTACHMENT_SIZE_BYTES = 10 * 1024 * 1024
MAX_EXTRACTED_ATTACHMENT_TEXT_CHARS = 200_000
CHUNK_SIZE = 900
CHUNK_OVERLAP = 120


@dataclass(frozen=True)
class AttachmentRecord:
    attachment_id: str
    filename: str
    size_bytes: int
    content_type: str | None
    extract_status: str
    warnings: list[str]
    stored_path: str
    text_path: str | None
    created_at: str
    is_truncated: bool = False
    original_text_chars: int = 0
    used_text_chars: int = 0
    owner_user_id: str = ""
    tenant_id: str = "local_tenant"
    extracted_text: str = ""
    metadata: dict | None = None


def save_attachment(
    session: EditorSession,
    *,
    filename: str,
    content: bytes,
    content_type: str | None = None,
    extract_immediately: bool = True,
    owner_user_id: str = "",
    tenant_id: str = "local_tenant",
) -> AttachmentRecord:
    if not content:
        raise ValueError("첨부 파일이 비어 있어요. 내용을 확인한 뒤 다시 올려 주세요.")
    return _put_attachment(
        filename=filename,
        content=content,
        content_type=content_type,
        extract_immediately=extract_immediately,
        owner_user_id=owner_user_id,
        tenant_id=tenant_id,
        scope="chat",
        session_id=session.session_id,
    )


def stage_attachment(
    *,
    staging_root: Path,
    filename: str,
    content: bytes,
    content_type: str | None = None,
    extract_immediately: bool = True,
    owner_user_id: str = "",
    tenant_id: str = "local_tenant",
) -> AttachmentRecord:
    _ = staging_root
    return _put_attachment(
        filename=filename,
        content=content,
        content_type=content_type,
        extract_immediately=extract_immediately,
        owner_user_id=owner_user_id,
        tenant_id=tenant_id,
        scope="entry",
    )


def get_staged_attachment(*, staging_root: Path, attachment_id: str) -> AttachmentRecord:
    _ = staging_root
    return _record_from_transient(get_transient_attachment(attachment_id))


def cleanup_stale_staged_attachments(
    *,
    staging_root: Path,
    older_than: datetime,
) -> int:
    _ = staging_root
    return cleanup_transient_attachments(older_than=older_than)


def extract_attachment_from_root(root: Path, attachment_id: str) -> AttachmentRecord:
    _ = root
    return _extract_attachment_record(_record_from_transient(get_transient_attachment(attachment_id)))


def promote_staged_attachments(
    session: EditorSession,
    *,
    staging_root: Path,
    attachment_ids: list[str],
    owner_user_id: str = "",
    tenant_id: str = "local_tenant",
) -> list[AttachmentRecord]:
    _ = staging_root
    return [
        _record_from_transient(record)
        for record in link_transient_attachments_to_session(
            attachment_ids=attachment_ids,
            session_id=session.session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
        )
    ]


def _put_attachment(
    *,
    filename: str,
    content: bytes,
    content_type: str | None = None,
    extract_immediately: bool = True,
    owner_user_id: str = "",
    tenant_id: str = "local_tenant",
    scope: str,
    session_id: str = "",
) -> AttachmentRecord:
    if not content:
        raise ValueError("첨부 파일이 비어 있어요. 내용을 확인한 뒤 다시 올려 주세요.")
    if len(content) > MAX_ATTACHMENT_SIZE_BYTES:
        raise ValueError(
            f"첨부 파일은 {MAX_ATTACHMENT_SIZE_BYTES // (1024 * 1024)}MB까지 올릴 수 있어요."
        )
    display_name = _display_filename(filename) or "attachment"
    record = _record_from_transient(
        put_transient_attachment(
            filename=display_name,
            content=content,
            content_type=content_type,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            scope=scope,
            session_id=session_id,
        )
    )
    if extract_immediately:
        return _extract_attachment_record(record)
    return record


def list_attachments(session: EditorSession) -> list[AttachmentRecord]:
    return [
        _record_from_transient(record)
        for record in list_transient_attachments(
            session_id=session.session_id,
            scopes={"chat", "entry"},
        )
    ]


def get_attachment(session: EditorSession, attachment_id: str) -> AttachmentRecord:
    record = get_transient_attachment(attachment_id)
    if record.session_id != session.session_id:
        raise FileNotFoundError(REATTACH_SOURCE_MESSAGE)
    return _record_from_transient(record)


def delete_attachment(session: EditorSession, attachment_id: str) -> None:
    _ = get_attachment(session, attachment_id)
    delete_transient_attachment(attachment_id)


def search_attachment_snippets(
    session: EditorSession,
    *,
    attachment_ids: list[str],
    query: str,
    limit: int = 3,
) -> list[str]:
    query_tokens = _tokenize(query)
    candidates: list[tuple[int, str, str]] = []
    for attachment_id in attachment_ids:
        record = get_attachment(session, attachment_id)
        text = attachment_text(record).strip()
        if not text:
            continue
        for chunk in _chunks(text):
            score = _score_chunk(chunk, query_tokens)
            if score > 0:
                candidates.append((score, record.filename, chunk))
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [f"{filename}: {chunk}" for _score, filename, chunk in candidates[:limit]]


def attachment_content(record: AttachmentRecord) -> bytes:
    return get_transient_attachment(record.attachment_id).content


def attachment_text(record: AttachmentRecord) -> str:
    return get_transient_attachment(record.attachment_id).extracted_text


def bounded_attachment_text(
    record: AttachmentRecord,
    *,
    limit: int = MAX_EXTRACTED_ATTACHMENT_TEXT_CHARS,
) -> tuple[str, int, bool]:
    text = attachment_text(record)
    original_char_count = len(text)
    if original_char_count <= limit:
        return text, original_char_count, False
    return text[:limit], original_char_count, True


def attachment_metadata(record: AttachmentRecord) -> dict:
    return dict(get_transient_attachment(record.attachment_id).metadata)


def update_attachment_metadata(record: AttachmentRecord, metadata: dict) -> AttachmentRecord:
    return _record_from_transient(
        merge_transient_attachment_metadata(record.attachment_id, metadata)
    )


def materialize_attachment_to_temp(record: AttachmentRecord, temp_root: Path) -> Path:
    suffix = Path(record.filename).suffix.lower() or ".bin"
    safe_stem = _safe_filename(Path(record.filename).stem) or record.attachment_id
    target = temp_root / f"{safe_stem}-{record.attachment_id}{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(attachment_content(record))
    return target


def _extract_attachment_record(record: AttachmentRecord) -> AttachmentRecord:
    warnings: list[str] = []
    extracted_text = _extract_text_from_bytes(
        filename=record.filename,
        content=attachment_content(record),
        warnings=warnings,
    )
    original_text_chars = len(extracted_text)
    used_text_chars = len(extracted_text)
    extract_status = "unsupported"
    if extracted_text.strip():
        extract_status = "ready"
    elif warnings:
        extract_status = "failed"
    return _record_from_transient(
        update_transient_attachment(
            record.attachment_id,
            extracted_text=extracted_text,
            extract_status=extract_status,
            warnings=warnings,
            is_truncated=False,
            original_text_chars=original_text_chars,
            used_text_chars=used_text_chars,
        )
    )


def _extract_text_from_bytes(
    *,
    filename: str,
    content: bytes,
    warnings: list[str],
) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        return ""
    safe_name = _safe_filename(filename) or f"attachment-{uuid.uuid4().hex[:12]}{suffix}"
    with tempfile.TemporaryDirectory(prefix="hwp-pretext-attachment-extract-") as temp_dir:
        path = Path(temp_dir) / safe_name
        path.write_bytes(content)
        return _extract_text(path, warnings)


def _record_from_transient(record: TransientAttachment) -> AttachmentRecord:
    return AttachmentRecord(
        attachment_id=record.attachment_id,
        filename=record.filename,
        size_bytes=record.size_bytes,
        content_type=record.content_type,
        extract_status=record.extract_status,
        warnings=list(record.warnings),
        stored_path=record.filename,
        text_path=None,
        created_at=record.created_at,
        is_truncated=record.is_truncated,
        original_text_chars=record.original_text_chars,
        used_text_chars=record.used_text_chars,
        owner_user_id=record.owner_user_id,
        tenant_id=record.tenant_id,
        extracted_text=record.extracted_text,
        metadata=dict(record.metadata),
    )


def _extract_text(path: Path, warnings: list[str]) -> str:
    suffix = path.suffix.lower()
    if suffix in SUPPORTED_IMAGE_SUFFIXES:
        return ""
    if suffix in SUPPORTED_TEXT_SUFFIXES:
        try:
            return path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            warnings.append("텍스트 인코딩을 읽지 못했어요. UTF-8 파일로 다시 올려 주세요.")
            return ""
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            warnings.append("PDF 텍스트 추출 모듈을 찾지 못했어요.")
            return ""
        try:
            reader = PdfReader(str(path))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
            if not text.strip():
                warnings.append("PDF에서 추출할 수 있는 텍스트를 찾지 못했어요.")
            return text
        except Exception as exc:
            warnings.append(f"PDF 텍스트를 읽지 못했어요: {exc}")
            return ""
    if suffix == ".hwpx":
        return _extract_hwpx_text(path, warnings)
    if suffix == ".hwp":
        return _extract_hwp_text(path, warnings)
    if suffix == ".docx":
        return _extract_docx_text(path, warnings)
    if suffix == ".pptx":
        return _extract_pptx_text(path, warnings)
    if suffix == ".xlsx":
        return _extract_xlsx_text(path, warnings)
    warnings.append(
        "이 파일 형식은 아직 내용 추출을 지원하지 않아요. "
        "파일은 참고 자료로만 보관됩니다."
    )
    return ""


def _extract_hwp_text(path: Path, warnings: list[str]) -> str:
    result = extract_hwp_text_with_sidecar(path)
    warnings.extend(result.warnings)
    return result.text


def _extract_docx_text(path: Path, warnings: list[str]) -> str:
    try:
        with ZipFile(path) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
    except BadZipFile:
        warnings.append("DOCX 파일 구조를 읽지 못했어요. 파일이 손상되지 않았는지 확인해 주세요.")
        return ""
    except KeyError:
        warnings.append("DOCX 본문 파일을 찾지 못했어요.")
        return ""
    except ElementTree.ParseError as exc:
        warnings.append(f"DOCX XML을 읽지 못했어요: {exc}")
        return ""

    text = _office_paragraph_text(root)
    if not text.strip():
        warnings.append("DOCX에서 추출할 수 있는 텍스트를 찾지 못했어요.")
    return text


def _extract_pptx_text(path: Path, warnings: list[str]) -> str:
    try:
        with ZipFile(path) as archive:
            slide_names = sorted(
                (
                    name
                    for name in archive.namelist()
                    if name.startswith("ppt/slides/slide") and name.endswith(".xml")
                ),
                key=_office_part_sort_key,
            )
            slides: list[str] = []
            for slide_name in slide_names:
                root = ElementTree.fromstring(archive.read(slide_name))
                slide_text = _office_paragraph_text(root)
                if slide_text.strip():
                    slides.append(slide_text.strip())
    except BadZipFile:
        warnings.append("PPTX 파일 구조를 읽지 못했어요. 파일이 손상되지 않았는지 확인해 주세요.")
        return ""
    except ElementTree.ParseError as exc:
        warnings.append(f"PPTX XML을 읽지 못했어요: {exc}")
        return ""

    text = "\n\n".join(slides)
    if not text.strip():
        warnings.append("PPTX에서 추출할 수 있는 텍스트를 찾지 못했어요.")
    return text


def _extract_xlsx_text(path: Path, warnings: list[str]) -> str:
    try:
        with ZipFile(path) as archive:
            shared_strings = _xlsx_shared_strings(archive)
            sheet_names = sorted(
                (
                    name
                    for name in archive.namelist()
                    if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
                ),
                key=_office_part_sort_key,
            )
            rows: list[str] = []
            for sheet_name in sheet_names:
                root = ElementTree.fromstring(archive.read(sheet_name))
                for row in _elements_by_local_name(root, "row"):
                    cells = [
                        cell_text
                        for cell in _elements_by_local_name(row, "c")
                        if (cell_text := _xlsx_cell_text(cell, shared_strings)).strip()
                    ]
                    if cells:
                        rows.append(" | ".join(cells))
    except BadZipFile:
        warnings.append("XLSX 파일 구조를 읽지 못했어요. 파일이 손상되지 않았는지 확인해 주세요.")
        return ""
    except ElementTree.ParseError as exc:
        warnings.append(f"XLSX XML을 읽지 못했어요: {exc}")
        return ""

    text = "\n".join(rows)
    if not text.strip():
        warnings.append("XLSX에서 추출할 수 있는 텍스트를 찾지 못했어요.")
    return text


def _xlsx_shared_strings(archive: ZipFile) -> list[str]:
    try:
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings: list[str] = []
    for item in _elements_by_local_name(root, "si"):
        strings.append("".join(_office_text_parts(item)).strip())
    return strings


def _xlsx_cell_text(cell: ElementTree.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        return "".join(_office_text_parts(cell)).strip()
    value = next(iter(_elements_by_local_name(cell, "v")), None)
    if value is None or value.text is None:
        return ""
    raw_value = value.text.strip()
    if cell_type == "s":
        try:
            return shared_strings[int(raw_value)]
        except (ValueError, IndexError):
            return raw_value
    return raw_value


def _office_paragraph_text(root: ElementTree.Element) -> str:
    paragraphs: list[str] = []
    for paragraph in _elements_by_local_name(root, "p"):
        text = "".join(_office_text_parts(paragraph)).strip()
        if text:
            paragraphs.append(text)
    if paragraphs:
        return "\n".join(paragraphs)
    return "".join(_office_text_parts(root)).strip()


def _office_text_parts(root: ElementTree.Element) -> list[str]:
    parts: list[str] = []
    for element in root.iter():
        local_name = _local_name(element.tag)
        if local_name in {"t", "instrText"} and element.text:
            parts.append(element.text)
        elif local_name == "tab":
            parts.append("\t")
        elif local_name in {"br", "cr"}:
            parts.append("\n")
    return parts


def _office_part_sort_key(name: str) -> tuple[str, int]:
    match = re.search(r"(\d+)(?=\.xml$)", name)
    prefix = re.sub(r"\d+(?=\.xml$)", "", name)
    return (prefix, int(match.group(1)) if match else 0)


def _local_name(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _extract_hwpx_text(path: Path, warnings: list[str]) -> str:
    """Extract visible text from HWPX XML without invoking a layout renderer."""

    try:
        with ZipFile(path) as archive:
            section_names = sorted(
                name
                for name in archive.namelist()
                if name.startswith("Contents/section") and name.endswith(".xml")
            )
            blocks: list[str] = []
            for section_name in section_names:
                root = ElementTree.fromstring(archive.read(section_name))
                _append_hwpx_visible_blocks(root, blocks)
    except BadZipFile:
        warnings.append("HWPX 파일 구조를 읽지 못했어요. 파일이 손상되지 않았는지 확인해 주세요.")
        return ""
    except ElementTree.ParseError as exc:
        warnings.append(f"HWPX XML을 읽지 못했어요: {exc}")
        return ""
    except KeyError as exc:
        warnings.append(f"HWPX 본문 파일을 찾지 못했어요: {exc}")
        return ""

    if not blocks:
        warnings.append("HWPX에서 추출할 수 있는 본문 텍스트를 찾지 못했어요.")
        return ""
    return "\n".join(blocks)


def _append_hwpx_visible_blocks(
    element: ElementTree.Element,
    blocks: list[str],
    *,
    inside_table: bool = False,
) -> None:
    local_name = _local_name(element.tag)
    if local_name == "tbl":
        if not inside_table:
            table_text = _hwpx_table_text(element)
            if table_text:
                blocks.append(table_text)
        return
    if local_name == "p":
        if not inside_table:
            text = _hwpx_paragraph_direct_text(element).strip()
            if text:
                blocks.append(text)
        for child in element:
            _append_hwpx_visible_blocks(
                child,
                blocks,
                inside_table=inside_table,
            )
        return
    next_inside_table = inside_table or local_name == "tbl"
    for child in element:
        _append_hwpx_visible_blocks(
            child,
            blocks,
            inside_table=next_inside_table,
        )


def _hwpx_table_text(table: ElementTree.Element) -> str:
    rows: list[str] = []
    for row in _direct_children_by_local_name(table, "tr"):
        cells: list[str] = []
        for cell in _direct_children_by_local_name(row, "tc"):
            cell_parts = [
                text
                for paragraph in _elements_by_local_name(cell, "p")
                if (text := _hwpx_paragraph_direct_text(paragraph).strip())
            ]
            cells.append("\n".join(cell_parts))
        if any(cell.strip() for cell in cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _hwpx_paragraph_direct_text(paragraph: ElementTree.Element) -> str:
    parts: list[str] = []
    for run in _direct_children_by_local_name(paragraph, "run"):
        for child in run:
            if _local_name(child.tag) == "t":
                parts.append(_hwpx_text_node_content(child))
    return "".join(parts)


def _hwpx_text_node_content(text_node: ElementTree.Element) -> str:
    parts: list[str] = []
    if text_node.text:
        parts.append(text_node.text)
    for child in text_node:
        local_name = _local_name(child.tag)
        if local_name == "lineBreak":
            parts.append("\n")
        elif local_name == "tab":
            parts.append("\t")
        elif local_name == "nbSpace":
            parts.append("\u00a0")
        elif local_name == "fwSpace":
            parts.append("\u2007")
        elif child.text:
            parts.append(child.text)
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _direct_children_by_local_name(
    root: ElementTree.Element,
    local_name: str,
) -> list[ElementTree.Element]:
    return [child for child in root if _local_name(child.tag) == local_name]


def _elements_by_local_name(
    root: ElementTree.Element,
    local_name: str,
) -> list[ElementTree.Element]:
    suffix = f"}}{local_name}"
    return [
        element
        for element in root.iter()
        if element.tag == local_name or str(element.tag).endswith(suffix)
    ]


def _chunks(text: str) -> list[str]:
    normalized = re.sub(r"\s+", " ", text).strip()
    if not normalized:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(normalized):
        chunks.append(normalized[start : start + CHUNK_SIZE])
        start += max(1, CHUNK_SIZE - CHUNK_OVERLAP)
    return chunks


def _tokenize(text: str) -> set[str]:
    return {token.lower() for token in re.findall(r"[\w가-힣]{2,}", text)}


def _score_chunk(chunk: str, query_tokens: set[str]) -> int:
    chunk_tokens = _tokenize(chunk)
    if not query_tokens:
        return min(1, len(chunk_tokens))
    return len(query_tokens & chunk_tokens)


def _safe_filename(filename: str) -> str:
    name = _display_filename(filename)
    return re.sub(r"[^0-9A-Za-z가-힣._ -]+", "_", name).strip(" .")


def _display_filename(filename: str) -> str:
    name = Path(filename.strip()).name
    normalized = unicodedata.normalize("NFC", name)
    return "".join(char for char in normalized if char.isprintable()).strip(" .")
