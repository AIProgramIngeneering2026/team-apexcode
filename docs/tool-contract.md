# Контракт Tool (Channel)

Tool в Notify — это `Channel`: исполнитель, который доставляет сообщение получателю. `Dispatcher` знает только этот контракт и не знает конкретных каналов, поэтому новый канал подключается регистрацией в `Registry` без правки `Dispatcher`.

Интерфейс живёт в доменном ядре (`src/notify/domain`) и не импортирует FastAPI, SQLAlchemy и httpx. Реализации лежат в `src/notify/channels` и тоже не импортируют фреймворки, БД и HTTP-клиенты (это проверяет `tests/test_architecture.py`). Реальный httpx-адаптер лежит вне ядра (`src/notify/adapters/httpx_sender.py`, класс `HttpxSender`); `WebhookChannel` получает его через порт `HttpSender`.

## Интерфейс

Типы лежат в трёх файлах: `domain/failure.py` (`FailureReason`), `domain/errors.py` (`FieldError` и ошибки), `domain/channel.py` (всё остальное; `FieldError` реэкспортируется оттуда).

```python
# domain/failure.py
from enum import StrEnum


class FailureReason(StrEnum):
    TIMEOUT = "timeout"
    REJECTED_BY_RECEIVER = "rejected_by_receiver"
    RECEIVER_ERROR = "receiver_error"
    BAD_RESPONSE = "bad_response"
    INVALID_PARAMS = "invalid_params"
    INTERNAL_ERROR = "internal_error"
    INTERRUPTED = "interrupted"  # ставит восстановление после сбоя, а не Tool


# domain/errors.py
@dataclass(frozen=True)
class FieldError:
    field: str       # "recipient" или "message"
    problem: str     # короткое описание, что не так


# domain/channel.py
@dataclass(frozen=True)
class SendContext:
    notification_id: str
    correlation_id: str


@dataclass(frozen=True)
class Attempt:
    started_at: datetime
    duration_ms: int
    ok: bool
    status_code: int | None       # код ответа получателя, если он был
    reason: FailureReason | None  # None, если ok; иначе задан (иначе ValueError)


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    reason: FailureReason | None       # None, если ok
    status_code: int | None            # код последней попытки
    detail: str | None                 # краткое пояснение, до 200 символов, без тела ответа
    attempts: tuple[Attempt, ...]      # все попытки по порядку
    # __post_init__ проверяет инварианты из раздела «Что Tool возвращает»


class Channel(ABC):
    name: str                      # имя в Registry: "log", "webhook"
    recipient_format: str          # описание формата recipient для GET /channels
    max_message_length: int = 4096

    def validate(self, recipient: str, message: str) -> list[FieldError]:
        """Проверка параметров без побочных эффектов и без сети."""
        errors = []
        if not isinstance(message, str) or not message or len(message) > self.max_message_length:
            errors.append(FieldError("message", f"must be 1..{self.max_message_length} characters"))
        errors.extend(self.validate_recipient(recipient))
        return errors

    def ensure_valid(self, recipient: str, message: str) -> None:
        """То же, что validate, но бросает InvalidParams(fields), если список непуст."""

    @abstractmethod
    def validate_recipient(self, recipient: str) -> list[FieldError]: ...

    @abstractmethod
    def send(self, recipient: str, message: str, ctx: SendContext) -> ToolResult: ...
```

## Что Tool получает

| Параметр | Что это |
|---|---|
| `recipient` | Адрес получателя; формат зависит от канала (для `webhook` это URL, для `log` метка) |
| `message` | Текст сообщения, 1–4096 символов Unicode (считаются символы, а не байты) |
| `ctx` | `notification_id` и `correlation_id` (ID запроса создания уведомления); нужны для заголовков и журнала, на результат доставки не влияют |

## Что Tool возвращает

`ToolResult` в любом случае, когда отказ вызван внешним миром (получатель, сеть). Правила:

