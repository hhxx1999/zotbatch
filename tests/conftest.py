"""Shared pytest fixtures generating real minimal valid PDF files."""

from __future__ import annotations

from pathlib import Path

import pytest


def write_minimal_pdf(
    path: Path,
    text: str = "",
    *,
    title: str = "",
    author: str = "",
) -> Path:
    """Create a real, standards-compliant minimal PDF (supports ASCII text + Unicode metadata)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    from pypdf import PdfWriter

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)

    if text:
        # Embed a simple Helvetica content stream for ASCII lines so both pypdf & PyMuPDF extract text
        safe_lines = [
            ln.encode("ascii", errors="ignore").decode("ascii").replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            for ln in text.splitlines()
            if ln.strip()
        ]
        stream_cmds = ["BT", "/F1 12 Tf", "50 780 Td", "16 TL"]
        for idx, line in enumerate(safe_lines):
            if idx == 0:
                stream_cmds.append(f"({line}) Tj")
            else:
                stream_cmds.append(f"T* ({line}) Tj")
        stream_cmds.append("ET")
        stream_bytes = "\n".join(stream_cmds).encode("latin-1")

        from pypdf.generic import (
            DecodedStreamObject,
            DictionaryObject,
            NameObject,
        )

        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        content = DecodedStreamObject()
        content.set_data(stream_bytes)
        content_ref = writer._add_object(content)
        page[NameObject("/Contents")] = content_ref

    meta: dict[str, str] = {}
    if title:
        meta["/Title"] = title
    if author:
        meta["/Author"] = author
    if meta:
        writer.add_metadata(meta)

    with path.open("wb") as fh:
        writer.write(fh)
    return path


@pytest.fixture()
def sample_pdf_corpus(tmp_path: Path) -> Path:
    """Build a nested folder of realistic test PDFs."""
    root = tmp_path / "papers"
    # 1. English paper with DOI & arXiv
    p1 = write_minimal_pdf(
        root / "AI" / "Transformers" / "Attention_2017.pdf",
        text=(
            "Attention Is All You Need\n"
            "Ashish Vaswani, Noam Shazeer\n"
            "DOI: 10.48550/arXiv.1706.03762\n"
            "arXiv:1706.03762\n"
            "Published in NeurIPS 2017.\n"
        ),
        title="Attention Is All You Need",
        author="Ashish Vaswani; Noam Shazeer",
    )
    # 2. Exact byte-identical duplicate in another folder
    dup = root / "Inbox" / "copy_of_attention.pdf"
    dup.parent.mkdir(parents=True, exist_ok=True)
    dup.write_bytes(p1.read_bytes())

    # 3. Chinese thesis with embedded Unicode metadata (no DOI)
    write_minimal_pdf(
        root / "Chinese" / "2024_深度强化学习控制研究.pdf",
        text="Master's Thesis 2024\nTsinghua University\nDeep Reinforcement Learning Control\n",
        title="基于深度强化学习的非线性系统控制研究",
        author="张伟",
    )

    # 4. Scanned blank-text PDF
    write_minimal_pdf(
        root / "Scanned" / "scan_001.pdf",
        text="",
    )

    return root
