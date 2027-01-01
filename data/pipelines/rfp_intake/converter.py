"""PDF -> Markdown conversion — the very first step for every uploaded
RFP, before any agent (classifier included) ever sees the document
(§3 of the briefing: "Convierte PDF a Markdown con MarkItDown ... antes de
enviar el documento a cualquier agente.").
"""

from __future__ import annotations

from pathlib import Path

from markitdown import MarkItDown

_converter = MarkItDown()


class PdfConversionError(RuntimeError):
    """The uploaded file could not be converted to Markdown at all (not a
    readable PDF, corrupted, password-protected, etc.) — distinct from a
    successfully-converted document the classifier later rejects."""


def pdf_to_markdown(pdf_path: str | Path) -> str:
    path = Path(pdf_path)
    if not path.is_file():
        raise PdfConversionError(f"No such file: {path}")
    try:
        result = _converter.convert(str(path))
    except Exception as exc:  # MarkItDown raises its own exception hierarchy
        raise PdfConversionError(f"MarkItDown could not convert {path.name}: {exc}") from exc

    text = (result.text_content or "").strip()
    if not text:
        raise PdfConversionError(f"MarkItDown produced empty output for {path.name}")
    return text