- `ok = True` означает, что `reason` равен `None`, а в `attempts` последняя попытка успешна.
- `ok = False` означает, что `reason` задан. `attempts` непуст, кроме случая `invalid_params`: сеть там не вызывалась.
- Если попыток было несколько, `reason` и `status_code` берутся из **последней**. Например, `timeout`, потом `503`, потом `503` даёт `receiver_error`.
- Все попытки, включая повторы внутри Tool, возвращаются в `attempts`, а `Dispatcher` записывает их в `delivery_attempts`.
- В `detail` и `attempts` нет тела ответа получателя: только код и краткая причина.
- Инварианты проверяются в `ToolResult.__post_init__` (и в `Attempt.__post_init__`): `ok` согласован с `reason`, при успехе последняя попытка успешна, `attempts` пусты только при `invalid_params`, причина `interrupted` от Tool не принимается. Нарушение даёт `ValueError`: это ошибка в коде Tool, `Dispatcher` перехватит её и поставит `internal_error`.

## Какими ошибками Tool отказывает

| Ситуация | Как выглядит | Кто и что делает дальше |
|---|---|---|
| Получатель недоступен, медленный, отвечает не так | `ToolResult(ok=False, reason=...)`, исключения нет | `Dispatcher` переводит уведомление в `failed` с этой причиной |
| `send` вызван с некорректными параметрами | `ToolResult(ok=False, reason=INVALID_PARAMS)`, сеть не вызывается | То же; на практике не случается, потому что параметры проверены раньше |
| Ошибка в коде Tool (неожиданное исключение) | Исключение | `Dispatcher` его перехватывает, пишет в лог и ставит `failed` с `internal_error`; воркер не останавливается |
| Канала нет в `Registry` при создании | `Registry.get` выбрасывает `UnknownChannel` | API отвечает `422 unknown_channel` (до сохранения) |
| Канала нет в `Registry` при отправке (уведомление сохранено, а канал потом убрали из конфигурации) | `Registry.get` выбрасывает `UnknownChannel` внутри `Dispatcher` | `Dispatcher` перехватывает, канал не вызывается, ставит `failed` с `internal_error` и `detail = "channel not registered"`; воркер не останавливается |

Правило: **Tool не бросает исключений из-за поведения получателя**. Исключение означает ошибку в нашем коде.

## Кто проверяет параметры

| Что проверяется | Кто | Когда |
|---|---|---|
| Канал существует | `Registry` (`UnknownChannel`) | При создании уведомления, до сохранения |
| Формат `recipient` и длина `message` | **Tool**, метод `validate` (список `FieldError`) или `ensure_valid` (исключение `InvalidParams` с теми же полями); вызывает **API-слой** | При создании, до сохранения: `422 invalid_params`, поля в `details` |
| То же ещё раз | Tool, в начале `send` | Защитная проверка; при ошибке `INVALID_PARAMS` |
| Наличие и формат `Idempotency-Key`, валидность JSON | API-слой | Не касается Tool |

Правила формата знает только Tool, потому что только он понимает, что такое корректный получатель. Вызывающий (API) не копирует эти правила, а вызывает `channel.validate(...)` или `channel.ensure_valid(...)`. `Dispatcher` параметры не проверяет.

## Общие требования к реализациям

- Tool не хранит состояние между вызовами и не зависит от БД.
- Один и тот же вызов может произойти повторно (гарантия «хотя бы один раз»), поэтому побочный эффект на стороне получателя должен отсекаться по `X-Notification-Id`.
- Время одного `send` ограничено: для сетевых Tool это число попыток × timeout + паузы, и дополнительно общий предел ожидания операции, который никогда не превышается.
- Конфигурация (timeout, число повторов, пауза) берётся из окружения, а не из аргументов `send`.

---

## Tool 1: `LogChannel` (`name = "log"`)

Фиксирует факт доставки в журнале приложения. Сети нет, поэтому это самый простой канал; он нужен для разработки и тестов `Dispatcher`. Текст сообщения и метка получателя в журнал **не пишутся** (содержимое пользователя и возможный секрет, [ADR-0006](adr/0006-structured-logging-and-correlation.md)).

| | |
|---|---|
| `recipient` | Непустая строка до 255 символов, метка получателя (например, `ops-team`), в журнал не пишется. Другие значения `validate` отклоняет |
| `message` | 1–4096 символов |
| Что делает | Пишет одно событие `channel.log.written` уровня INFO с полями `job_id` (id уведомления), `correlation_id` и `message_length`; текста сообщения и `recipient` в записи нет |
| Успех | `ToolResult(ok=True, attempts=(одна попытка, status_code=None))` |
| Отказ | Только `INVALID_PARAMS` при неверных параметрах. Других отказов у канала нет |
| Повторы | Нет |

