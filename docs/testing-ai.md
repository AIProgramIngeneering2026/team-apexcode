# Что предложил ИИ: пропущенные случаи в тестах ядра (практика 5, п. 5.6)

Мы дали модели (Claude) код ядра и список уже покрытых сценариев и попросили найти крайние случаи, которых в тестах нет. Каждую находку мы сверили с кодом и либо добавили тест, либо объяснили, почему она неприменима.

**Что было передано модели:** `domain/notification.py`, `domain/dispatcher.py`, `domain/channel.py`, `domain/errors.py`, `domain/failure.py`, `domain/repository.py`, `channels/registry.py`, `channels/log.py`, `channels/webhook.py`, `channels/http_sender.py`, `worker.py` и список имён тестов из `tests/domain`, `tests/channels`, `tests/test_worker.py`, `tests/test_core_integration.py` на момент до этой практики.

## Промпт

```
Ты — опытный инженер по тестированию. Мы делаем учебный сервис уведомлений Notify
(Python 3.12, фоновый воркер, каналы log и webhook, состояния accepted → sending →
delivered | failed, accepted → cancelled). Ниже код ядра и список уже покрытых
тестами сценариев. [файлы и список приложены]

Найди крайние случаи, которые НЕ покрыты: повторы и повторная обработка, гонки,
граничные значения, отказ внешнего сервиса, нестандартный результат канала,
некорректное состояние воркера. Для каждой находки: на какой строке или в каком
контракте это проявляется, входные данные, ожидаемое поведение, как написать тест.
Не повторяй покрытое. Без общих фраз.
```

## Находки и решения

| № | Находка | Решение |
|---|---|---|
| 1 | **`Channel.validate` падает с `TypeError` на сообщении не из строки.** `channel.py`: `len(message)` для `123` или `["a"]`. Исключение вылетает из `send` обоих каналов и превращается в `internal_error`, хотя причина — неверный параметр. | **Принята, исправлено в коде.** Проверка `isinstance(message, str)` в `validate`, ошибка поля `message`. Тест `test_validate_when_message_is_not_a_string_reports_message_field`. Строка с описанием обновлена в `tool-contract.md`. |
| 2 | **Коды `1xx` и `600+` не описаны в классификации.** `FakeSender` относил их к `receiver_error`, а в таблице `tool-contract.md` такого правила не было: реальный адаптер (практика 6) мог бы вести себя иначе. | **Принята, исправлено.** Всё вне `200–599` — `bad_response` с повторами; правка `FakeSender`, строка в таблице `tool-contract.md`. Тесты `test_fake_sender_classifies_status_code_boundaries_as_documented`, `test_send_when_receiver_answers_code_outside_200_599_fails_with_bad_response`. |
| 3 | **Сбой в самом `Dispatcher`, а не в канале.** Если `Dispatcher.process` бросает исключение, воркер его перехватывает, но уведомление остаётся в `sending`. Тестов на это не было. | **Принята, добавлен тест.** `test_run_once_when_dispatcher_raises_leaves_notification_sending_and_logs_error` фиксирует поведение: воркер не падает, ошибка в логе с `notification_id`, статус `sending`. Перевод в `interrupted` — восстановление из практики 6 (задача №14). |
| 4 | **Остановка воркера во время отправки.** `stop()` должен дождаться уже начатой отправки (ADR-0001), но проверялась только остановка в простое. | **Принята, добавлен тест.** `test_stop_while_send_is_in_progress_waits_for_it_to_finish`: канал блокируется событием, `stop()` не возвращается, пока канал не отпущен, результат `delivered` сохранён. Без `sleep`-ожиданий результата. |
| 5 | **Все слоты заняты.** Второй `run_once` при занятых `concurrency` слотах не должен запускать новую отправку. | **Принята, добавлен тест.** `test_run_once_when_all_slots_are_busy_does_not_start_another_send`: второе уведомление остаётся `accepted`, канал вызван один раз. |
| 6 | **Размер пачки и жизненный цикл воркера.** Не проверены `batch_size`, повторный `stop()`, `start()` после `stop()`, невалидные настройки конструктора. | **Принята, добавлены тесты.** `test_run_once_with_batch_size_one_takes_one_notification_per_pass`, `test_stop_called_twice_does_not_raise`, `test_start_after_stop_runs_the_loop_again`, `test_stop_without_start_does_nothing`, `test_constructor_with_non_positive_setting_raises_value_error`. |
| 7 | **Граничные значения полей.** Были только «слишком много», но не «ровно максимум»: `recipient` 255 у `log`, `message` 4096 (в том числе Unicode), URL 2048/2049, порты 65535/65536, IPv6, `failure_detail` 199/200/201. | **Принята, добавлены параметризованные тесты.** `test_send_with_params_at_maximum_length_succeeds`, `test_validate_with_acceptable_recipient_returns_no_errors`, `test_validate_with_malformed_recipient_reports_recipient_field`, `test_fail_with_long_detail_cuts_it_to_200_characters`. |
| 8 | **Пояснение длиннее 200 символов на пути «канал → Dispatcher → Notification».** `ToolResult.detail` не ограничен, обрезка делается позже и в двух местах. | **Принята, добавлены тесты.** `test_process_when_failure_detail_is_longer_than_200_characters_cuts_it`, `test_send_when_sender_detail_is_longer_than_200_characters_cuts_it`. |
| 9 | **Время.** `updated_at` меняется командой, `created_at` нет, оба в UTC; тесты зависели бы от скорости машины. | **Принята, добавлен тест с подменой часов.** `test_commands_move_updated_at_forward_and_keep_created_at` (через `monkeypatch` подменяется `_now`). |
| 10 | **`Attempt` с причиной `interrupted`** (ставит только восстановление) не был покрыт, хотя для `ToolResult` такой тест есть. | **Принята, добавлен тест.** `test_attempt_with_interrupted_reason_raises_value_error`. |
| 11 | **Исключение отправителя в `WebhookChannel`.** Канал не должен его глотать: превращать в `internal_error` обязан `Dispatcher`. | **Принята, добавлен тест.** `test_send_when_sender_raises_does_not_swallow_the_exception`. |
| 12 | **`Attempt` с отрицательным `duration_ms`.** В OpenAPI у поля `minimum: 0`, а `Attempt.__post_init__` его не проверяет. | **Отклонена.** Тесты хранилища (`test_durability`, `test_violations_storage`) намеренно создают `Attempt` с `duration_ms=None`, чтобы вызвать нарушение `NOT NULL`: дополнительная проверка в `__post_init__` их сломает. Ограничение корректнее ставить в БД (`CHECK`) при переходе на PostgreSQL (практика 7). |
| 13 | **URL получателя с `userinfo` (`https://user:pass@host/`) проходит `validate`.** | **Отклонена как тест ядра.** Допустимость секрета в `recipient` решена в ADR-0003 (п. 4); запрет касается логов (S1), это проверяется на уровне логирования в практике 7. |
| 14 | **Имя канала не строка (`Registry.register`).** | **Отклонена.** Тип `Channel.name: str` задан контрактом, пустое имя уже отклоняется и покрыто. |
| 15 | **Два прохода по одной «устаревшей» очереди (гонка списка и захвата).** | **Уже покрыто:** `test_run_once_when_notification_already_claimed_skips_it`, `test_n48_double_claim_gives_one_owner`. |

## Итог

Получено 15 находок: принято 11 (в коде исправлены две, добавлены тесты на все одиннадцать), отклонено 3, одна уже была покрыта. Две из принятых нашли реальные дефекты: падение `TypeError` при проверке параметров (№1) и неописанную классификацию кодов вне `200–599` (№2).
