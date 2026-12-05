"""KRX 단축 종목코드 형식 — 한 곳에서만 정한다.

KRX 단축코드는 6자리다. 예전에는 숫자뿐이었지만, 신규 상장 코드가 소진되면서
**첫 자리는 숫자, 나머지 5자리는 숫자·영문 대문자**인 코드가 쓰인다
(예: ``0126Z0`` 삼성에피스홀딩스, ``0220W0`` 한화머시너리앤서비스홀딩스,
``0009K0`` 에임드바이오). 숫자만 받으면 이 종목들이 universe·스캔·신호·모의투자에서
조용히 빠진다(2026-12-05 확인).

이 모듈은 외부 의존이 없다 — Shareable·Private 양쪽 경계가 모두 가져다 쓸 수 있게
``storage_paths``처럼 순수 상수·함수만 둔다. 소문자는 받지 않는다(정규화는 호출부 몫).
"""
from __future__ import annotations

import re

TICKER_PATTERN = r"[0-9][0-9A-Z]{5}"
TICKER_RE = re.compile(rf"^{TICKER_PATTERN}$")
TICKER_FORMAT_HINT = "6자리 KRX 종목코드(첫 자리 숫자, 나머지 숫자·영문 대문자)"


def is_krx_ticker(value: object) -> bool:
    """``value``가 KRX 단축코드 형식의 문자열이면 True. 공백·소문자는 False."""
    return isinstance(value, str) and TICKER_RE.fullmatch(value) is not None
