"""
paper_ui v3.19 단위 테스트 — /api/paper/kium-scan 엔드포인트 + HTML 탭 sanity.

paper_ui는 FastAPI라 TestClient 사용 가능. LanceDB 의존 없음.
kium_bot의 외부 호출(pykrx)만 monkeypatch.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

# scripts 경로 등록
ROOT = Path(__file__).resolve().parent.parent / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def client(tmp_path, monkeypatch):
    """매 테스트마다 fresh paper.db + TestClient."""
    # paper_db의 디폴트 경로를 tmp로 override
    import paper_db

    fresh_db = tmp_path / "paper.db"
    monkeypatch.setattr(paper_db, "DEFAULT_DB_PATH", fresh_db)
    # paper_db 함수들은 db_path 기본인자를 def 시점에 캡처하므로
    # 모듈 속성 패치만으론 부족 → _conn을 fresh_db로 리다이렉트해
    # 모든 DB 접근을 격리 (실제 data/paper.db 오염 방지)
    _orig_conn = paper_db._conn
    monkeypatch.setattr(
        paper_db, "_conn", lambda db_path=fresh_db: _orig_conn(fresh_db)
    )

    # 2026-11-12: import는 더 이상 DB를 건드리지 않는다 — 시드는 main()이 하는 일이라
    # 여기서 같은 함수를 직접 부른다.
    import importlib
    import paper_ui

    importlib.reload(paper_ui)
    paper_ui._seed_if_this_process_writes()

    from fastapi.testclient import TestClient

    # 2026-11-12 — 요청 출처 관문이 생겼다. 화면이 실제로 보내는 꼴(허용된 Host +
    # 페이지에 실린 토큰)로 맞춘다. 관문 자체는 아래 「요청 출처 방어」 테스트가
    # 헤더를 하나씩 빼 가며 따로 본다.
    return TestClient(
        paper_ui.app,
        base_url="http://127.0.0.1:8092",
        headers={"X-Paper-CSRF": paper_ui._CSRF_TOKEN},
    )


def _page(client) -> str:
    """화면 전체 — index.html + app.css + app.js.

    2026-11-12에 화면이 파이썬 문자열에서 `paper_ui_static/`의 세 파일로 나왔다. 화면
    문구·스크립트를 보는 테스트는 `/` 하나가 아니라 브라우저가 받는 셋을 다 본다.
    """
    parts = [client.get(path) for path in ("/", "/static/app.css", "/static/app.js")]
    assert [r.status_code for r in parts] == [200, 200, 200]
    return "\n".join(r.text for r in parts)


def _stub_kium(monkeypatch, results=None, kospi_close=None, vkospi_value=None):
    """kium_bot의 외부 호출들을 모두 monkeypatch."""
    import kium_bot

    monkeypatch.setattr(
        kium_bot,
        "fetch_universe",
        lambda market="KOSPI200", force_refresh=False: [
            ("005930", "삼성전자"),
            ("000660", "SK하이닉스"),
        ],
    )

    def fake_ohlcv(ticker, start, end):
        # 280일 단조 증가 — momentum 양수
        n = 280
        prices = [100.0 * (1.001**i) for i in range(n)]
        return pd.DataFrame({"종가": prices})

    monkeypatch.setattr(kium_bot, "_fetch_ohlcv_raw", fake_ohlcv)

    if kospi_close is None:
        kospi_close = pd.Series([2500.0] * 250)
    monkeypatch.setattr(kium_bot, "fetch_kospi_close", lambda days=280: kospi_close)
    monkeypatch.setattr(
        kium_bot,
        "fetch_vkospi_latest",
        lambda: vkospi_value if vkospi_value is not None else 18.0,
    )


# ─── 헬스 + slots ────────────────────────────────────


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["service"] == "paper_ui"


def test_slots_after_seed(client):
    r = client.get("/api/paper/slots")
    assert r.status_code == 200
    slots = r.json()
    assert len(slots) == 4  # v3.47: 마이퀀트 슬롯 추가
    names = {s["name"] for s in slots}
    assert names == {"콴텍", "키움", "IPO", "마이퀀트"}


# ─── /api/paper/kium-scan ────────────────────────────


def test_kium_scan_default(client, monkeypatch):
    _stub_kium(monkeypatch)
    r = client.get("/api/paper/kium-scan?top_n=2")
    assert r.status_code == 200
    d = r.json()
    assert "results" in d
    assert "crash_signals" in d
    assert "weight" in d
    assert d["market"] == "KOSPI200"
    assert d["top_n"] == 2


def test_kium_scan_results_structure(client, monkeypatch):
    _stub_kium(monkeypatch)
    r = client.get("/api/paper/kium-scan?top_n=2")
    d = r.json()
    assert len(d["results"]) <= 2
    if d["results"]:
        first = d["results"][0]
        for key in (
            "ticker",
            "name",
            "score",
            "current_price",
            "return_1m",
            "return_12m",
        ):
            assert key in first


def test_kium_scan_with_crash_signals_includes_recommendation(client, monkeypatch):
    _stub_kium(monkeypatch)
    r = client.get("/api/paper/kium-scan?top_n=2&with_crash_signals=true")
    d = r.json()
    assert d["crash_signals"] is not None
    assert "recommendation" in d["crash_signals"]
    assert "hits" in d["crash_signals"]


def test_kium_scan_without_crash_signals(client, monkeypatch):
    _stub_kium(monkeypatch)
    r = client.get("/api/paper/kium-scan?top_n=2&with_crash_signals=false")
    d = r.json()
    assert d["crash_signals"] is None
    assert d["weight"] is None


def test_kium_scan_market_param(client, monkeypatch):
    _stub_kium(monkeypatch)
    r = client.get("/api/paper/kium-scan?market=KOSDAQ150&top_n=1")
    d = r.json()
    assert d["market"] == "KOSDAQ150"


def test_kium_scan_includes_weight_when_crash_on(client, monkeypatch):
    _stub_kium(monkeypatch, vkospi_value=18.0)
    r = client.get("/api/paper/kium-scan?top_n=2&with_crash_signals=true")
    d = r.json()
    assert d["weight"] is not None
    assert "equity_weight" in d["weight"]
    assert "bond_weight" in d["weight"]


def test_kium_scan_high_vkospi_reduces_equity(client, monkeypatch, tmp_path):
    # 임계값은 실측에서 오므로 하드코딩하지 않는다(kium_bot.VKOSPI_HIGH).
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).resolve().parents[1] / "scripts"))
    import kium_bot as _kb
    # 운영 승인 원장이 아니라 코드 초기값 기준으로 판정한다(원장이 있으면 상단이 달라진다).
    monkeypatch.setattr(_kb, "VKOSPI_LEDGER_FILE", tmp_path / "no_vkospi_ledger.json")
    _stub_kium(monkeypatch, vkospi_value=_kb.VKOSPI_HIGH + 1)
    r = client.get("/api/paper/kium-scan?top_n=2&with_crash_signals=true")
    d = r.json()
    assert d["weight"]["vkospi_band"] == "high"


# ─── HTML 페이지 sanity ──────────────────────────────


def test_index_html_has_four_tabs(client):
    """v3.23: 4번째 콴텍 탭 추가."""
    r = client.get("/")
    assert r.status_code == 200
    html = _page(client)
    assert 'data-tab="tab-order"' in html
    assert 'data-tab="tab-chart"' in html
    assert 'data-tab="tab-signals"' in html
    assert 'data-tab="tab-quant"' in html


def test_index_html_includes_plotly_script(client):
    """v3.20: TradingView 무료 위젯이 한국 주식 미지원 → Plotly 자체 캔들차트로 교체."""
    html = _page(client)
    assert "plotly" in html.lower()
    assert "Plotly.newPlot" in html
    assert "candlestick" in html.lower()


def test_index_html_no_tradingview_remnants(client):
    """v3.20: TradingView 잔여 코드 없어야."""
    html = _page(client)
    assert "TradingView.widget" not in html
    assert "s3.tradingview.com" not in html


def test_index_html_includes_kium_scan_endpoint(client):
    html = _page(client)
    assert "/api/paper/kium-scan" in html


def test_index_html_seed_warning(client):
    """페이지에 paper trading 안내가 있어야."""
    html = _page(client)
    assert "Paper Trading" in html
    assert "실주문 안 함" in html or "가상" in html


def test_index_html_guards_duplicate_paper_orders(client):
    """처리 중 재클릭과 직전 동일 주문 재제출을 UI에서 차단한다."""
    html = _page(client)

    assert "PAPER_DUPLICATE_GUARD_MS = 60_000" in html
    assert "window._paperOrderPending" in html
    assert "window._paperLastAppliedSignature === signature" in html
    assert '$("btn-buy").disabled = true' in html
    assert '$("btn-sell").disabled = true' in html
    assert "같은 주문이 방금 처리됐습니다" in html


# ─── /api/paper/chart-data (v3.20) ──────────────────


def _stub_pykrx_ohlcv(monkeypatch, n_days=200, fail=False):
    """paper_ui.api_chart_data 안의 'from pykrx import stock'을 monkeypatch."""
    import types

    fake_stock = types.SimpleNamespace()

    def get_ohlcv(start, end, ticker):
        if fail:
            raise RuntimeError("KRX down")
        idx = pd.date_range("2025-11-01", periods=n_days, freq="B")
        return pd.DataFrame(
            {
                "시가": [80000.0 + i * 10 for i in range(n_days)],
                "고가": [80500.0 + i * 10 for i in range(n_days)],
                "저가": [79500.0 + i * 10 for i in range(n_days)],
                "종가": [80200.0 + i * 10 for i in range(n_days)],
                "거래량": [1_000_000 + i * 100 for i in range(n_days)],
            },
            index=idx,
        )

    fake_stock.get_market_ohlcv = get_ohlcv
    fake_stock.get_market_ticker_name = lambda t: "삼성전자"

    import sys

    sys.modules["pykrx"] = types.SimpleNamespace(stock=fake_stock)
    sys.modules["pykrx.stock"] = fake_stock
    return fake_stock


def test_chart_data_returns_ohlcv(client, monkeypatch):
    _stub_pykrx_ohlcv(monkeypatch, n_days=180)
    r = client.get("/api/paper/chart-data/005930")
    assert r.status_code == 200
    d = r.json()
    assert d["ticker"] == "005930"
    assert d["name"] == "삼성전자"
    assert d["n"] == 180
    for key in ("dates", "opens", "highs", "lows", "closes", "volumes"):
        assert key in d
    assert len(d["opens"]) == 180
    assert len(d["dates"]) == 180


def test_chart_data_truncates_to_days(client, monkeypatch):
    """days=30 요청 → 마지막 30일만."""
    _stub_pykrx_ohlcv(monkeypatch, n_days=200)
    r = client.get("/api/paper/chart-data/005930?days=30")
    d = r.json()
    assert d["n"] == 30


def test_chart_data_handles_pykrx_failure(client, monkeypatch):
    _stub_pykrx_ohlcv(monkeypatch, fail=True)
    r = client.get("/api/paper/chart-data/005930")
    assert r.status_code == 410


def test_chart_data_open_high_low_close_match(client, monkeypatch):
    """OHLC 값이 fake DataFrame과 일치."""
    _stub_pykrx_ohlcv(monkeypatch, n_days=10)
    r = client.get("/api/paper/chart-data/005930?days=10")
    d = r.json()
    # 첫 행은 80000, 80500, 79500, 80200
    assert d["opens"][0] == 80000.0
    assert d["highs"][0] == 80500.0
    assert d["lows"][0] == 79500.0
    assert d["closes"][0] == 80200.0


# ─── 엔드포인트 발견성 ──────────────────────────────


def test_all_paper_endpoints_exist(client):
    """기존 v3.18 엔드포인트도 정상 동작."""
    for path in (
        "/api/paper/portfolios",
        "/api/paper/slots",
        "/api/paper/positions",
        "/api/paper/trades",
    ):
        r = client.get(path)
        assert r.status_code == 200, f"{path} 실패: {r.status_code}"


def test_paper_private_reads_are_api_first(client, monkeypatch):
    import paper_ui

    class FakePrivateClient:
        def list_paper_portfolios(self):
            return [
                {
                    "id": 9,
                    "name": "API",
                    "seed_capital": 1.0,
                    "created_at": "2026-08-24",
                }
            ]

        def list_paper_positions(self, slot=None):
            return [
                {
                    "id": 8,
                    "slot_id": 7,
                    "ticker": "005930",
                    "name": "삼성전자",
                    "quantity": 1,
                    "avg_price": 1.0,
                    "opened_at": "2026-08-24",
                    "updated_at": "2026-08-24",
                    "slot_name": slot or "콴텍",
                }
            ]

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: FakePrivateClient())
    monkeypatch.setattr(
        paper_ui.pdb,
        "list_portfolios",
        lambda: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )
    monkeypatch.setattr(
        paper_ui.pdb,
        "list_positions",
        lambda slot=None: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )

    assert client.get("/api/paper/portfolios").json()[0]["name"] == "API"
    assert client.get("/api/paper/positions?slot=콴텍").json()[0]["slot_name"] == "콴텍"


def test_paper_private_read_failure_falls_back_to_local_db(client, monkeypatch):
    import paper_ui
    from private_data_api_client import PrivateAPIUnavailable

    class DownPrivateClient:
        def list_paper_portfolios(self):
            raise PrivateAPIUnavailable("down")

        def list_paper_positions(self, slot=None):
            raise PrivateAPIUnavailable("down")

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: DownPrivateClient())
    assert len(client.get("/api/paper/portfolios").json()) == 1
    assert client.get("/api/paper/positions").status_code == 200


def test_paper_slots_and_trades_are_api_first(client, monkeypatch):
    import paper_ui

    class FakePrivateClient:
        def list_paper_slots(self):
            return [
                {
                    "id": 2,
                    "portfolio_id": 1,
                    "name": "API 슬롯",
                    "allocation_pct": 0.4,
                    "current_capital": 1.0,
                    "created_at": "2026-08-24",
                    "n_positions": 3,
                    "n_trades": 4,
                }
            ]

        def list_paper_trades(self, slot=None, limit=100):
            return [
                {
                    "id": 4,
                    "slot_id": 2,
                    "ticker": "005930",
                    "name": "삼성전자",
                    "side": "buy",
                    "quantity": 1,
                    "price": 1.0,
                    "fees": 0.0,
                    "notes": None,
                    "executed_at": "2026-08-24",
                    "slot_name": slot or "API 슬롯",
                }
            ][:limit]

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: FakePrivateClient())
    monkeypatch.setattr(
        paper_ui.pdb,
        "list_slots",
        lambda: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )
    monkeypatch.setattr(
        paper_ui.pdb,
        "list_trades",
        lambda slot=None, limit=100: (_ for _ in ()).throw(
            AssertionError("direct DB read")
        ),
    )

    assert client.get("/api/paper/slots").json()[0]["n_trades"] == 4
    assert (
        client.get("/api/paper/trades?slot=콴텍&limit=1").json()[0]["slot_name"]
        == "콴텍"
    )


def test_paper_slot_and_trade_failure_falls_back_to_local_db(client, monkeypatch):
    import paper_ui
    from private_data_api_client import PrivateAPIUnavailable

    class DownPrivateClient:
        def list_paper_slots(self):
            raise PrivateAPIUnavailable("down")

        def list_paper_trades(self, slot=None, limit=100):
            raise PrivateAPIUnavailable("down")

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: DownPrivateClient())
    assert len(client.get("/api/paper/slots").json()) == 4
    assert client.get("/api/paper/trades?limit=1").status_code == 200


def test_paper_ipo_reads_are_api_first(client, monkeypatch):
    import paper_ui

    class FakePrivateClient:
        def list_paper_ipo_records(self):
            return [
                {
                    "id": 5,
                    "name": "API 공모주",
                    "sub_start": None,
                    "sub_end": None,
                    "listing_date": None,
                    "grade": None,
                    "score": None,
                    "factors": None,
                    "subscribed": 0,
                    "alloc_amount": None,
                    "listing_price": None,
                    "return_pct": None,
                    "notes": None,
                    "created_at": "2026-08-24",
                    "updated_at": "2026-08-24",
                }
            ]

        def list_paper_ipo_stats(self):
            return [
                {
                    "grade": "A",
                    "n": 1,
                    "avg_return": 10.0,
                    "min_return": 10.0,
                    "max_return": 10.0,
                    "n_pos": 1,
                }
            ]

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: FakePrivateClient())
    monkeypatch.setattr(
        paper_ui.pdb,
        "ipo_list",
        lambda: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )
    monkeypatch.setattr(
        paper_ui.pdb,
        "ipo_stats",
        lambda: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )

    assert client.get("/api/ipo/records").json()[0]["name"] == "API 공모주"
    assert client.get("/api/ipo/stats").json()[0]["avg_return"] == 10.0


def test_paper_ipo_read_failure_falls_back_to_local_db(client, monkeypatch):
    import paper_ui
    from private_data_api_client import PrivateAPIUnavailable

    class DownPrivateClient:
        def list_paper_ipo_records(self):
            raise PrivateAPIUnavailable("down")

        def list_paper_ipo_stats(self):
            raise PrivateAPIUnavailable("down")

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: DownPrivateClient())
    assert client.get("/api/ipo/records").status_code == 200
    assert client.get("/api/ipo/stats").status_code == 200


def test_paper_calculated_reads_are_api_first(client, monkeypatch):
    import paper_ui

    class FakePrivateClient:
        def list_paper_performance(self):
            return [
                {
                    "slot_id": 2,
                    "slot_name": "API",
                    "n_closed": 1,
                    "win_rate": 100.0,
                    "total_pnl": 10_000,
                    "total_return_pct": 1.0,
                    "max_drawdown_pct": 0.0,
                    "sharpe": None,
                    "n_open_positions": 0,
                    "open_cost": 0,
                }
            ]

        def get_paper_myquant_tags(self):
            return {
                "tags": {"정배열": {"n": 1, "pnl": 10_000, "win_rate": 100.0}},
                "text": "API 태그",
            }

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: FakePrivateClient())
    monkeypatch.setattr(
        paper_ui.pdb,
        "performance_stats",
        lambda: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )
    monkeypatch.setattr(
        paper_ui.pdb,
        "list_trades",
        lambda limit=100: (_ for _ in ()).throw(AssertionError("direct DB read")),
    )

    assert client.get("/api/performance").json()[0]["slot_name"] == "API"
    assert client.get("/api/paper/myquant-tags").json()["text"] == "API 태그"


def test_paper_calculated_read_failure_falls_back_to_local_db(client, monkeypatch):
    import paper_ui
    from private_data_api_client import PrivateAPIUnavailable

    class DownPrivateClient:
        def list_paper_performance(self):
            raise PrivateAPIUnavailable("down")

        def get_paper_myquant_tags(self):
            raise PrivateAPIUnavailable("down")

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: DownPrivateClient())
    assert client.get("/api/performance").status_code == 200
    assert client.get("/api/paper/myquant-tags").status_code == 200


def test_buy_flow_still_works(client):
    """v3.18 BC — kium-scan 추가에도 매수 정상."""
    body = {
        "slot": "콴텍",
        "ticker": "005930",
        "name": "삼성전자",
        "quantity": 1,
        "price": 80_000,
    }
    r = client.post("/api/paper/buy", json=body)
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_v3_buy_uses_private_executor_with_explicit_approval_and_no_direct_write(
    client, monkeypatch
):
    import paper_ui

    called = {}

    class PaperClient:
        def list_paper_slots(self):
            return [{"id": 1, "name": "콴텍"}]

    class PaperExecutor:
        def execute(self, **kwargs):
            called.update(kwargs)
            from types import SimpleNamespace

            return SimpleNamespace(
                result={"side": "buy", "trade_id": 7},
                replayed=False,
            )

    monkeypatch.setattr(paper_ui, "_PAPER_WRITE_CLIENT", PaperClient())
    monkeypatch.setattr(paper_ui, "_PAPER_WRITE_EXECUTOR", PaperExecutor())
    monkeypatch.setattr(
        paper_ui.pdb,
        "record_buy",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("v3 Paper UI must not use direct DB writes")
        ),
    )
    response = client.post(
        "/api/paper/buy",
        json={
            "slot": "콴텍",
            "ticker": "005930",
            "name": "삼성전자",
            "quantity": 1,
            "price": 80_000,
            "source_event_id": "12345678-1234-4234-9234-123456789012",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "side": "buy",
        "trade_id": 7,
        "replayed": False,
    }
    assert called["caller"] == "paper-ui"
    assert called["slot_id"] == 1
    assert called["user_approved"] is True
    assert called["policy_approved"] is False


def test_v3_paper_ui_failure_does_not_fallback_to_direct_db(client, monkeypatch):
    import paper_ui

    class PaperClient:
        def list_paper_slots(self):
            return [{"id": 1, "name": "콴텍"}]

    class DownExecutor:
        def execute(self, **kwargs):
            raise RuntimeError("Private API unavailable")

    monkeypatch.setattr(paper_ui, "_PAPER_WRITE_CLIENT", PaperClient())
    monkeypatch.setattr(paper_ui, "_PAPER_WRITE_EXECUTOR", DownExecutor())
    monkeypatch.setattr(
        paper_ui.pdb,
        "record_sell",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("v3 Paper UI must fail closed")
        ),
    )
    response = client.post(
        "/api/paper/sell",
        json={
            "slot": "콴텍",
            "ticker": "005930",
            "quantity": 1,
            "price": 80_000,
            "source_event_id": "12345678-1234-4234-9234-123456789012",
        },
    )

    assert response.status_code == 500
    assert response.json()["ok"] is False


# ═══════════════════════════════════════════════════════════════
# v3.23 — 콴텍봇 탭 + /api/paper/quant-* 엔드포인트
# ═══════════════════════════════════════════════════════════════


def _stub_quant_snapshot(monkeypatch, consensus="Expansion"):
    """quant_bot.snapshot을 가짜 PhaseSnapshot으로 monkeypatch."""
    import quant_bot

    snap = quant_bot.PhaseSnapshot(
        phase_kr="Expansion",
        phase_us="Expansion",
        cli_kr_level=101.5,
        cli_kr_momentum=0.42,
        cli_us_level=102.0,
        cli_us_momentum=0.31,
        bsi_trend=0.15,
        consensus_phase=consensus,
        confidence=0.85,
        needs_recheck=False,
    )
    monkeypatch.setattr(quant_bot, "snapshot", lambda months=24: snap)
    return snap


def _stub_quant_recommend_data(monkeypatch):
    """recommend_top_n + 데이터 fetch 일괄 monkeypatch."""
    import quant_bot

    monkeypatch.setattr(quant_bot, "fetch_fundamentals", lambda market="KOSPI": {})
    monkeypatch.setattr(quant_bot, "fetch_market_caps", lambda market="KOSPI": {})
    fake_recs = [
        quant_bot.StockRecommendation(
            ticker="005930",
            name="삼성전자",
            composite_score=1.2,
            raw_factors={"Momentum": 0.3},
            z_factors={
                "Momentum": 1.5,
                "Value": 0.5,
                "Quality": 0.8,
                "LowVol": 0.2,
                "Size": -0.3,
            },
            current_price=80000.0,
        ),
        quant_bot.StockRecommendation(
            ticker="000660",
            name="SK하이닉스",
            composite_score=0.8,
            raw_factors={"Momentum": 0.2},
            z_factors={
                "Momentum": 1.0,
                "Value": -0.3,
                "Quality": 1.2,
                "LowVol": -0.1,
                "Size": -0.2,
            },
            current_price=120000.0,
        ),
    ]
    monkeypatch.setattr(
        quant_bot, "recommend_top_n", lambda **kw: fake_recs[: int(kw.get("top_n", 8))]
    )
    return fake_recs


def test_quant_snapshot_endpoint(client, monkeypatch):
    _stub_quant_snapshot(monkeypatch)
    r = client.get("/api/paper/quant-snapshot")
    assert r.status_code == 200
    d = r.json()
    assert d["consensus_phase"] == "Expansion"
    assert d["confidence"] == 0.85
    assert "summary_text" in d
    assert "한국 CLI" in d["summary_text"]


def test_quant_snapshot_carries_the_unverified_notice(client, monkeypatch):
    """**화면이 국면만 보여주면 사람은 검증된 판정이라고 읽는다.**

    2026-09-02 실측: 팩터 3종·시장 방향 1종 모두 우연 기대 미달
    (에피소드 18개). 근거를 판정과 같은 자리에 내보낸다.
    """
    _stub_quant_snapshot(monkeypatch)
    d = client.get("/api/paper/quant-snapshot").json()
    assert "validation" in d
    assert "미검증" in d["validation"] or "미측정" in d["validation"]


def test_the_screen_says_what_the_phase_actually_changes(client):
    """국면이 매수 금액을 바꾼다고 오해하면 위험을 잘못 읽는다."""
    html = _page(client)
    assert "팩터 가중" in html and "Top N" in html
    assert "매수 금액은 바꾸지 않습니다" in html
    assert "키움봇은 국면을 쓰지 않습니다" in html


def test_quant_snapshot_clamps_months(client, monkeypatch):
    _stub_quant_snapshot(monkeypatch)
    r = client.get("/api/paper/quant-snapshot?months=10")
    assert r.status_code == 200
    assert r.json()["months"] == 18  # clamp 18


def test_quant_recommend_endpoint(client, monkeypatch):
    _stub_quant_snapshot(monkeypatch)
    _stub_quant_recommend_data(monkeypatch)
    r = client.get("/api/paper/quant-recommend?top_n=2")
    assert r.status_code == 200
    d = r.json()
    assert d["phase"] == "Expansion"
    assert len(d["recommendations"]) == 2
    first = d["recommendations"][0]
    assert first["ticker"] == "005930"
    assert "composite_score" in first
    assert "z_factors" in first
    assert d["weights"] is not None


def test_quant_recommend_phase_override(client, monkeypatch):
    _stub_quant_snapshot(monkeypatch)
    _stub_quant_recommend_data(monkeypatch)
    r = client.get("/api/paper/quant-recommend?phase_override=Slowdown&top_n=1")
    d = r.json()
    assert d["phase"] == "Slowdown"


def test_quant_recommend_no_consensus_returns_error_field(client, monkeypatch):
    """consensus_phase=None → error 필드."""
    _stub_quant_snapshot(monkeypatch, consensus=None)
    import quant_bot

    monkeypatch.setattr(quant_bot, "fetch_fundamentals", lambda market="KOSPI": {})
    monkeypatch.setattr(quant_bot, "fetch_market_caps", lambda market="KOSPI": {})
    r = client.get("/api/paper/quant-recommend")
    d = r.json()
    assert d["phase"] is None
    assert d["recommendations"] == []
    assert "error" in d


def test_quant_recommend_invalid_phase_override_uses_consensus(client, monkeypatch):
    """phase_override가 PHASES 외면 consensus 사용."""
    _stub_quant_snapshot(monkeypatch)
    _stub_quant_recommend_data(monkeypatch)
    r = client.get("/api/paper/quant-recommend?phase_override=Sideways&top_n=1")
    d = r.json()
    assert d["phase"] == "Expansion"  # consensus


def test_index_html_has_quant_tab_content(client):
    """탭 4 콘텐츠 div + 핵심 컨트롤 요소 존재."""
    html = _page(client)
    assert 'id="tab-quant"' in html
    assert "btn-quant-recommend" in html
    assert "quant-phase-override" in html
    assert "loadQuantPhase" in html  # JS 함수
    assert "runQuantRecommend" in html


def test_index_html_quant_endpoints_referenced(client):
    """JS가 새 엔드포인트 호출."""
    html = _page(client)
    assert "/api/paper/quant-snapshot" in html
    assert "/api/paper/quant-recommend" in html


def test_health_version(client):
    """version 갱신 — v3.35 (IPO 탭 연동 버그 수정)."""
    r = client.get("/api/health")
    assert r.json()["version"] == "v3.35"


# ═══════════════════════════════════════════════════════════════
# v3.35 — IPO봇 탭 + /api/ipo/* 엔드포인트
# ═══════════════════════════════════════════════════════════════


def test_ipo_records_empty_initially(client):
    r = client.get("/api/ipo/records")
    assert r.status_code == 200
    assert r.json() == []


def test_ipo_stats_empty_initially(client):
    r = client.get("/api/ipo/stats")
    assert r.status_code == 200
    assert r.json() == []


def test_ipo_subscribe_creates_record(client):
    body = {
        "name": "테스트공모주",
        "sub_start": "20260601",
        "sub_end": "20260602",
        "listing_date": "20260610",
        "grade": "A+",
        "score": 78.5,
        "factors": {"final_price": 15000, "offer_price": 15000},
        "subscribed": True,
        "alloc_amount": 1_000_000,
    }
    r = client.post("/api/ipo/subscribe", json=body)
    assert r.status_code == 200
    rec = r.json()
    assert rec["name"] == "테스트공모주"
    assert rec["grade"] == "A+"
    assert rec["subscribed"] == 1
    recs = client.get("/api/ipo/records").json()
    assert len(recs) == 1
    assert recs[0]["name"] == "테스트공모주"


def test_ipo_close_computes_return_pct(client):
    client.post(
        "/api/ipo/subscribe",
        json={
            "name": "상장테스트",
            "grade": "A",
            "factors": {"final_price": 10000, "offer_price": 10000},
            "subscribed": True,
        },
    )
    r = client.post(
        "/api/ipo/close",
        json={
            "name": "상장테스트",
            "listing_price": 13000,
        },
    )
    assert r.status_code == 200
    rec = r.json()
    assert rec["listing_price"] == 13000
    assert rec["return_pct"] == 30.0  # (13000-10000)/10000*100


def test_ipo_close_unknown_name_returns_404(client):
    r = client.post(
        "/api/ipo/close",
        json={
            "name": "존재하지않는종목",
            "listing_price": 10000,
        },
    )
    assert r.status_code == 404


def test_ipo_stats_aggregates_by_grade(client):
    client.post(
        "/api/ipo/subscribe",
        json={
            "name": "통계종목",
            "grade": "A",
            "factors": {"final_price": 10000, "offer_price": 10000},
            "subscribed": True,
        },
    )
    client.post(
        "/api/ipo/close",
        json={
            "name": "통계종목",
            "listing_price": 12000,
        },
    )
    stats = client.get("/api/ipo/stats").json()
    assert len(stats) == 1
    assert stats[0]["grade"] == "A"
    assert stats[0]["n"] == 1
    assert stats[0]["avg_return"] == 20.0
    assert stats[0]["n_pos"] == 1


def test_ipo_scan_endpoint_mocked(client, monkeypatch):
    """/api/ipo/scan — ipo_bot.py subprocess 호출을 가짜 JSON으로 대체."""
    import subprocess
    import json as _json

    fake_items = [
        {
            "name": "스캔공모주",
            "corp_name": "스캔공모주",
            "grade": "A+",
            "total_score": 78.0,
            "sub_start": "20260601",
            "sub_end": "20260602",
            "listing_date": "20260610",
            "final_price": None,
            "band_low": 12000,
            "band_high": 15000,
            "offer_band_high": 15000,
            "competition_rate": 900,
            "underwriter": "미래에셋증권",
        }
    ]

    class _FakeProc:
        returncode = 0
        stdout = _json.dumps(fake_items)
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _FakeProc())
    # 2026-11-12: 스캔 실행은 POST다. GET은 마지막 결과를 읽기만 한다.
    assert client.get("/api/ipo/scan").json() == {"items": None, "scanned_at": None}
    r = client.post("/api/ipo/scan", json={})
    assert r.status_code == 200
    items = r.json()
    assert len(items) == 1
    assert items[0]["total_score"] == 78.0
    assert items[0]["band_low"] == 12000
    last = client.get("/api/ipo/scan").json()
    assert last["items"] == items and last["scanned_at"]


def test_reading_the_ipo_scan_never_starts_a_subprocess(client, monkeypatch):
    """GET은 `<img src>`로도 나간다 — 60초짜리 프로세스를 띄우면 안 된다."""
    import subprocess

    def boom(*a, **k):
        raise AssertionError("GET이 스캔을 실행했다")

    monkeypatch.setattr(subprocess, "run", boom)
    assert client.get("/api/ipo/scan").status_code == 200


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — 요청 출처 방어 (Host 허용 목록 · JSON · Origin · 토큰)
# ═══════════════════════════════════════════════════════════════

_BUY = {"slot": "콴텍", "ticker": "005930", "name": "삼성전자", "quantity": 1, "price": 80_000}


def test_a_rebound_host_is_refused_even_for_reads(client):
    """DNS 리바인딩 — 공격자 도메인이 127.0.0.1로 풀려도 Host는 그 도메인 그대로다."""
    for path in ("/", "/api/health", "/api/paper/positions"):
        r = client.get(path, headers={"Host": "attacker.example:8092"})
        assert r.status_code == 421, path
    assert client.get("/api/health", headers={"Host": "localhost:8092"}).status_code == 200


def test_a_form_post_without_json_content_type_never_reaches_the_handler(client, monkeypatch):
    """`<form enctype="text/plain">`은 preflight 없이 나간다 — 본문이 JSON처럼 생겨도 거부."""
    import json as _json

    import paper_ui

    monkeypatch.setattr(
        paper_ui.pdb, "record_buy",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("핸들러까지 들어왔다")))
    r = client.post("/api/paper/buy", content=_json.dumps(_BUY),
                    headers={"Content-Type": "text/plain"})
    assert r.status_code == 415
    assert client.get("/api/paper/trades").json() == []


def test_a_cross_origin_post_is_refused(client):
    r = client.post("/api/paper/buy", json=_BUY, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/paper/buy", json=_BUY, headers={"Origin": "null"})
    assert r.status_code == 403
    r = client.post("/api/paper/buy", json=_BUY,
                    headers={"Referer": "https://evil.example/page"})
    assert r.status_code == 403
    assert client.get("/api/paper/trades").json() == []


def test_a_post_without_the_page_token_is_refused(client):
    """토큰은 curl에도 요구한다 — Origin이 없다는 것만으로 통과시키지 않는다."""
    r = client.post("/api/paper/buy", json=_BUY, headers={"X-Paper-CSRF": ""})
    assert r.status_code == 403 and "새로고침" in r.json()["error"]
    r = client.post("/api/paper/buy", json=_BUY, headers={"X-Paper-CSRF": "x" * 43})
    assert r.status_code == 403
    assert client.get("/api/paper/trades").json() == []


def test_a_same_origin_json_post_with_the_token_is_accepted(client):
    r = client.post("/api/paper/buy", json=_BUY,
                    headers={"Origin": "http://127.0.0.1:8092",
                             "Referer": "http://127.0.0.1:8092/"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_every_writing_route_sits_behind_the_same_gate(client):
    """관문은 미들웨어다 — 새 POST 라우트를 추가해도 빠지지 않는다."""
    import paper_ui

    posts = sorted(route.path for route in paper_ui.app.routes
                   if "POST" in (getattr(route, "methods", None) or ()))
    assert {"/api/paper/buy", "/api/paper/sell", "/api/ipo/subscribe", "/api/ipo/close",
            "/api/ipo/scan", "/api/paper/myquant-scan"} <= set(posts)
    for path in posts:
        assert client.post(path, json={}, headers={"X-Paper-CSRF": ""}).status_code == 403, path
        assert client.post(path, content="{}",
                           headers={"Content-Type": "text/plain"}).status_code == 415, path


def test_another_site_cannot_trigger_api_gets_with_an_img_tag(client):
    """브라우저는 다른 사이트의 `<img src>` 요청에 Sec-Fetch-Site: cross-site를 붙인다."""
    r = client.get("/api/paper/kium-scan", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    # 링크를 눌러 들어오는 화면 자체는 막지 않는다
    assert client.get("/", headers={"Sec-Fetch-Site": "cross-site",
                                    "Referer": "https://web.telegram.org/"}).status_code == 200


def test_the_page_carries_the_token_and_sends_it_on_every_post(client):
    import paper_ui

    r = client.get("/")
    assert f'<meta name="paper-csrf" content="{paper_ui._CSRF_TOKEN}">' in r.text
    assert "__PAPER_CSRF_TOKEN__" not in r.text
    assert r.headers["cache-control"] == "no-store"
    html = _page(client)
    assert '"X-Paper-CSRF": PAPER_CSRF' in html
    # POST는 apiPost 하나로만 나간다 — fetch에 직접 method를 주는 곳이 남아 있으면 토큰이 빠진다
    assert html.count('method: "POST"') == 1 and 'method:"POST"' not in html


def test_the_bound_address_is_allowed_only_after_main_configures_it(client, monkeypatch):
    import paper_ui

    monkeypatch.setattr(paper_ui, "_ALLOWED_HOSTS", paper_ui._ALLOWED_HOSTS)  # 끝나면 되돌린다
    host = {"Host": "100.64.0.7:9000"}
    assert client.get("/api/health", headers=host).status_code == 421
    paper_ui._configure_allowed_hosts("100.64.0.7", 9000)
    assert client.get("/api/health", headers=host).status_code == 200
    assert client.get("/api/health", headers={"Host": "127.0.0.1:9000"}).status_code == 200
    assert client.get("/api/health", headers={"Host": "127.0.0.1:8092"}).status_code == 421


def test_the_myquant_cache_read_never_scans_and_the_scan_is_a_post(client, monkeypatch, tmp_path):
    """캐시를 지우고 수 분을 도는 요청이 GET이면 주소 한 줄로 실행된다."""
    import entry_backtest as eb
    import paper_ui

    cache = tmp_path / "myquant_scan_today.json"
    monkeypatch.setattr(paper_ui, "_myquant_cache_path", lambda: cache)
    calls = []

    def fake_scan(market_code="1028"):
        calls.append(market_code)
        return [{"ticker": "005930", "name": "삼성전자", "price": 80000.0,
                 "matched": ["정배열"], "features": {}}]

    monkeypatch.setattr(eb, "scan_current", fake_scan)

    d = client.get("/api/paper/myquant-scan?refresh=true").json()
    assert d["items"] is None and d["cached"] is False and calls == []

    cache.write_text('[{"ticker": "000660"}]', encoding="utf-8")
    d = client.get("/api/paper/myquant-scan?refresh=true").json()
    assert d["items"] == [{"ticker": "000660"}] and d["cached"] is True
    assert cache.exists() and calls == []

    d = client.post("/api/paper/myquant-scan?refresh=true", json={}).json()
    assert d["items"][0]["ticker"] == "005930" and calls == ["1028"]
    assert not cache.exists()        # refresh가 캐시를 지웠다(가짜 스캔은 다시 쓰지 않는다)


def test_index_html_has_ipo_tab(client):
    html = _page(client)
    assert 'data-tab="tab-ipo"' in html
    assert 'id="tab-ipo"' in html
    assert "ipoScan" in html


def test_index_html_ipo_uses_total_score(client):
    """v3.35 버그 수정 — 스캔 렌더링이 it.total_score 사용 (이전: 미정의 it.score)."""
    html = _page(client)
    assert "it.total_score" in html


def test_index_html_ipo_band_display(client):
    """v3.35 — 확정가 미정 시 band_low~band_high 표시 (v3.34 밴드 보완 연동)."""
    html = _page(client)
    assert "it.band_low" in html


def test_index_html_ipo_no_undefined_showtoast(client):
    """v3.35 버그 수정 — 정의되지 않은 showToast() 호출 제거."""
    html = _page(client)
    assert "showToast" not in html


# ─── 탭 C: 국면 정확도 (2026-09-02) ────────────────────

def test_phase_validation_endpoint_reads_the_ledger(client, monkeypatch):
    """**화면은 다시 재지 않는다.** 측정은 몇 분 걸리고, 열 때마다 재면
    숫자가 흔들리며 언제 잰 것인지도 사라진다."""
    import phase_factor_eval as pfe
    monkeypatch.setattr(pfe, "latest_validation", lambda p: {
        "at": "2026-09-02T02:37:43", "alpha": 0.0167, "any_passed": False,
        "passed": [], "note": "lag=2",
        "tests": {"Size(코스피)": {"n": 18, "hits": 11, "p0": 0.556,
                                 "need": 15, "p": 0.41,
                                 "verdict": "우위 확인 불가"}}})
    d = client.get("/api/paper/phase-validation").json()
    assert d["record"]["tests"]["Size(코스피)"]["hits"] == 11
    assert d["measured_at"] == "2026-09-02T02:37:43"
    assert "미검증" in d["line"]
    assert "--family --record" in d["how"]


def test_phase_validation_says_unmeasured_when_no_ledger(client, monkeypatch):
    import phase_factor_eval as pfe
    monkeypatch.setattr(pfe, "latest_validation", lambda p: None)
    d = client.get("/api/paper/phase-validation").json()
    assert d["record"] is None
    assert "미측정" in d["line"]


def test_the_phase_tab_exists_and_explains_the_bar(client):
    """탭 C는 「맞는가」가 아니라 「맞다고 말할 근거가 있는가」를 본다."""
    html = _page(client)
    assert 'data-tab="tab-phase-acc"' in html
    assert "국면 정확도" in html
    assert "우연 기대는 50%가 아닙니다" in html
    assert "국면 에피소드" in html


def test_the_phase_tab_names_what_cannot_be_measured(client):
    """**Momentum·Quality는 지수가 없어 영원히 못 잰다** — 화면이 그걸 숨기면 안 된다."""
    html = _page(client)
    assert "Momentum과 Quality는 아예 잴 수 없습니다" in html
    assert "없다는 증명이 아닙니다" in html


def test_signal_accuracy_reports_what_each_horizon_has(client, monkeypatch):
    """**「아직 없습니다」만 뜨면 사람은 수집이 고장난 줄 안다.**

    5거래일이 안 지났을 뿐인데 1거래일 결과까지 없는 것처럼 보였다.
    """
    import signal_review as sr
    rows = [{"key": f"k{i}", "ret_1d": 1.0, "edge_1d": 0.5, "base_1d": 0.5,
             "ret_5d": None, "edge_5d": None, "base_5d": None,
             "strategy": "MACD", "action": "매수", "suppressed": False,
             "shadow": False, "pending": True} for i in range(12)]
    monkeypatch.setattr(sr, "load_outcomes",
                        lambda *a, **k: {r["key"]: r for r in rows})
    d = client.get("/api/signal/accuracy?horizon=1").json()
    assert d["summary"]["total"]["n"] == 12
    assert d["summary"]["available"]["1"] == 12 or d["summary"]["available"][1] == 12


def test_the_signal_tab_shows_the_horizon_counts(client):
    html = _page(client)
    assert "평가 완료(실행신호):" in html and "거래일이 지나지 않음" in html


def test_the_signal_tab_says_hold_is_not_scored(client):
    """홀딩유지는 방향 예측이 아니다(2026-09-16) — 건수만 보이고 채점하지 않는다."""
    html = _page(client)
    assert "채점 안 함" in html and "같은 날 같은 신호는 1건으로 센다" in html


def test_the_signal_card_shows_how_many_days_the_sample_spans(client):
    """**125건이라도 4일치면 사실상 표본 4다.** 건수만 보이면 크게 오해한다."""
    html = _page(client)
    assert "sigaccDays" in html and "일치" in html
    assert "독립 단위는 건이 아니라 날" in html


def test_signal_accuracy_counts_hold_rows_nowhere_but_in_hold(client, monkeypatch):
    """홀딩유지는 evaluated·pending·recent 어디에도 안 들어가고 summary.hold에만 센다."""
    import signal_review as sr
    def row(i, action, ret):
        return {"key": f"k{i}", "at": f"2026-09-0{i % 9 + 1} 10:00", "day": f"2026-09-0{i % 9 + 1}",
                "ticker": "005930", "ret_1d": ret, "edge_1d": 0.5, "base_1d": 0.5,
                "ret_5d": None, "edge_5d": None, "base_5d": None,
                "strategy": "MACD", "action": action, "suppressed": False,
                "shadow": False, "pending": True}
    rows = [row(i, "매수", 1.0) for i in range(3)] + [row(10 + i, "홀딩유지", -9.0) for i in range(5)]
    monkeypatch.setattr(sr, "load_outcomes", lambda *a, **k: {r["key"]: r for r in rows})
    d = client.get("/api/signal/accuracy?horizon=1").json()
    assert d["evaluated"] == 3 and d["pending"] == 0
    assert all(r["action"] != "홀딩유지" for r in d["recent"])
    assert d["summary"]["hold"]["n"] == 5


# ─── 운영 탭 (2026-10-08) ─────────────────────────────


def test_ops_tab_reads_the_latest_record_and_does_not_probe(client, monkeypatch, tmp_path):
    import ops_probe as op
    calls = []
    monkeypatch.setattr(op, "probe", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(op, "latest_path", lambda *a, **k: tmp_path / "ops_probe_latest.json")
    d = client.get("/api/ops").json()
    assert d["record"] is None and "install-ops-probe" in d["how"]
    import json as _json
    (tmp_path / "ops_probe_latest.json").write_text(_json.dumps(
        {"at": "2026-10-08T11:00:00", "n": 2, "failing": ["KOSPI 지수 캐시"],
         "checks": [{"name": "KOSPI 지수 캐시", "ok": False, "detail": "마지막 20260917 · 15평일 전 ≥ 3"},
                    {"name": "paper_ui health", "ok": True, "detail": "HTTP 200"}]}), encoding="utf-8")
    d = client.get("/api/ops").json()
    assert d["failing"] == ["KOSPI 지수 캐시"] and d["record"]["n"] == 2
    assert calls == []                                        # 화면은 재지 않는다


def test_ops_tab_markup_says_it_shows_the_last_probe_not_now(client):
    html = _page(client)
    assert 'data-tab="tab-ops"' in html and "지금을 재지 않습니다" in html
    assert "감시 자체가 45분 넘게 조용합니다" in html


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — 핸들러가 이벤트 루프를 붙들지 않는다
# ═══════════════════════════════════════════════════════════════

# 아무것도 기다리지 않는 핸들러만 루프 위에 둔다. 여기에 이름을 더하려면 그 핸들러가
# 디스크·네트워크·DB를 건드리지 않는다는 것을 먼저 확인하라.
_LOOP_HANDLERS = {"index", "static_file", "health"}   # 셋 다 메모리에 있는 값만 돌려준다
_BLOCKING_NAMES = {"pdb", "subprocess", "qb", "_private_client", "_valuation",
                   "_naver_realtime_price", "urlopen"}


def _route_handlers():
    import ast

    tree = ast.parse((ROOT / "paper_ui.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
               and getattr(d.func.value, "id", None) == "app"
               and d.func.attr in {"get", "post", "put", "patch", "delete"}
               for d in node.decorator_list):
            yield node


def test_only_the_trivial_handlers_stay_on_the_event_loop():
    """`async def` 핸들러 안의 동기 I/O는 화면 전체와 /api/health를 같이 세운다."""
    import ast

    handlers = list(_route_handlers())
    assert len(handlers) >= 27
    on_loop = {h.name for h in handlers if isinstance(h, ast.AsyncFunctionDef)}
    assert on_loop == _LOOP_HANDLERS
    for handler in handlers:
        if handler.name not in on_loop:
            continue
        names = {n.id for n in ast.walk(handler) if isinstance(n, ast.Name)}
        assert not names & _BLOCKING_NAMES, handler.name
        assert not any(name.startswith(("_list_", "_get_")) for name in names), handler.name


def test_health_answers_while_a_slow_scan_is_in_flight(client, monkeypatch):
    """스캔이 도는 동안 health가 멈추면 ops_probe가 「8080 죽음」으로 기록한다."""
    import asyncio
    import threading

    import httpx
    import kium_bot
    import paper_ui

    started, release = threading.Event(), threading.Event()

    def slow_scan(market="KOSPI200", top_n=10, **_):
        started.set()
        release.wait(timeout=5)
        return []

    monkeypatch.setattr(kium_bot, "scan_universe", slow_scan)

    async def scenario():
        transport = httpx.ASGITransport(app=paper_ui.app)
        async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8092") as http:
            scan = asyncio.create_task(
                http.get("/api/paper/kium-scan?with_crash_signals=false"))
            for _ in range(300):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            try:
                health = await asyncio.wait_for(http.get("/api/health"), timeout=3)
                scan_still_running = not scan.done()
            finally:
                release.set()
            return health, scan_still_running, await scan

    health, scan_still_running, scan = asyncio.run(scenario())
    assert started.is_set()
    assert health.status_code == 200
    assert scan_still_running, "health가 스캔이 끝난 뒤에야 답했다 — 루프가 막혀 있었다"
    assert scan.status_code == 200 and scan.json()["results"] == []


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — 기동: import는 아무것도 건드리지 않고, 게이트가 막아도 조회는 뜬다
# ═══════════════════════════════════════════════════════════════


def test_importing_the_module_opens_no_database_and_loads_no_env(monkeypatch):
    """격리 없이 import하는 테스트(test_failure_tab_wiring)가 운영 DB를 열고 있었다."""
    import importlib

    import dotenv
    import paper_db
    import paper_ui

    touched = []
    monkeypatch.setattr(paper_db, "_conn", lambda *a, **k: touched.append("db") or 1 / 0)
    monkeypatch.setattr(paper_db, "ensure_seed", lambda *a, **k: touched.append("seed"))
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: touched.append("env"))
    importlib.reload(paper_ui)
    assert touched == []


def _lock(monkeypatch, exc):
    import paper_ui

    def gate():
        raise exc

    monkeypatch.setattr(paper_ui, "load_private_write_runtime_bundle", gate)
    paper_ui._start_paper_write_runtime()
    return paper_ui


def test_a_failed_write_gate_locks_writes_but_reads_keep_working(client, monkeypatch):
    """백업이 24시간 묵었다고 UI가 죽으면 launchd가 10초마다 되살릴 뿐 조회도 못 한다."""
    paper_ui = _lock(monkeypatch, RuntimeError("verified_backup_too_old"))
    for writer in ("record_buy", "record_sell", "ipo_upsert", "ipo_close"):
        monkeypatch.setattr(
            paper_ui.pdb, writer,
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("잠금 중 직접 쓰기")))

    for path, body in (("/api/paper/buy", _BUY), ("/api/paper/sell", _BUY),
                       ("/api/ipo/subscribe", {"name": "잠금공모주"}),
                       ("/api/ipo/close", {"name": "잠금공모주", "listing_price": 1000})):
        r = client.post(path, json=body)
        assert r.status_code == 503, path
        assert r.json()["error"].startswith("쓰기 잠금: "), path
        assert "verified_backup_too_old" in r.json()["error"], path

    assert client.get("/api/paper/slots").status_code == 200
    assert client.get("/api/paper/positions").status_code == 200
    health = client.get("/api/health").json()
    assert health["ok"] is True and health["writes"] == "locked"
    assert "verified_backup_too_old" in health["write_lock_reason"]


def test_a_value_error_from_the_gate_also_locks_instead_of_crashing(client, monkeypatch):
    paper_ui = _lock(monkeypatch, ValueError("bundle schema"))
    assert paper_ui._WRITE_LOCK_REASON == "ValueError: bundle schema"
    assert paper_ui._PAPER_WRITE_EXECUTOR is None


def test_a_coding_error_in_the_gate_is_not_disguised_as_a_lock(client, monkeypatch):
    """넓게 잡으면 오타까지 「잠금」으로 보여 원인을 알 수 없다."""
    with pytest.raises(TypeError):
        _lock(monkeypatch, TypeError("오타"))


def test_a_locked_start_does_not_seed_the_database(client, monkeypatch):
    paper_ui = _lock(monkeypatch, RuntimeError("gate"))
    monkeypatch.setattr(paper_ui.pdb, "ensure_seed",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("조회 전용인데 시드")))
    paper_ui._seed_if_this_process_writes()


def test_the_private_api_writer_path_does_not_seed_the_database(client, monkeypatch):
    import paper_ui

    monkeypatch.setattr(paper_ui, "_PAPER_WRITE_EXECUTOR", object())
    monkeypatch.setattr(paper_ui.pdb, "ensure_seed",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("DB 주인은 8091")))
    paper_ui._seed_if_this_process_writes()


def test_main_starts_the_server_even_when_the_gate_refuses(client, monkeypatch):
    import paper_ui

    served = {}
    monkeypatch.setattr(paper_ui, "load_private_write_runtime_bundle",
                        lambda: (_ for _ in ()).throw(RuntimeError("verified_backup_too_old")))
    monkeypatch.setattr(paper_ui.uvicorn, "run", lambda app, **kw: served.update(kw))
    monkeypatch.setattr(paper_ui.logging, "basicConfig", lambda **kw: None)
    monkeypatch.setattr(paper_ui, "_ALLOWED_HOSTS", paper_ui._ALLOWED_HOSTS)
    monkeypatch.setattr(sys, "argv", ["paper_ui.py", "--port", "18080"])
    paper_ui.main()
    assert served == {"host": "127.0.0.1", "port": 18080, "log_level": "info"}
    assert paper_ui._write_mode() == "locked"
    assert "127.0.0.1:18080" in paper_ui._ALLOWED_HOSTS


def test_an_unlocked_start_reports_direct_writes(client):
    health = client.get("/api/health").json()
    assert health["writes"] == "direct" and health["write_lock_reason"] is None


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — 서버 값은 화면에 무해하게만 들어간다 (입력 검증 + 출력 이스케이프)
# ═══════════════════════════════════════════════════════════════

_XSS = '<img src=x onerror=alert(1)>'


def test_a_name_carrying_markup_cannot_be_stored_through_the_order_api(client):
    r = client.post("/api/paper/buy", json={**_BUY, "name": _XSS})
    assert r.status_code == 400 and r.json()["ok"] is False
    assert "꺾쇠" in r.json()["error"]
    assert client.get("/api/paper/trades").json() == []
    assert client.get("/api/paper/positions").json() == []


def test_a_name_carrying_markup_cannot_be_stored_as_an_ipo_record(client):
    r = client.post("/api/ipo/subscribe", json={"name": _XSS, "subscribed": True})
    assert r.status_code == 400
    r = client.post("/api/ipo/subscribe",
                    json={"name": "정상공모주", "factors": {"underwriter": _XSS}})
    assert r.status_code == 400
    assert client.get("/api/ipo/records").json() == []


def test_ordinary_names_and_notes_still_pass(client):
    """`&`·괄호·부등호 메모는 정상 입력이다 — 막는 것은 이름의 꺾쇠와 제어문자뿐."""
    import paper_ui

    order = paper_ui._validated_order(
        {"slot": "콴텍", "ticker": " 005930 ", "name": " S&T모티브(우) ", "quantity": 3.0,
         "price": 80000, "notes": "RSI<30 · MQ[추세위+눌림,정배열] 스캔매수"})
    assert order == {"slot": "콴텍", "ticker": "005930", "name": "S&T모티브(우)",
                     "quantity": 3, "price": 80000.0,
                     "notes": "RSI<30 · MQ[추세위+눌림,정배열] 스캔매수"}
    assert paper_ui._validated_order({**_BUY, "name": ""})["name"] is None
    assert paper_ui._validated_order({**_BUY, "ticker": "0001a0"})["ticker"] == "0001A0"


@pytest.mark.parametrize("patch", [
    {"name": _XSS},
    {"name": "삼성‮전자"},                 # 방향 뒤집기
    {"name": "삼성\n전자"},
    {"name": "가" * 101},
    {"name": 123},
    {"notes": "메모\x00"},
    {"notes": "가" * 1001},
    {"ticker": "5930"},
    {"ticker": "005930; DROP"},
    {"ticker": 5930},
    {"quantity": 1.5},                          # 내림해서 1주로 받지 않는다
    {"quantity": 0},
    {"quantity": -3},
    {"quantity": "3"},
    {"quantity": True},
    {"price": 0},
    {"price": -100},
    {"price": "80000"},
    {"price": float("nan")},
    {"price": float("inf")},
    {"price": True},
    {"slot": ["콴텍"]},
    {"slot": "<b>콴텍</b>"},
])
def test_the_order_validation_rejects_what_would_corrupt_the_ledger(patch):
    import paper_ui

    with pytest.raises(paper_ui._BadInput):
        paper_ui._validated_order({**_BUY, **patch})


def test_json_nan_does_not_reach_the_ledger(client):
    """파이썬 json은 본문의 NaN·Infinity를 그대로 float으로 읽는다."""
    for literal in ("NaN", "Infinity", "-1"):
        body = '{"slot": "콴텍", "ticker": "005930", "quantity": 1, "price": %s}' % literal
        r = client.post("/api/paper/buy", content=body,
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 400, literal
        r = client.post("/api/paper/sell", content=body,
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 400, literal
    assert client.get("/api/paper/trades").json() == []


def test_a_bad_listing_price_is_a_400_not_a_500(client):
    for bad in ("abc", None, 0, -5, float("nan")):
        import json as _json

        r = client.post("/api/ipo/close",
                        content=_json.dumps({"name": "상장테스트", "listing_price": bad}),
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 400, bad


def test_a_stale_name_in_the_form_does_not_block_a_sell(client):
    """매도는 이름을 저장하지 않는다 — 폼에 남은 이름 때문에 보유 정리가 막히면 안 된다."""
    assert client.post("/api/paper/buy", json=_BUY).status_code == 200
    r = client.post("/api/paper/sell", json={**_BUY, "name": _XSS, "price": 81_000})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_a_record_stored_before_the_name_rule_can_still_be_closed(client):
    """상장 결과 입력의 name은 저장할 값이 아니라 찾는 열쇠다 — 글자를 가리면 옛 기록이 갇힌다."""
    import paper_db

    legacy = " 옛기록 <b>굵게</b> "
    paper_db.ipo_upsert(name=legacy, grade="A", factors={"final_price": 10000}, subscribed=True)
    r = client.post("/api/ipo/close", json={"name": legacy, "listing_price": 12000})
    assert r.status_code == 200 and r.json()["return_pct"] == 20.0
    assert client.post("/api/ipo/close", json={"name": "", "listing_price": 1}).status_code == 400
    assert client.post("/api/ipo/close", json={"name": 7, "listing_price": 1}).status_code == 400


def _page_script(client) -> str:
    return _page(client)


def test_the_page_escapes_server_values_before_putting_them_in_html(client):
    js = _page_script(client)
    assert "function esc(v)" in js
    for ch in ('"&": "&amp;"', '"<": "&lt;"', '">": "&gt;"', "'\"': \"&quot;\"", '"\'": "&#39;"'):
        assert ch in js, ch
    # 외부에서 긁어 온 값과 사람이 넣은 값이 화면에 들어가는 자리들
    for expr in ("esc(it.name)", "esc(uw)", "esc(rec.name)", "esc(p.name)", "esc(t.name)",
                 "esc(t.slot_name)", "esc(s.name)", "esc(r.reason)", "esc(c.detail)",
                 "esc(t.excluded_reason)", "esc(e.message)", "esc(st)"):
        assert expr in js, expr
    for raw in ("${it.name}", "${rec.name}", "${p.name", "${t.name", "${r.name}", "${s.name}",
                "${uw}", "${t.slot_name}", "${s.slot_name}", "${c.label}", "${e.message}"):
        for line in js.splitlines():
            if raw in line:
                assert "innerHTML" not in line and "<" not in line, line


def test_no_inline_handler_carries_data(client):
    """`onclick='f(${JSON.stringify(it)})'`는 이름의 작은따옴표 하나로 깨지고, 그 틈이 주입구다."""
    import re

    js = _page_script(client)
    assert re.search(r"""\bon[a-z]+\s*=\s*["']""", js) is None, "인라인 이벤트 핸들러가 남아 있다"
    assert "JSON.stringify(it)" not in js
    assert 'class="ipo-subscribe" data-idx="${idx}"' in js
    assert 'class="ipo-close" data-name="${esc(rec.name)}"' in js
    assert 'class="myquant-buy" data-idx="${i}"' in js


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — 화면이 지어낸·묵은 가격을 진입가로 기록하지 않는다
# ═══════════════════════════════════════════════════════════════


