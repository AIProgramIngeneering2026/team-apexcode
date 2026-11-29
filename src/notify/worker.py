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
from concurrent.futures import Future, ThreadPoolExecutor, wait
from uuid import uuid4

from notify.domain.channel import SendContext
from notify.domain.dispatcher import Dispatcher
from notify.domain.notification import Notification
from notify.domain.repository import NotificationRepository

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
        except Exception:
            logger.exception("worker: cannot read the queue")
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
        """Захватывает, отправляет и сохраняет итог. Не бросает исключений."""
        try:
            claimed = self._repo.claim(notification.id)
            if claimed is None:
                return False  # уже взято другим воркером или отменено
            # Исходный correlation_id запроса в БД не хранится: на каждую обработку новый.
            ctx = SendContext(claimed.id, str(uuid4()))
            result = self._dispatcher.process(claimed, ctx)
            if not self._repo.finish(claimed, result.attempts):
                logger.warning(
                    "worker: result not saved, notification is no longer sending: "
                    "notification_id=%s correlation_id=%s",
                    claimed.id,
                    ctx.correlation_id,
                )
            return True
        except Exception:
            logger.exception("worker: processing failed: notification_id=%s", notification.id)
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
            except Exception:
                logger.exception("worker: loop iteration failed")
            self._stop_event.wait(self._poll_interval)
