from __future__ import annotations

import unicodedata

import build_vault_index as bvi

STD = """# 리스크 관리 원칙

## 📌 요약
**집중투자** 위험을 [[매매_청산_조건|청산 규칙]]으로 통제한다.

## 📖 내용
본문

## 📂 분류
- 도메인: 투자
- 유형: 원칙
"""

PERF = """---
type: paper-weekly
closed_n: 0
win_rate: —
cum_closed_n: 79
---
# 페이퍼 주간 성과 2026-W38
"""


def test_standard_note_fields():
    n = bvi.parse_note("투자/리스크_관리_원칙.md", STD)
    assert (n.domain, n.type_, n.is_perf) == ("투자", "원칙", False)
    # 강조 제거 + 위키링크는 텍스트로 (가짜 백링크 방지)
    assert n.summary == "집중투자 위험을 청산 규칙으로 통제한다."
    assert "[[" not in n.summary


def test_perf_note_uses_frontmatter_and_skips_null_win_rate():
    n = bvi.parse_note("투자/성과/주간_2026-W38.md", PERF)
    assert n.is_perf and n.type_ == "성과"
    assert n.summary == "완결 0건 · 누적 79건"


def test_nonstandard_note_falls_back_to_classification_quote():
    text = "# 국면\n\n## 📂 분류\n> 콴텍봇 운용 — 가설.\n\n## 📖 내용\nx\n"
    n = bvi.parse_note("투자/퀀트/국면별_팩터_가중.md", text)
    assert n.summary == "콴텍봇 운용 — 가설." and n.type_ == "미분류"


def test_template_placeholder_domain_falls_back_to_folder():
    text = STD.replace("- 도메인: 투자", "- 도메인: 투자 / 코딩 / 금융")
    assert bvi.parse_note("학습/x.md", text).domain == "학습"


def test_nfd_path_is_normalized():
    nfd = unicodedata.normalize("NFD", "투자/정찰병_진입_전략.md")
    n = bvi.parse_note(nfd, STD)
    assert n.stem == unicodedata.normalize("NFC", "정찰병_진입_전략")


def test_duplicate_stems_get_path_links():
    a = bvi.parse_note("투자/중복.md", STD)
    b = bvi.parse_note("학습/중복.md", STD)
    out = bvi.render_index([a, b])
    assert "[[투자/중복|중복]]" in out and "[[학습/중복|중복]]" in out


def test_render_is_deterministic_and_check_mode(tmp_path):
    wiki = tmp_path / "wiki" / "투자"
    wiki.mkdir(parents=True)
    (wiki / "리스크_관리_원칙.md").write_text(STD, encoding="utf-8")
    assert bvi.main(["--vault", str(tmp_path), "--check"]) == 1   # 아직 없음
    assert bvi.main(["--vault", str(tmp_path)]) == 0              # 생성
    assert bvi.main(["--vault", str(tmp_path), "--check"]) == 0   # 최신
    first = (tmp_path / "index.md").read_text(encoding="utf-8")
    bvi.main(["--vault", str(tmp_path)])
    assert (tmp_path / "index.md").read_text(encoding="utf-8") == first
    assert "[[리스크_관리_원칙]]" in first


def test_index_is_written_outside_wiki(tmp_path):
    (tmp_path / "wiki").mkdir()
    bvi.main(["--vault", str(tmp_path)])
    assert (tmp_path / "index.md").exists()
    assert not list((tmp_path / "wiki").rglob("index.md"))