def _js_function(js: str, name: str) -> str:
    start = js.index(f"function {name}(")
    return js[start:js.index("\n}\n", start)]


def test_the_myquant_buy_records_the_live_quote_not_the_scan_close(client):
    """스캔 캐시의 `it.price`는 스캔 시점 종가다 — 09:10 스캔을 14:00에 사면 안 된다."""
    fn = _js_function(_page_script(client), "myquantBuy")
    assert "fetchQuote(it.ticker)" in fn
    assert "price: livePrice" in fn and "price: it.price" not in fn
    assert fn.index("fetchQuote(it.ticker)") < fn.index("prompt(") < fn.index("apiPost(")


def test_the_myquant_buy_refuses_to_record_without_a_live_quote(client):
    fn = _js_function(_page_script(client), "myquantBuy")
    refusal = fn[fn.index("quote.stale"):fn.index("prompt(")]
    assert "return;" in refusal and "기록하지 않았습니다" in refusal
    assert "(현재가 ${Number(it.price)" not in fn        # 스캔 종가를 「현재가」라 부르지 않는다


def test_clicking_a_scan_row_requotes_instead_of_prefilling_the_scan_close(client):
    js = _page_script(client)
    assert '$("price").value = row.dataset.price' not in js
    assert js.count("prefillOrderFromRow(row.dataset.ticker, row.dataset.name, row.dataset.price)") == 2
    fn = _js_function(js, "prefillOrderFromRow")
    assert "fetchQuote(ticker)" in fn and 'setQuoteBadge("scan")' in fn
    assert "스캔 시점 종가입니다" in js


