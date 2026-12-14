"""Offline CNKI/Wanfang bibliography parsing and CLI contract tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zotbatch.cli import main
from zotbatch.providers_cn import parse_cnki_text, parse_ris, parse_wanfang_text

FIXTURES = Path(__file__).parent / "fixtures" / "cn"


@pytest.mark.parametrize(
    ("source", "filename", "expected"),
    [
        (
            "cnki",
            "cnki_sample.ris",
            [
                ("电化学二氧化碳捕集中的电极过程", ["张三", "李四"], "2024", "10.1000/cnki.2024.001"),
                ("绿色氨合成的催化路径", ["王五", "赵六"], "2023", "10.1000/cnki.2023.002"),
            ],
        ),
        (
            "wanfang",
            "wanfang_sample.ris",
            [
                ("二氧化碳电还原反应器设计", ["陈一", "刘二"], "2022", "10.1000/wanfang.2022.001"),
                ("电解水制氢系统的性能分析", ["孙甲", "周乙"], "2025", "10.1000/wanfang.2025.002"),
            ],
        ),
    ],
)
def test_parse_ris_two_records_per_source(source, filename, expected) -> None:
    candidates = parse_ris((FIXTURES / filename).read_text(encoding="utf-8"), source=source)
    assert len(candidates) == 2
    for candidate, (title, authors, year, doi) in zip(candidates, expected, strict=True):
        metadata = candidate.metadata
        assert metadata.title == title
        assert [author.full_name for author in metadata.authors] == authors
        assert metadata.year == year
        assert metadata.doi == doi
        assert metadata.source == source
        assert candidate.oa_status == "closed_or_unknown"
        assert "zotbatch:needs-pdf" in metadata.tags
        assert candidate.oa_pdf_url == ""
    if source == "cnki":
        assert candidates[0].metadata.publication == "电化学"
        assert candidates[0].metadata.volume == "30"
        assert candidates[0].metadata.issue == "3"
        assert candidates[0].metadata.pages == "45-56"
        assert candidates[0].metadata.abstract == "讨论电极过程。"


@pytest.mark.parametrize(
    ("parser", "source"),
    [(parse_cnki_text, "cnki"), (parse_wanfang_text, "wanfang")],
)
def test_numbered_reference_text(parser, source) -> None:
    text = (
        "[1] 张三, 李四. 电化学二氧化碳捕集[J]. 电化学, 2024, 12(3): 45-56. "
        "DOI: 10.1000/example.001\n"
    )
    candidate = parser(text)[0]
    metadata = candidate.metadata
    assert metadata.title == "电化学二氧化碳捕集"
    assert [author.full_name for author in metadata.authors] == ["张三", "李四"]
    assert (metadata.year, metadata.publication) == ("2024", "电化学")
    assert (metadata.volume, metadata.issue, metadata.pages) == ("12", "3", "45-56")
    assert metadata.doi == "10.1000/example.001"
    assert metadata.source == source
    assert candidate.oa_status == "closed_or_unknown"
    assert metadata.tags == ["zotbatch:needs-pdf"]


@pytest.mark.parametrize(
    ("source", "filename"),
    [("cnki", "cnki_sample.ris"), ("wanfang", "wanfang_sample.ris")],
)
def test_cli_writes_candidates_only(source, filename, tmp_path: Path, monkeypatch) -> None:
    def forbidden(*_args, **_kwargs) -> None:
        pytest.fail("cn import must not connect to Zotero")

    monkeypatch.setattr("zotbatch.cli.ZoteroLocalClient", forbidden)
    output = tmp_path / "candidates.json"
    rc = main(
        [
            "cn",
            "import",
            "--source",
            source,
            "--file",
            str(FIXTURES / filename),
            "--out",
            str(output),
        ]
    )
    assert rc == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert set(payload) == {"candidates", "source", "needs_pdf"}
    assert payload["source"] == source
    assert payload["needs_pdf"] is True
    assert len(payload["candidates"]) == 2
    assert all(c["metadata"]["source"] == source for c in payload["candidates"])
    assert all(c["oa_status"] == "closed_or_unknown" for c in payload["candidates"])
    assert all("zotbatch:needs-pdf" in c["metadata"]["tags"] for c in payload["candidates"])


def test_cli_text_export(tmp_path: Path) -> None:
    source_file = tmp_path / "export.txt"
    source_file.write_text(
        "[1] 王五, 赵六. 绿氢电解槽研究[J]. 化学工程, 2025, 8(2): 10-19.\n",
        encoding="utf-8",
    )
    output = tmp_path / "candidates.json"
    assert main(["cn", "import", "--source", "wanfang", "--file", str(source_file), "--out", str(output)]) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["candidates"][0]["metadata"]["title"] == "绿氢电解槽研究"
    assert payload["candidates"][0]["metadata"]["source"] == "wanfang"


def test_cli_empty_input_fails_without_output(tmp_path: Path, capsys) -> None:
    empty_file = tmp_path / "empty.ris"
    empty_file.write_text("", encoding="utf-8")
    output = tmp_path / "candidates.json"
    assert main(["cn", "import", "--source", "cnki", "--file", str(empty_file), "--out", str(output)]) == 1
    assert not output.exists()
    assert "No supported bibliography entries" in capsys.readouterr().err