## Tool 2: `WebhookChannel` (`name = "webhook"`)

Отправляет HTTP POST на URL получателя. HTTP-детали (httpx, timeout, повторы, разбор ответа) спрятаны в адаптере `HttpSender` внутри этого Tool; снаружи видны только `ToolResult` и `attempts`.

| | |
|---|---|
| `recipient` | Абсолютный URL со схемой `http` или `https`, с хостом, до 2048 символов |
| `message` | 1–4096 символов |
| Запрос | `POST` с `Content-Type: application/json`, тело `{"notification_id": "...", "message": "..."}`, заголовки `X-Notification-Id` и `X-Correlation-ID` |
| Ограничения | Timeout 5 с на попытку, общий предел 17 с; читается не более 64 КиБ ответа; редиректы не выполняются |
| Подтверждение | Для любого HTTP-ответа обязательны `Content-Type: application/json` и совпадающий `X-Notification-Id`; для `2xx` требуется JSON `{"accepted": true, "notification_id": "<id>"}` |
| Повторы | До 2 после первой попытки (всего 3), с паузой 1 с |
| Адаптер | `HttpxSender` (`src/notify/adapters/httpx_sender.py`), подключается в `notify.main`; настройки в окружении: `HTTP_ATTEMPT_TIMEOUT_SECONDS` (5), `HTTP_MAX_ATTEMPTS` (3), `HTTP_RETRY_PAUSE_SECONDS` (1), `HTTP_TOTAL_DEADLINE_SECONDS` (17) |

Классификация ответов:

| Что произошло | Повтор | Итоговая причина, если попытки кончились |
|---|---|---|
| `2xx` с корректными заголовками и телом подтверждения | нет, успех | `ok = True` |
| `2xx` с неверными заголовками, невалидным JSON, `accepted` не `true`, чужим `notification_id` или ответом больше 64 КиБ | да | `bad_response` |
| `3xx` (редирект не выполняется) | нет | `rejected_by_receiver` |
| `4xx` | нет | `rejected_by_receiver` |
| `5xx` | да | `receiver_error` |
| Timeout (подключение, ответ, чтение тела дольше timeout попытки или исчерпан общий предел) | да | `timeout` |
| Соединение разорвано, ответ не HTTP, ответ больше лимита | да | `bad_response` |
| Код вне `200–599` (информационный `1xx`, `600` и выше) | да | `bad_response` |

### Контракт подтверждения получателя

Ответ `2xx` считается доставкой, только если получатель подтвердил приём:

- `Content-Type: application/json` (параметры вроде `charset` допустимы, регистр не важен);
- заголовок `X-Notification-Id` равен `X-Notification-Id` запроса (получатель возвращает полученный id);
- тело не больше 64 КиБ;
- если адаптеру передан `body_check(тело, notification_id) -> bool`, он принял тело (содержимое подтверждения проверяет `body_check`; исключение в нём считается отказом).

Нарушение любого пункта даёт `bad_response` с повтором: получатель мог принять сообщение, а повтор безопасен, потому что он отсекает дубли по `X-Notification-Id`. Пояснение (`detail`) называет нарушенное правило (например, `HTTP 200: X-Notification-Id is missing or differs from the request`) и никогда не содержит тела ответа.

### Время и повторы

- Попытка не длится дольше `min(5 с, остаток до общего предела)`; чтение тела входит в это время.
- Общий предел (17 с) равен 3 × 5 с + 2 × 1 с: при штатных настройках он ничего не обрезает, а при изменении настроек гарантирует, что операция не станет длиннее порога восстановления `sending` (60 с, см. state-machine.md).
- Новая попытка не начинается, если вместе с паузой она не укладывается в общий предел; пауза после последней попытки не делается.
- Повторяются только `5xx`, таймаут и `bad_response`. `3xx` и `4xx` не повторяются никогда.

Известное ограничение: адреса внутренней сети (SSRF) не блокируются, см. раздел «Чего в системе нет» в README.

---

## Tool анализа: `Advisor` (практика 8)

