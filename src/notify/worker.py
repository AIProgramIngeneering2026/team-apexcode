"""Фоновый воркер (ADR-0001): опрос очереди в БД, захват, отправка, сохранение результата.

Зависит только от портов ядра (`NotificationRepository`, `Dispatcher`): конкретное хранилище
подставляет `notify.main`. Это проверяет tests/test_architecture.py.

Путь одного уведомления: `list_accepted` → `claim` (условный `accepted → sending`) →
`Dispatcher.process` → `finish` (условный итог + попытки в одной транзакции). Сбой одного
уведомления или БД пишется в лог и цикл не останавливает. Восстановление зависших `sending`
(`interrupted`) и повторы записи при сбое БД — практика 6.
"""

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from uuid import uuid4

from notify.domain.channel import SendContext
from notify.domain.dispatcher import Dispatcher
from notify.domain.notification import Notification
from notify.domain.repository import NotificationRepository
from notify.observability import bind, log_event

logger = logging.getLogger(__name__)

LOOP_THREAD_NAME = "notify-worker-loop"


class Worker:
    def __init__(
        self,
        repo: NotificationRepository,
        dispatcher: Dispatcher,
        *,
        poll_interval: float = 1.0,  # WORKER_POLL_INTERVAL_SECONDS
        concurrency: int = 4,  # WORKER_CONCURRENCY
        batch_size: int = 50,
    ) -> None:
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        if concurrency < 1 or batch_size < 1:
            raise ValueError("concurrency and batch_size must be at least 1")
        self._repo = repo
        self._dispatcher = dispatcher
        self._poll_interval = poll_interval
        self._concurrency = concurrency
        self._batch_size = batch_size
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._executor: ThreadPoolExecutor | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    # --- один проход ---

    def run_once(self) -> int:
        """Обрабатывает одну пачку и ждёт её завершения. Для тестов и ручного запуска.

        Возвращает число уведомлений, которые этот воркер захватил и довёл до итога
        (проигравшие гонку за захват и неудачные не считаются).
        """
        futures = self._submit_batch()
        wait(futures)
        return sum(1 for future in futures if future.result())

    def _submit_batch(self) -> list[Future[bool]]:
        """Берёт из очереди не больше свободных слотов и отдаёт их пулу, не дожидаясь итога."""
        with self._lock:
            free = self._concurrency - len(self._in_flight)
        if free <= 0:
            return []
        try:
            candidates = self._repo.list_accepted(min(free, self._batch_size))
        except Exception as error:
            log_event(
                logger,
                "worker.queue_error",
                logging.ERROR,
                operation="worker_poll",
                outcome="error",
                error_code="internal_error",
                exc_type=type(error).__name__,
            )
            return []
        futures: list[Future[bool]] = []
        executor = self._get_executor()
        for notification in candidates:
            with self._lock:
                if notification.id in self._in_flight:
                    continue
                self._in_flight.add(notification.id)
            futures.append(executor.submit(self._run_one, notification))
        return futures

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._concurrency, thread_name_prefix="notify-worker"
                )
            return self._executor

    def _run_one(self, notification: Notification) -> bool:
        try:
            return self._process(notification)
        finally:
            with self._lock:
                self._in_flight.discard(notification.id)

    def _process(self, notification: Notification) -> bool:
        """Захватывает, отправляет и сохраняет итог. Не бросает исключений.

        События (`job.started`, `job.finished`, `job.finish_lost`) несут `job_id` и ID запроса
        создания: он же уходит получателю как `X-Correlation-ID`. У записей без сохранённого
        ID (созданных до миграции 0002) берётся новый.
        """
        request_id = notification.request_correlation_id or uuid4().hex
        ids = {"correlation_id": request_id, "request_correlation_id": request_id}
        with bind(job_id=notification.id, **ids):
            try:
                claimed = self._repo.claim(notification.id)
                if claimed is None:
                    return False  # уже взято другим воркером или отменено
                started = time.perf_counter()
                log_event(
                    logger,
                    "job.started",
                    operation="send_job",
                    outcome="started",
                    job_id=claimed.id,
                    channel=claimed.channel,
                    from_status="accepted",
                    to_status="sending",
                )
                ctx = SendContext(claimed.id, request_id)
                result = self._dispatcher.process(claimed, ctx)
                duration_ms = round((time.perf_counter() - started) * 1000)
                reason = claimed.failure_reason.value if claimed.failure_reason else None
                if self._repo.finish(claimed, result.attempts):
                    log_event(
                        logger,
                        "job.finished",
                        logging.INFO if reason is None else logging.WARNING,
                        operation="send_job",
                        outcome=claimed.status.value,
                        job_id=claimed.id,
                        from_status="sending",
                        to_status=claimed.status.value,
                        error_code=reason,
                        attempts=len(result.attempts),
                        duration_ms=duration_ms,
                    )
                else:
                    log_event(
                        logger,
                        "job.finish_lost",
                        logging.WARNING,
                        operation="send_job",
                        outcome="finish_lost",
                        job_id=claimed.id,
                        error_code=reason,
                        attempts=len(result.attempts),
                        duration_ms=duration_ms,
                        detail="result not saved: notification is no longer sending",
                    )
                return True
            except Exception as error:
                log_event(
                    logger,
                    "worker.job_error",
                    logging.ERROR,
                    operation="send_job",
                    outcome="error",
                    error_code="internal_error",
                    job_id=notification.id,
                    exc_type=type(error).__name__,
                )
                return False

    # --- фоновый цикл ---

    def start(self) -> None:
        """Запускает фоновый цикл. Повторный вызов при работающем цикле ничего не делает."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name=LOOP_THREAD_NAME, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Останавливает цикл и дожидается уже начатых отправок."""
        self._stop_event.set()
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join()  # после этого новых отправок цикл уже не создаст
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=True)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._submit_batch()
            except Exception as error:
                log_event(
                    logger,
                    "worker.loop_error",
                    logging.ERROR,
                    operation="worker_poll",
                    outcome="error",
                    error_code="internal_error",
                    exc_type=type(error).__name__,
                )
            self._stop_event.wait(self._poll_interval)
