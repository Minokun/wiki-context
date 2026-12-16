"""Report export utilities (Markdown & pure-stdlib OOXML .docx) for Deep Research reports."""

from __future__ import annotations

from typing import Any

from .ooxml_builder import (
    _format_citation_line,
    build_docx_report as _build_docx_report_impl,
    build_markdown_report as _build_markdown_report_impl,
)


def build_markdown_report(
    *,
    title: str,
    question: str = "",
    markdown: str,
    citations: list[dict[str, Any]] | None = None,
) -> str:
    """Assemble a standalone Markdown research report with structured reference appendix."""
    return _build_markdown_report_impl(
        title=title,
        question=question,
        markdown=markdown,
        citations=citations,
    )


def build_docx_report(
    *,
    title: str,
    question: str = "",
    markdown: str,
    citations: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a valid OOXML .docx binary document from a Markdown research report."""
    return _build_docx_report_impl(
        title=title,
        question=question,
        markdown=markdown,
        citations=citations,
    )


__all__ = ["_format_citation_line", "build_markdown_report", "build_docx_report"]
