import io
from typing import Iterable, Optional

import docx
from pypdf import PdfReader

SUPPORTED_EXTENSIONS = {"txt", "md", "pdf", "docx"}

EXTENSION_ALIASES = {
    "markdown": "md",
    "text": "txt",
}


class DocumentExtractionError(ValueError):
    """Raised when an uploaded document is unsupported, malformed, or yields no extractable text."""


def normalize_file_extension(filename: Optional[str], explicit_type: Optional[str] = None) -> str:
    """Resolve and normalize the document extension from filename or explicit type."""
    ext = ""
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].strip().lower()
    if not ext and explicit_type:
        ext = explicit_type.strip().lower().lstrip(".")
    ext = EXTENSION_ALIASES.get(ext, ext)
    return ext


def validate_file_type(
    file_ext: str,
    allowed_extensions: Optional[Iterable[str]] = None,
) -> str:
    """Validate that the normalized file extension is supported and allowed."""
    normalized = EXTENSION_ALIASES.get(file_ext.strip().lower().lstrip("."), file_ext.strip().lower().lstrip("."))
    allowed = {e.strip().lower().lstrip(".") for e in (allowed_extensions or SUPPORTED_EXTENSIONS)}
    if not normalized or normalized not in SUPPORTED_EXTENSIONS or normalized not in allowed:
        raise DocumentExtractionError(
            f"Unsupported document format '{file_ext or 'unknown'}'. "
            f"Allowed formats: {', '.join(sorted(allowed))}."
        )
    return normalized


def _extract_plain_text(data: bytes) -> str:
    if b"\x00" in data:
        raise DocumentExtractionError("Text document appears to contain binary content.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise DocumentExtractionError("Unable to decode text document as UTF-8.") from exc


def _extract_pdf_text(data: bytes) -> str:
    if not data.startswith(b"%PDF-"):
        raise DocumentExtractionError("File does not have a valid PDF signature.")
    try:
        reader = PdfReader(io.BytesIO(data))
        pages_text = []
        for page in reader.pages:
            text = page.extract_text() or ""
            if text.strip():
                pages_text.append(text.strip())
        return "\n\n".join(pages_text)
    except DocumentExtractionError:
        raise
    except Exception as exc:
        raise DocumentExtractionError(f"Failed to parse PDF document: {exc}") from exc


def _extract_docx_text(data: bytes) -> str:
    if not data.startswith(b"PK\x03\x04"):
        raise DocumentExtractionError("File does not have a valid DOCX archive signature.")
    try:
        document = docx.Document(io.BytesIO(data))
        parts: list[str] = []
        for para in document.paragraphs:
            if para.text and para.text.strip():
                parts.append(para.text.strip())
        for table in document.tables:
            for row in table.rows:
                row_cells = [cell.text.strip() for cell in row.cells if cell.text and cell.text.strip()]
                if row_cells:
                    parts.append(" | ".join(row_cells))
        return "\n\n".join(parts)
    except DocumentExtractionError:
        raise
    except Exception as exc:
        raise DocumentExtractionError(f"Failed to parse DOCX document: {exc}") from exc


def extract_text_from_bytes(
    data: bytes,
    file_ext: str,
    allowed_extensions: Optional[Iterable[str]] = None,
) -> str:
    """Validate and extract plain text from supported document bytes."""
    if not data:
        raise DocumentExtractionError("Uploaded document is empty (0 bytes).")

    ext = validate_file_type(file_ext, allowed_extensions=allowed_extensions)

    if ext in ("txt", "md"):
        extracted = _extract_plain_text(data)
    elif ext == "pdf":
        extracted = _extract_pdf_text(data)
    elif ext == "docx":
        extracted = _extract_docx_text(data)
    else:
        raise DocumentExtractionError(f"Unsupported document format '{ext}'.")

    cleaned = extracted.strip()
    if not cleaned:
        raise DocumentExtractionError("Document contains no extractable text.")
    return cleaned