def test_the_ipo_subscription_never_substitutes_the_band_top_for_the_offer_price(client):
    """확정 전 밴드 상단이 공모가로 남으면 상장 수익률의 분모가 틀린다."""
    fn = _js_function(_page_script(client), "ipoSubscribe")
    assert "offer_band_high" not in fn
    assert "offer_price:" not in fn            # 주석은 그 이름을 말해도 되지만 필드로 싣지는 않는다
    assert "final_price: item.final_price || null" in fn

    r = client.post("/api/ipo/subscribe", json={
        "name": "밴드공모주", "grade": "A", "subscribed": True,
        "factors": {"competition_rate": 900, "final_price": None, "lockup_ratio": None}})
    assert r.status_code == 200
    closed = client.post("/api/ipo/close", json={"name": "밴드공모주", "listing_price": 13000}).json()
    assert closed["listing_price"] == 13000 and closed["return_pct"] is None


def test_the_valuation_says_how_many_positions_have_no_price(client, monkeypatch):
    import paper_ui

    for ticker, name in (("005930", "삼성전자"), ("000660", "SK하이닉스"), ("035420", "NAVER")):
        assert client.post("/api/paper/buy", json={**_BUY, "ticker": ticker, "name": name,
                                                   "price": 10_000}).status_code == 200
    monkeypatch.setattr(paper_ui, "_naver_realtime_price",
                        lambda t: 11_000.0 if t == "005930" else None)
    monkeypatch.setattr(paper_ui, "_load_bot_intraday_state", lambda: {
        "peaks": {}, "px": {"000660": 9_000}, "saved_at": paper_ui.time.time() - 25 * 60})
    v = client.get("/api/paper/valuation").json()
    assert v["n_positions"] == 3 and v["n_unpriced"] == 1 and v["n_bot_poll"] == 1
    assert v["bot_poll_age_min"] == 25
    by = {p["ticker"]: p["price_source"] for p in v["positions"]}
    assert by == {"005930": "realtime", "000660": "bot_poll", "035420": "book"}


