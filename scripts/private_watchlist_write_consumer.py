#!/usr/bin/env python3
"""Default-disabled watchlist consumer executor for Private API writes."""
from __future__ import annotations

from krx_ticker import is_krx_ticker
from private_data_api_client import PrivateDataClient
from private_write_consumer import ApprovalWriteExecutor, WriteExecutionResult
from telegram_write_identity import (
    TelegramWriteIdentity,
    validate_watchlist_write_identity,
)


class WatchlistConsumerError(RuntimeError):
    pass


class WatchlistConsumerDisabled(WatchlistConsumerError):
    pass


class WatchlistApprovalRequired(WatchlistConsumerError):
    pass


class WatchlistTerminalState(WatchlistConsumerError):
    def __init__(self, state: str) -> None:
        super().__init__("watchlist write intent is already terminal")
        self.state = state


class WatchlistExecutionResult(WriteExecutionResult):
    pass


class WatchlistWriteExecutor(ApprovalWriteExecutor):
    """Compose identity, preflight, submit, approval, and one-time apply."""

    noun = "watchlist write"
    approval_noun = "watchlist write"
    error_cls = WatchlistConsumerError
    disabled_cls = WatchlistConsumerDisabled
    terminal_cls = WatchlistTerminalState
    result_cls = WatchlistExecutionResult
    client_noun = "watchlist_write"

    def __init__(
        self,
        client: PrivateDataClient,
        *,
        enabled: bool = False,
        write_activation_permit=None,
    ) -> None:
        self.write_activation_permit = self._activate(
            client, enabled=enabled, permit=write_activation_permit
        )

    def require_ready(self, *, user_approved: bool) -> None:
        self._require_enabled()
        if user_approved is not True:
            raise WatchlistApprovalRequired("explicit user approval is required")

    @staticmethod
    def _payload(action: str, ticker: object, name: object) -> dict[str, object]:
        ticker_n = str(ticker or "").strip()
        if not is_krx_ticker(ticker_n):
            raise ValueError("ticker must be a 6-character KRX code")
        if action == "remove":
            return {"ticker": ticker_n}
        name_n = " ".join(str(name or "").split())
        if not name_n or len(name_n) > 100:
            raise ValueError("name must be 1-100 characters")
        return {"ticker": ticker_n, "name": name_n}

    def execute(
        self,
        *,
        action: str,
        ticker: str,
        name: str | None,
        identity: TelegramWriteIdentity,
        user_approved: bool = False,
    ) -> WatchlistExecutionResult:
        self.require_ready(user_approved=user_approved)
        action_n = str(action or "").strip().lower()
        identity = validate_watchlist_write_identity(identity, action=action_n)
        payload = self._payload(action_n, ticker, name)
        return self._run_protocol(
            operation=identity.operation,
            identity=identity,
            payload=payload,
            scope={},
        )
