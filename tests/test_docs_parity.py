#!/usr/bin/env python3
"""Verify bilingual README structure, benchmark figures, links, SVG safety, and privacy."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import re
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
README_ZH = REPO_ROOT / "README.md"
README_EN = REPO_ROOT / "README.en.md"

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")
HTML_SRC_RE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"'][^>]*>", re.I)
HTML_HREF_RE = re.compile(r"<a\b[^>]*\bhref=[\"']([^\"']+)[\"'][^>]*>", re.I)
HTML_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
HTML_ALT_RE = re.compile(r"\balt=[\"']([^\"']+)[\"']", re.I)
BENCHMARK_NUMBER_RE = re.compile(r"[+-]?[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?")


def extract_shape(md_text: str) -> dict:
    in_fence = False
    headings: list[int] = []
    fences = 0
    tables = 0
    prev_table = False
    for line in md_text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            if in_fence:
                fences += 1
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+\S", line)
        if m:
            headings.append(len(m.group(1)))
        is_tbl = line.strip().startswith("|") and line.strip().endswith("|")
        if is_tbl and not prev_table:
            tables += 1
        prev_table = is_tbl
    return {"headings": headings, "fences": fences, "tables": tables}


def extract_benchmark_numbers(md_text: str, doc_name: str) -> list[list[list[Decimal]]]:
    rows: list[list[list[Decimal]]] = []
    in_fence = False
    metric_count = 0
    for line in md_text.splitlines():
        line = line.strip()
        if line.startswith("```"):
            in_fence = not in_fence
        if in_fence:
            continue
        if not (line.startswith("|") and line.endswith("|")):
            if metric_count:
                break
            continue
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if not metric_count:
            if all(any(f"`{profile}`" in cell for cell in cells) for profile in ("full", "balanced", "progressive")):
                metric_count = len(cells) - 1
            continue
        if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            continue
        assert len(cells) == metric_count + 1, f"{doc_name}: malformed benchmark row {len(rows) + 1}"
        # Scenario names and units are localized. Compare each metric cell in order.
        row = []
        for column, cell in enumerate(cells[1:], start=1):
            numbers = BENCHMARK_NUMBER_RE.findall(cell.replace("−", "-"))
            assert numbers, f"{doc_name}: missing benchmark number at row {len(rows) + 1}, metric {column}"
            row.append([Decimal(number.replace(",", "")) for number in numbers])
        rows.append(row)
    assert rows, f"{doc_name}: missing synthetic benchmark results"
    return rows


def verify_benchmark_parity(zh_text: str, en_text: str) -> None:
    zh_rows = extract_benchmark_numbers(zh_text, README_ZH.name)
    en_rows = extract_benchmark_numbers(en_text, README_EN.name)
    assert len(zh_rows) == len(en_rows), f"Benchmark row count mismatch: zh={len(zh_rows)}, en={len(en_rows)}"
    for row_number, (zh_row, en_row) in enumerate(zip(zh_rows, en_rows), start=1):
        assert len(zh_row) == len(en_row), f"Benchmark metric count mismatch at row {row_number}"
        for column, (zh_value, en_value) in enumerate(zip(zh_row, en_row), start=1):
            assert zh_value == en_value, (
                f"Benchmark mismatch at row {row_number}, metric {column}: zh={zh_value}, en={en_value}"
            )


def verify_links_and_assets(doc_path: Path) -> None:
    text = doc_path.read_text(encoding="utf-8")
    for img_tag in HTML_IMG_TAG_RE.findall(text):
        m_alt = HTML_ALT_RE.search(img_tag)
        assert m_alt and m_alt.group(1).strip(), f"{doc_path.name}: missing alt text on {img_tag}"

    refs = MD_LINK_RE.findall(text) + HTML_SRC_RE.findall(text) + HTML_HREF_RE.findall(text)
    for ref in refs:
        if ref.startswith(("http://", "https://", "mailto:", "#")):
            continue
        clean = ref.split("#", 1)[0].split("?", 1)[0]
        target = (doc_path.parent / clean).resolve()
        assert target.exists(), f"{doc_path.name}: broken local reference '{ref}' -> {target}"
        if target.suffix.lower() == ".svg":
            root = ET.parse(target).getroot()
            assert "viewBox" in root.attrib, f"{target.name}: missing viewBox"
            tags = {n.tag.rsplit("}", 1)[-1] for n in root.iter()}
            assert "title" in tags, f"{target.name}: missing <title>"
            assert not (tags & {"script", "foreignObject"}), f"{target.name}: contains unsafe SVG tag"


def verify_privacy_and_attribution() -> None:
    zh_txt = README_ZH.read_text(encoding="utf-8")
    en_txt = README_EN.read_text(encoding="utf-8")
    assert "https://agy-rehydrate.pages.dev/" in zh_txt, "Missing upstream attribution URL in README.md"
    assert "https://agy-rehydrate.pages.dev/" in en_txt, "Missing upstream attribution URL in README.en.md"
    assert "./README.en.md" in zh_txt and "./README.md" in en_txt, "Missing top language cross-links"

    # Ensure zero local user home paths or OS usernames appear in any tracked text file
    os_user = Path.home().name.lower()
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file() or ".git" in p.parts or p.suffix.lower() in {".png", ".jpg", ".webp", ".pyc"}:
            continue
        content = p.read_text(encoding="utf-8").lower()
        assert f"users/{os_user}" not in content and f"users\\{os_user}" not in content, f"Path leak in {p}"
        if len(os_user) >= 4:
            assert os_user not in content, f"Username '{os_user}' found in {p.relative_to(REPO_ROOT)}"


def main() -> None:
    zh_text = README_ZH.read_text(encoding="utf-8")
    en_text = README_EN.read_text(encoding="utf-8")
    shape_zh = extract_shape(zh_text)
    shape_en = extract_shape(en_text)
    assert shape_zh == shape_en, f"README structural mismatch: zh={shape_zh} vs en={shape_en}"
    verify_benchmark_parity(zh_text, en_text)
    verify_links_and_assets(README_ZH)
    verify_links_and_assets(README_EN)
    verify_privacy_and_attribution()
    print(f"OK: README parity & hygiene verified ({shape_zh}).")


if __name__ == "__main__":
    main()
