"""Сервис советов: анализ завершённого уведомления и запись решения оператора (ADR-0008).

Сервис только читает уведомление (`repo.get`, `repo.attempts`) и пишет в отдельное хранилище
предложений. Он не вызывает каналы и `Dispatcher` и не меняет состояние уведомления, поэтому
исход Job и число внешних вызовов от анализа не зависят.
"""

import copy
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from notify.domain.advice import (
    MAX_COMMENT_LENGTH,
    AdviceProposal,
    AdviceRepository,
    AdviceView,
    Advisor,
    DecideResult,
    DecisionValue,
    FieldError,
)
from notify.domain.advice_logic import build_context, validate_advice
from notify.domain.errors import (
    AdviceNotFound,
    AdvisorInvalidResponse,
    AdvisorTimeout,
    AdvisorUnavailable,
    DecisionConflict,
    InvalidParams,
    NotificationNotAnalyzable,
    NotificationNotFinished,
    NotificationNotFound,
)
from notify.domain.notification import NotificationStatus
from notify.domain.repository import NotificationRepository
from notify.observability import log_event

logger = logging.getLogger(__name__)

_S = NotificationStatus


@dataclass(frozen=True)
class AdviceResult:
    view: AdviceView
    created: bool  # True → 201; False → предложение уже было → 200


def _now() -> datetime:
    return datetime.now(UTC)


class AdviceService:
    def __init__(
        self,
        repo: NotificationRepository,
        advice_repo: AdviceRepository,
        advisor: Advisor,
        *,
        timeout: float = 5.0,
        clock: Callable[[], datetime] = _now,
        max_workers: int = 4,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self._repo = repo
        self._advice = advice_repo
        self._advisor = advisor
        self._timeout = timeout
        self._clock = clock
        self._max_workers = max_workers
        self._executor: ThreadPoolExecutor | None = None

    # --- анализ ---

    def analyze(self, notification_id: str, correlation_id: str | None = None) -> AdviceResult:
        """Предложение для завершённого уведомления; идемпотентно (одно на уведомление).

        Состояние проверяется до вызова агента. Если предложение уже есть, агент не
        вызывается. Невалидный ответ, таймаут и сбой агента ничего не сохраняют.
        """
        notification = self._repo.get(notification_id)
        if notification is None:
            raise NotificationNotFound(notification_id)
        if notification.status in (_S.ACCEPTED, _S.SENDING):
            raise NotificationNotFinished(notification.id, notification.status.value)
        if notification.status is _S.CANCELLED:
            raise NotificationNotAnalyzable(notification.id, notification.status.value)

        existing = self._advice.get_by_notification(notification.id)
        if existing is not None:
            log_event(logger, "advice.replayed", logging.INFO, operation="analyze_job",
                      outcome="replayed", job_id=notification.id, advice_id=existing.proposal.id)
            return AdviceResult(existing, created=False)

        context = build_context(notification, self._repo.attempts(notification.id))
        try:
            raw = self._call_advisor(context)
            advice = validate_advice(raw, context, notification.status.value)
        except (AdvisorInvalidResponse, AdvisorTimeout, AdvisorUnavailable) as exc:
            log_event(logger, "advice.rejected", logging.WARNING, operation="analyze_job",
                      outcome="rejected", job_id=notification.id, error_code=exc.code,
                      violation=getattr(exc, "violation", None),
                      exc_type=type(exc).__name__ if isinstance(exc, AdvisorUnavailable) else None)
            raise
        proposal = AdviceProposal.create(
            notification_id=notification.id,
            action=advice.action,
            reason=advice.reason,
            evidence=advice.evidence,
            confidence=advice.confidence,
            request_correlation_id=correlation_id,
            created_at=self._clock(),
        )
        result = self._advice.create(proposal)
        if result.created:
            log_event(logger, "advice.created", logging.INFO, operation="analyze_job",
                      outcome="created", job_id=notification.id,
                      advice_id=result.view.proposal.id, action=result.view.proposal.action.value,
                      request_correlation_id=correlation_id)
        else:
            log_event(logger, "advice.replayed", logging.INFO, operation="analyze_job",
                      outcome="replayed", job_id=notification.id, advice_id=result.view.proposal.id)
        return AdviceResult(result.view, result.created)

    def get(self, notification_id: str) -> AdviceView:
        if self._repo.get(notification_id) is None:
            raise NotificationNotFound(notification_id)
        view = self._advice.get_by_notification(notification_id)
        if view is None:
            raise AdviceNotFound(notification_id=notification_id)
        return view

    # --- решение оператора ---

    def decide(
        self,
        advice_id: str,
        decision: Any,
        comment: Any,
        correlation_id: str | None = None,
    ) -> DecideResult:
        """Записывает решение. Первое решение окончательно; повтор того же возвращает его."""
        value, text = self._validate_decision(decision, comment)
        current = self._advice.get(advice_id)
        if current is None:
            raise AdviceNotFound(advice_id=advice_id)
        try:
            result = self._advice.decide(advice_id, value, text, self._clock(), correlation_id)
        except DecisionConflict:
            log_event(logger, "advice.decision_conflict", logging.WARNING,
                      operation="decide_advice", outcome="conflict",
                      error_code="decision_conflict", job_id=current.proposal.notification_id,
                      advice_id=advice_id)
            raise
        event = "advice.decision_replayed" if not result.created else "advice.decision_saved"
        outcome = "replayed" if not result.created else "saved"
        saved_decision = (
            result.view.decision.decision.value if result.view.decision else value.value
        )
        log_event(
            logger,
            event,
            logging.INFO,
            operation="decide_advice",
            outcome=outcome,
            job_id=result.view.proposal.notification_id,
            advice_id=advice_id,
            decision=saved_decision,
        )
        return result

    @staticmethod
    def _validate_decision(decision: Any, comment: Any) -> tuple[DecisionValue, str]:
        errors: list[FieldError] = []
        value: DecisionValue | None = None
        if isinstance(decision, str) and decision in {item.value for item in DecisionValue}:
            value = DecisionValue(decision)
        else:
            errors.append(FieldError("decision", "must be 'accepted' or 'rejected'"))
        text = comment.strip() if isinstance(comment, str) else ""
        if not 1 <= len(text) <= MAX_COMMENT_LENGTH:
            errors.append(FieldError("comment", f"must be 1..{MAX_COMMENT_LENGTH} characters"))
        if errors or value is None:
            raise InvalidParams(tuple(errors))
        return value, text

    # --- вызов агента ---

    def _call_advisor(self, context: dict[str, Any]) -> Any:
        executor = self._get_executor()
        # Агент получает копию: он не должен менять контекст, по которому проверяется ответ.
        future = executor.submit(self._advisor.advise, copy.deepcopy(context))
        try:
            return future.result(timeout=self._timeout)
        except TimeoutError:
            future.cancel()
            raise AdvisorTimeout() from None
        except (AdvisorTimeout, AdvisorUnavailable, AdvisorInvalidResponse):
            raise
        except Exception:
            raise AdvisorUnavailable() from None

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers, thread_name_prefix="notify-advisor"
            )
        return self._executor

    def close(self) -> None:
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