def test_a_fully_priced_valuation_reports_nothing_unpriced(client, monkeypatch):
    import paper_ui

    assert client.post("/api/paper/buy", json=_BUY).status_code == 200
    monkeypatch.setattr(paper_ui, "_naver_realtime_price", lambda t: 81_000.0)
    monkeypatch.setattr(paper_ui, "_load_bot_intraday_state",
                        lambda: {"peaks": {}, "px": {}})        # saved_at 없는 구형 꼴도 받는다
    v = client.get("/api/paper/valuation").json()
    assert v["n_unpriced"] == 0 and v["n_bot_poll"] == 0 and v["bot_poll_age_min"] is None


def test_the_total_asset_kpi_shows_the_unpriced_count(client):
    js = _page_script(client)
    assert "${unpricedNote(v)}" in js
    fn = _js_function(js, "unpricedNote")
    assert "종목 장부가" in fn and "v.n_unpriced" in fn and "v.bot_poll_age_min" in fn


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — 화면은 paper_ui_static/의 세 파일이다
# ═══════════════════════════════════════════════════════════════


def test_the_page_is_three_static_files_and_none_of_them_is_cached(client):
    index = client.get("/")
    css = client.get("/static/app.css")
    js = client.get("/static/app.js")
    assert index.headers["content-type"].startswith("text/html")
    assert css.headers["content-type"].startswith("text/css")
    assert js.headers["content-type"].startswith("text/javascript")
    for r in (index, css, js):
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"      # 재시작 뒤 옛 app.js가 남지 않게
        assert r.headers["x-content-type-options"] == "nosniff"
    assert '<link rel="stylesheet" href="/static/app.css">' in index.text
    assert '<script src="/static/app.js"></script>' in index.text
    assert "<style>" not in index.text and "<script>" not in index.text   # 인라인 없음
    assert "function esc(v)" in js.text and ".kpi-value" in css.text


