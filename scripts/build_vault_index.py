#!/usr/bin/env python3
"""
obsidian-vault 루트 index.md 재생성기 (Karpathy "LLM Wiki" 패턴의 목차).

- wiki/**/*.md 를 읽어 도메인 → 유형별로 [[링크]] + 한 줄 요약을 만든다.
- 출력은 vault **루트** index.md. wiki/ 밖이라 index_wiki.py(RAG)·learning_bot
  MERGE 대상에서 자동으로 빠진다 (vault CLAUDE.md §1).
- 노트는 읽기만 한다. 결정론적 출력(타임스탬프 없음) → 내용이 같으면 diff 없음.
- 표준 라이브러리만 사용.

사용:
    python build_vault_index.py              # <vault>/index.md 갱신
    python build_vault_index.py --stdout     # 파일 쓰지 않고 출력만
    python build_vault_index.py --check      # 최신이면 0, 갱신 필요하면 1 (CI/Lint용)
    python build_vault_index.py --vault /path/to/obsidian-vault
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DEFAULT_VAULT = Path.home() / "울트론" / "obsidian-vault"
INDEX_NAME = "index.md"
SUMMARY_MAX = 90

DOMAIN_ORDER = ["투자", "금융", "코딩", "학습", "비즈니스"]
TYPE_ORDER = ["원칙", "규칙", "전략", "개념", "자료요약",
              "도구목록", "방법론", "가설", "작업계획", "아이디어", "미분류"]
PERF_DIR = ("투자", "성과")  # 자동 생성 성과 노트 (수정 금지 영역)

FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")


def nfc(s: str) -> str:
    """macOS NFD 파일명 → NFC (링크·정렬 일관성)."""
    return unicodedata.normalize("NFC", s)


@dataclass(frozen=True)
class Note:
    rel: str          # wiki 기준 상대 경로 (NFC, '/' 구분)
    stem: str         # 파일명(확장자 제외) = 링크 대상
    domain: str
    type_: str
    summary: str
    is_perf: bool


# ─── 파싱 (순수) ─────────────────────────────────────

def parse_frontmatter(text: str) -> dict[str, str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def section_lines(text: str, header_prefix: str) -> list[str]:
    """'## <header_prefix>' 섹션의 비어 있지 않은 줄들."""
    lines = text.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip().startswith(header_prefix)
            continue
        if inside and line.strip():
            out.append(line.strip())
    return out


def clean_summary(s: str) -> str:
    """한 줄 요약 정리: 인용·강조·이모지 접두 제거, [[링크]]는 텍스트로(목차가 가짜 백링크를 만들지 않게)."""
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), s)
    s = s.lstrip("> ").replace("**", "").replace("`", "")
    s = re.sub(r"^📌\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > SUMMARY_MAX:
        s = s[: SUMMARY_MAX - 1].rstrip() + "…"
    return s


def classify_field(text: str, key: str) -> str:
    for line in section_lines(text, "📂 분류"):
        m = re.match(rf"-\s*{key}\s*:\s*(.+)", line)
        if m:
            return m.group(1).strip()
    return ""


def extract_summary(text: str) -> str:
    lines = section_lines(text, "📌 요약")
    if lines:
        return clean_summary(lines[0])
    # 비표준 노트(예: 국면별_팩터_가중): 📂 분류의 첫 인용문
    for line in section_lines(text, "📂 분류"):
        if line.startswith(">"):
            return clean_summary(line)
    # 성과 월간 등: H1 다음 첫 인용문
    for line in text.splitlines():
        if line.startswith(">"):
            return clean_summary(line)
    return ""


def perf_summary(text: str) -> str:
    fm = parse_frontmatter(text)
    if fm.get("closed_n"):
        parts = [f"완결 {fm['closed_n']}건"]
        wr = fm.get("win_rate", "")
        if wr and wr not in {"—", "-", "null", "None"}:
            parts.append(f"승률 {wr}%")
        if fm.get("cum_closed_n"):
            parts.append(f"누적 {fm['cum_closed_n']}건")
        return " · ".join(parts)
    return extract_summary(text)


def parse_note(rel: str, text: str) -> Note:
    rel = nfc(rel)
    parts = rel.split("/")
    stem = parts[-1].removesuffix(".md")
    folder_domain = parts[0] if len(parts) > 1 else "미분류"
    is_perf = tuple(parts[:2]) == PERF_DIR
    if is_perf:
        return Note(rel, stem, folder_domain, "성과", perf_summary(text), True)
    domain = classify_field(text, "도메인") or folder_domain
    # '투자 / 코딩 / …' 같은 템플릿 잔재는 폴더 기준으로
    if "/" in domain:
        domain = folder_domain
    type_ = classify_field(text, "유형") or "미분류"
    if "/" in type_:
        type_ = "미분류"
    return Note(rel, stem, domain, type_, extract_summary(text), False)


# ─── 렌더 (순수) ─────────────────────────────────────

def _order(seq: list[str], key: str) -> tuple[int, str]:
    return (seq.index(key) if key in seq else len(seq), key)


def link_for(note: Note, dup_stems: set[str]) -> str:
    """동명 노트가 있으면 경로 링크로 모호성 제거."""
    if note.stem in dup_stems:
        return f"[[{note.rel.removesuffix('.md')}|{note.stem}]]"
    return f"[[{note.stem}]]"


def render_index(notes: list[Note]) -> str:
    stems = [n.stem for n in notes]
    dups = {s for s in stems if stems.count(s) > 1}
    regular = [n for n in notes if not n.is_perf]
    perf = sorted((n for n in notes if n.is_perf), key=lambda n: n.stem)

    out = [
        "# index — obsidian-vault 목차",
        "",
        "> **자동 생성 파일 — 직접 수정하지 말 것.** "
        "`python ~/울트론/ai-agent/scripts/build_vault_index.py`로 재생성.",
        "> 규칙: [[CLAUDE]] · 기록: [[log]] · 요약 출처: 각 노트의 `📌 요약` 첫 줄.",
        "",
        f"노트 {len(notes)}개 (일반 {len(regular)} · 자동 성과 {len(perf)})",
        "",
    ]
    domains = sorted({n.domain for n in regular}, key=lambda d: _order(DOMAIN_ORDER, d))
    for d in domains:
        out += [f"## {d}", ""]
        in_d = [n for n in regular if n.domain == d]
        for t in sorted({n.type_ for n in in_d}, key=lambda t: _order(TYPE_ORDER, t)):
            out += [f"### {t}", ""]
            for n in sorted((n for n in in_d if n.type_ == t), key=lambda n: n.rel):
                summ = f" — {n.summary}" if n.summary else " — (요약 없음)"
                out.append(f"- {link_for(n, dups)}{summ}")
            out.append("")
    empty = [d for d in DOMAIN_ORDER if d not in domains]
    if empty:
        out += [f"_노트 없음: {', '.join(empty)}_", ""]

    if perf:
        out += ["## 성과 (자동 생성 · 수정 금지)", "",
                "`paper_weekly_report.py` / `paper_monthly_report.py` 출력.", ""]
        for label, prefix in (("월간", "월간_"), ("주간", "주간_")):
            group = [n for n in perf if n.stem.startswith(prefix)]
            if group:
                out += [f"### {label}", ""]
                out += [f"- {link_for(n, dups)} — {n.summary}" if n.summary
                        else f"- {link_for(n, dups)}" for n in group]
                out.append("")
    return "\n".join(out).rstrip() + "\n"


# ─── I/O 경계 ────────────────────────────────────────

def collect_notes(vault: Path) -> list[Note]:
    wiki = vault / "wiki"
    notes = []
    for p in sorted(wiki.rglob("*.md")):
        if p.name.startswith("."):
            continue
        rel = p.relative_to(wiki).as_posix()
        notes.append(parse_note(rel, p.read_text(encoding="utf-8")))
    return sorted(notes, key=lambda n: n.rel)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="vault 루트 index.md 재생성")
    ap.add_argument("--vault", type=Path, default=DEFAULT_VAULT)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--stdout", action="store_true", help="파일 쓰지 않고 출력")
    g.add_argument("--check", action="store_true", help="갱신 필요 시 종료코드 1")
    args = ap.parse_args(argv)

    if not (args.vault / "wiki").is_dir():
        print(f"❌ wiki 폴더 없음: {args.vault / 'wiki'}", file=sys.stderr)
        return 2
    text = render_index(collect_notes(args.vault))
    target = args.vault / INDEX_NAME
    if args.stdout:
        sys.stdout.write(text)
        return 0
    current = target.read_text(encoding="utf-8") if target.exists() else ""
    if args.check:
        if current == text:
            print("✅ index.md 최신")
            return 0
        print("⚠️ index.md 갱신 필요")
        return 1
    if current == text:
        print("✅ 변경 없음")
        return 0
    target.write_text(text, encoding="utf-8")
    print(f"✅ 갱신: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