Второй вид Tool: не доставляет сообщение, а **предлагает оператору следующий шаг** по завершённому уведомлению ([ADR-0008](adr/0008-advisor-proposals.md)). Порт `Advisor` лежит в ядре (`domain/advice.py`), mock-реализация `MockAdvisor` вне ядра (`adapters/mock_advisor.py`): ответы заранее подготовлены, LLM, сеть и ключи не нужны.

```python
class Advisor(Protocol):
    name: str
    def advise(self, context: dict) -> dict: ...
```

### Что Advisor получает

Только разрешённые поля (`build_context`). Остальное в контекст не попадает:

| Поле | Смысл |
|---|---|
| `channel` | имя канала |
| `status` | `delivered` или `failed` |
| `failure_reason`, `failure_detail` | причина отказа и пояснение (без тела ответа получателя), `null` для `delivered` |
| `attempts_count` | число попыток |
| `attempts[]` | `number`, `outcome`, `status_code`, `reason`, `duration_ms` |

Не передаются: `recipient` (в URL бывает токен), `message`, `id`, ключ идемпотентности, `request_hash`, correlation ID, временные метки. Агент получает копию контекста и не может изменить то, по чему проверяется его ответ.

### Что Advisor возвращает

Ровно четыре поля; любое другое (например, `decision`, `status`, `comment`) отклоняется:

```json
{
  "action": "check_delivery",
  "reason": "Ответ получателя не получен. Перед повтором стоит сверить доставку.",
  "evidence": [{"field": "failure_reason", "value": "timeout"}],
  "confidence": 0.8
}
```

- `action` — из закрытого перечня: `check_delivery`, `fix_recipient`, `retry_with_new_key`, `contact_receiver_owner`, `escalate_internal`, `no_action`. Для `delivered` допустим только `no_action`.
- `reason` — непустая строка до 500 символов.
- `evidence` — от 1 до 10 фактов `{field, value}`. `field` — путь в контексте (`failure_reason`, `status`, `attempts_count`, `attempts.0.status_code`, ...), `value` совпадает со значением контекста с учётом типа.
- `confidence` — число от 0 до 1 включительно (`bool`, `NaN` и `inf` не принимаются).

### Кто проверяет и что делает при отказе

Ответ проверяет код (`validate_advice`), а не агент и не БД. Нарушение даёт `AdvisorInvalidResponse(violation)`; HTTP `502 advisor_invalid_response`, в `details` только код:

| `violation` | Условие |
|---|---|
| `not_an_object` | ответ не объект |
| `forbidden_field` | есть поле вне четырёх разрешённых |
| `missing_field` | нет одного из четырёх полей |
| `unknown_action` | действие не из перечня |
| `action_not_allowed_for_status` | действие недопустимо для статуса |
| `empty_reason`, `reason_too_long` | обоснование пусто или длиннее 500 символов |
| `bad_evidence` | `evidence` не список из 1–10 объектов `{field, value}` |
| `evidence_mismatch` | поля нет в контексте или значение не совпадает |
| `bad_confidence` | не число или вне диапазона 0–1 |

| Ситуация | Исключение и ответ API | Что сохраняется |
|---|---|---|
| Агент не ответил за `ADVISOR_TIMEOUT_SECONDS` (по умолчанию 5 с) | `AdvisorTimeout`, `504 advisor_timeout` | ничего |
| Агент бросил исключение | `AdvisorUnavailable`, `502 advisor_unavailable` (текст исключения не возвращается) | ничего |
| Ответ не прошёл проверку | `AdvisorInvalidResponse`, `502 advisor_invalid_response` | ничего |

После любого отказа исходный результат Job остаётся доступен, анализ можно запросить снова. Решение оператора и его комментарий хранятся отдельно от ответа агента.

### Что Advisor не делает

Не пишет в хранилище, не вызывает каналы и `Dispatcher`, не меняет уведомление, не принимает решение за оператора. Принятое предложение ничего не выполняет.

## Как контракт расширяется

Третий Tool (`TelegramChannel`, если хватит времени) подключается так же: реализует `validate_recipient` и `send`, регистрируется в `Registry`. Правки `Dispatcher`, API и этого контракта не требуются, кроме строки в таблице каналов.