def test_only_the_two_named_static_files_are_served(client):
    """이름으로 경로를 조립하지 않는다 — 목록에 없으면 404."""
    for name in ("index.html", "paper_ui.py", "..%2Fpaper_ui.py", "app.js.bak", "%2e%2e%2f.env"):
        assert client.get(f"/static/{name}").status_code == 404, name
    assert client.get("/static/../paper_ui.py").status_code == 404


def test_the_page_is_read_once_so_it_cannot_drift_from_the_running_server(client, monkeypatch, tmp_path):
    """서비스가 떠 있는 채로 파일이 고쳐진다 — 화면과 서버는 같은 시점의 것이어야 한다."""
    import paper_ui

    for name in paper_ui._STATIC_MEDIA_TYPES:
        (tmp_path / name).write_text(f"first {name} __PAPER_CSRF_TOKEN__", encoding="utf-8")
    monkeypatch.setattr(paper_ui, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(paper_ui, "_STATIC_BUNDLE", None)
    assert client.get("/static/app.js").text == "first app.js __PAPER_CSRF_TOKEN__"
    (tmp_path / "app.js").write_text("edited while running", encoding="utf-8")
    (tmp_path / "index.html").unlink()
    assert client.get("/static/app.js").text == "first app.js __PAPER_CSRF_TOKEN__"
    assert client.get("/").text == f"first index.html {paper_ui._CSRF_TOKEN}"


def test_the_shared_source_helper_reads_the_server_and_all_three_page_files():
    from _paper_ui_source import ui_source

    src = ui_source()
    for marker in ('@app.get("/api/health")', '<div id="toast"', ".kpi-value", "function esc(v)"):
        assert marker in src, marker
    assert src.index('@app.get("/api/health")') < src.index('<div id="toast"')


# ═══════════════════════════════════════════════════════════════
# 2026-11-12 — Private 읽기 폴백이 보인다
# ═══════════════════════════════════════════════════════════════


def test_a_silent_fallback_is_counted_with_its_reason_on_health(client, monkeypatch):
    """performance 90건 중 90건이 폴백하고 있었는데 화면이 멀쩡해 아무도 몰랐다."""
    import paper_ui

    class MismatchedClient:
        def list_paper_performance(self):
            raise ValueError("paper performance 응답 필드가 올바르지 않습니다")

        def list_paper_slots(self):
            return [{"id": 1, "name": "콴텍"}]

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: MismatchedClient())
    assert client.get("/api/health").json()["private_read_fallbacks"] == {"total": 0, "readers": {}}

    for _ in range(3):
        assert client.get("/api/performance").status_code == 200     # 화면은 여전히 뜬다
    assert client.get("/api/paper/slots").json() == [{"id": 1, "name": "콴텍"}]

    seen = client.get("/api/health").json()["private_read_fallbacks"]
    assert seen["total"] == 3 and set(seen["readers"]) == {"performance"}   # 성공한 slot은 없다
    perf = seen["readers"]["performance"]
    assert perf["api_calls"] == 3 and perf["fallbacks"] == 3
    assert perf["last_reason"].startswith("ValueError: paper performance") and perf["last_at"]


