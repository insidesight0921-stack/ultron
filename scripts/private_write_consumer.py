#!/usr/bin/env python3
"""도메인 공통 consumer executor: preflight → submit → approve → apply.

2026-11-12까지 watchlist·schedule·paper consumer가 이 흐름을 각각 복사해 갖고 있었다
(식별자 정규화 뒤 88%가 같은 줄). 다른 것은 payload를 만드는 방법과 범위 인자
(chat_id / slot_id), 승인 규칙뿐이라 그것만 도메인 모듈에 남긴다. 도메인 모듈의 공개
이름(`*WriteExecutor`, `*ConsumerError`, `*ExecutionResult` …)과 오류 문구는 그대로다.

직접 DB 쓰기 폴백은 없다. Private API가 거부하거나 내려가 있으면 예외로 끝난다.
"""
from __future__ import annotations

from dataclasses import dataclass

from private_write_readiness import require_private_write_activation_permit

TERMINAL_WITHOUT_RESULT = frozenset({"rejected", "expired"})


@dataclass(frozen=True)
class WriteExecutionResult:
    operation: str
    state: str
    result: dict[str, object]
    replayed: bool
    request_id: str
    approval_id: str


class ApprovalWriteExecutor:
    """한 도메인의 쓰기 한 건을 Private API 프로토콜로 끝까지 실행한다.

    하위 클래스가 채우는 것:
      - ``noun``                오류 문구의 주어("watchlist write" 등)
      - ``error_cls`` / ``disabled_cls`` / ``terminal_cls`` / ``result_cls``
      - ``client_noun``         client 메서드 이름의 가운데 토막(``preflight_<noun>``)
      - ``client_enabled_attr`` client의 쓰기 플래그 속성
      - ``client_permit_attr``  client가 든 permit 속성(executor permit과 맞아야 한다)
    """

    noun = ""
    approval_noun = ""
    client_label = "Private write"
    error_cls: type[Exception] = RuntimeError
    disabled_cls: type[Exception] = RuntimeError
    terminal_cls: type[Exception] = RuntimeError
    result_cls: type[WriteExecutionResult] = WriteExecutionResult
    client_noun = ""
    client_enabled_attr = "writes_enabled"
    client_permit_attr = "write_activation_permit"
    permit_label = "write"

    def _activate(self, client, *, enabled: bool, permit):
        """executor permit은 client가 든 permit과 같은 DB의 것이어야 한다."""
        self.client = client
        self.enabled = bool(enabled)
        if self.enabled:
            client_permit = require_private_write_activation_permit(
                getattr(client, self.client_permit_attr, None)
            )
            return require_private_write_activation_permit(
                permit, matching_permit=client_permit
            )
        if permit is not None:
            raise ValueError(
                f"{self.permit_label} activation permit requires enabled executor"
            )
        return None

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise self.disabled_cls(f"{self.noun} executor is disabled")
        if not bool(getattr(self.client, self.client_enabled_attr, False)):
            raise self.disabled_cls(f"{self.client_label} client is disabled")

    def _client_call(self, step: str, **kwargs) -> dict[str, object]:
        return getattr(self.client, f"{step}_{self.client_noun}")(**kwargs)

    @classmethod
    def _completed(
        cls,
        record: dict[str, object],
        *,
        replayed: bool,
    ) -> WriteExecutionResult:
        result = record.get("result")
        if record.get("state") != "applied" or not isinstance(result, dict):
            raise cls.error_cls(f"{cls.noun} did not produce an applied result")
        return cls.result_cls(
            operation=str(record["operation"]),
            state="applied",
            result=dict(result),
            replayed=replayed,
            request_id=str(record["request_id"]),
            approval_id=str(record["approval_id"]),
        )

    def _run_protocol(
        self,
        *,
        operation: str,
        identity,
        payload: dict[str, object],
        scope: dict[str, object],
    ) -> WriteExecutionResult:
        """이미 적용된 요청이면 저장된 결과를 돌려주고, 아니면 한 번만 적용한다.

        ``scope``는 범위 인자(``{"chat_id": …}`` / ``{"slot_id": …}`` / ``{}``)다.
        """
        ids = {
            "request_id": identity.request_id,
            "approval_id": identity.approval_id,
        }
        intent_args = {
            "operation": operation,
            **scope,
            **ids,
            "idempotency_key": identity.idempotency_key,
        }
        preflight = self._client_call("preflight", **intent_args)
        existed = bool(preflight["exists"])
        state = preflight["state"]
        if state == "applied":
            return self._completed(preflight, replayed=True)
        if state in TERMINAL_WITHOUT_RESULT:
            raise self.terminal_cls(str(state))

        submitted = self._client_call(
            "submit",
            **intent_args,
            expected_version=int(preflight["expected_version"]),
            payload=payload,
        )
        state = submitted["state"]
        if state == "applied":
            return self._completed(submitted, replayed=True)
        if state in TERMINAL_WITHOUT_RESULT:
            raise self.terminal_cls(str(state))

        if state == "pending":
            state = self._client_call("approve", **scope, **ids)["state"]
        if state != "approved":
            raise self.error_cls(f"{self.approval_noun} approval state is invalid")

        applied = self._client_call("apply", **scope, **ids)
        return self._completed(
            applied,
            replayed=existed or bool(submitted["replayed"]),
        )
