"""Эндпоинты советов агента и решений оператора (ADR-0008).

Тонкий слой: разбор запроса, вызов `AdviceService`, сериализация. Проверок состояния
уведомления и ответа агента здесь нет: они в сервисе и в `validate_advice`.
"""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from notify.api.parsing import payload_error, read_json_object
from notify.api.schemas import AdviceDecisionRequest, advice_to_dict
from notify.domain.advice_service import AdviceService
from notify.domain.errors import (
    AdviceNotFound,
    DecisionConflict,
    NotificationNotFound,
    NotifyError,
)


def build_advice_router(service: AdviceService) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/notifications/{id}/advice",
        status_code=201,
        responses={200: {}, 404: {}, 409: {}, 500: {}, 502: {}, 504: {}},
    )
    def request_advice(id: str, request: Request):
        correlation_id = getattr(request.state, "correlation_id", None) or None
        try:
            result = service.analyze(id, correlation_id)
        except NotificationNotFound:
            raise
        except NotifyError:
            request.state.job_id = id  # уведомление существует, иначе был бы not_found
            raise
        request.state.job_id = result.view.proposal.notification_id
        request.state.advice_id = result.view.proposal.id
        return JSONResponse(advice_to_dict(result.view), status_code=201 if result.created else 200)

    @router.get("/notifications/{id}/advice", responses={404: {}, 500: {}})
    def get_advice(id: str, request: Request):
        try:
            view = service.get(id)
        except AdviceNotFound:
            request.state.job_id = id
            raise
        request.state.job_id = view.proposal.notification_id
        request.state.advice_id = view.proposal.id
        return advice_to_dict(view)

    @router.post(
        "/advice/{advice_id}/decision",
        status_code=201,
        responses={200: {}, 400: {}, 404: {}, 409: {}, 413: {}, 422: {}, 500: {}},
    )
    async def record_decision(advice_id: str, request: Request):
        request.state.advice_id = advice_id
        payload = await read_json_object(request)
        try:
            data = AdviceDecisionRequest.model_validate(payload)
        except ValidationError as exc:
            raise payload_error(exc) from None
        correlation_id = getattr(request.state, "correlation_id", None) or None
        try:
            result = await run_in_threadpool(
                service.decide, advice_id, data.decision, data.comment, correlation_id
            )
        except (DecisionConflict, AdviceNotFound) as error:
            request.state.job_id = error.notification_id
            raise
        request.state.job_id = result.view.proposal.notification_id
        request.state.advice_id = result.view.proposal.id
        return JSONResponse(advice_to_dict(result.view), status_code=201 if result.created else 200)

    return router