def test_no_fallback_is_recorded_when_the_private_api_is_off(client):
    assert client.get("/api/performance").status_code == 200
    assert client.get("/api/health").json()["private_read_fallbacks"]["total"] == 0


def test_the_full_history_read_asks_for_more_than_the_client_allows(client, monkeypatch):
    """`limit=100000`은 클라이언트 상한(1000)에 걸려 매번 폴백한다 — 숨기지 않고 센다."""
    import paper_ui
    from private_data_api_client import PrivateDataClient

    class CappedClient:
        def list_paper_trades(self, slot=None, *, limit=100):
            return PrivateDataClient.list_paper_trades(self, slot=slot, limit=limit)

        def _request(self, *a, **k):
            return {"trades": []}

    monkeypatch.setattr(paper_ui, "private_api_enabled", lambda: True)
    monkeypatch.setattr(paper_ui, "_private_client", lambda: CappedClient())
    with pytest.raises(ValueError):
        CappedClient().list_paper_trades(limit=100000)
    paper_ui._list_trades(limit=100000)
    trade = paper_ui._read_fallback_summary()["readers"]["trade"]
    assert trade["fallbacks"] == 1 and "1~1000" in trade["last_reason"]


def test_a_broken_json_body_is_a_400_not_a_crash(client):
    for path in ("/api/paper/buy", "/api/paper/sell", "/api/ipo/subscribe", "/api/ipo/close"):
        r = client.post(path, content="{not json", headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and r.json() == {"error": "invalid json"}, path
        r = client.post(path, json=["배열은", "객체가 아니다"])
        assert r.status_code == 400, path
