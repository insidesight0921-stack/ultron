#!/usr/bin/env python3
"""Default-disabled, chat-scoped schedule consumer for Private API writes."""
from __future__ import annotations

from private_data_api_client import PrivateDataClient
from private_schedule_write_contract import validate_schedule_write_intent
from private_write_consumer import ApprovalWriteExecutor, WriteExecutionResult
from telegram_write_identity import (
    TelegramWriteIdentity,
    validate_schedule_write_identity,
)


class ScheduleConsumerError(RuntimeError):
    pass


class ScheduleConsumerDisabled(ScheduleConsumerError):
    pass


class ScheduleApprovalRequired(ScheduleConsumerError):
    pass


class ScheduleTerminalState(ScheduleConsumerError):
    def __init__(self, state: str) -> None:
        super().__init__("schedule write intent is already terminal")
        self.state = state


class ScheduleExecutionResult(WriteExecutionResult):
    pass


class ScheduleWriteExecutor(ApprovalWriteExecutor):
    """Compose chat scope, identity, preflight, approval, and one-time apply."""

    noun = "schedule write"
    approval_noun = "schedule write"
    error_cls = ScheduleConsumerError
    disabled_cls = ScheduleConsumerDisabled
    terminal_cls = ScheduleTerminalState
    result_cls = ScheduleExecutionResult
    client_noun = "schedule_write"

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
            raise ScheduleApprovalRequired("explicit user approval is required")

    @staticmethod
    def _raw_payload(
        action: str,
        *,
        title: object,
        when_at: object,
        event_id: object,
        notes: object,
        rrule_freq: object,
        rrule_byday: object,
        rrule_until: object,
        pre_notify_minutes: object,
    ) -> dict[str, object]:
        if action != "add":
            return {"event_id": event_id}
        payload: dict[str, object] = {"title": title, "when_at": when_at}
        for key, value in (
            ("notes", notes),
            ("rrule_freq", rrule_freq),
            ("rrule_byday", rrule_byday),
            ("rrule_until", rrule_until),
            ("pre_notify_minutes", pre_notify_minutes),
        ):
            if value is not None:
                payload[key] = value
        return payload

    def execute(
        self,
        *,
        action: str,
        chat_id: str | int,
        identity: TelegramWriteIdentity,
        user_approved: bool = False,
        title: str | None = None,
        when_at: str | None = None,
        event_id: int | None = None,
        notes: str | None = None,
        rrule_freq: str | None = None,
        rrule_byday: str | None = None,
        rrule_until: str | None = None,
        pre_notify_minutes: int | list[int] | None = None,
    ) -> ScheduleExecutionResult:
        self.require_ready(user_approved=user_approved)
        action_n = str(action or "").strip().lower()
        identity = validate_schedule_write_identity(identity, action=action_n)
        # 네트워크에 나가기 전에 chat 범위와 payload를 계약으로 먼저 검증·정규화한다.
        bound = validate_schedule_write_intent(
            operation=identity.operation,
            chat_id=chat_id,
            request_id=identity.request_id,
            approval_id=identity.approval_id,
            idempotency_key=identity.idempotency_key,
            expected_version=0,
            payload=self._raw_payload(
                action_n,
                title=title,
                when_at=when_at,
                event_id=event_id,
                notes=notes,
                rrule_freq=rrule_freq,
                rrule_byday=rrule_byday,
                rrule_until=rrule_until,
                pre_notify_minutes=pre_notify_minutes,
            ),
        )
        return self._run_protocol(
            operation=identity.operation,
            identity=identity,
            payload=bound.intent.payload,
            scope={"chat_id": bound.chat_id},
        )
