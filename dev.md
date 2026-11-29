# Разработка

Как подготовить окружение, проверить изменения и открыть PR.

## Подготовка

Нужны Git и Python 3.10+. Клонируйте [репозиторий](https://github.com/itd-social/CHATBOT-SDK) и из его корня выполните:

```sh
python -m venv .venv
```

Активируйте окружение:

| Оболочка | Команда |
|---|---|
| Linux/macOS | `source .venv/bin/activate` |
| PowerShell | `.venv\Scripts\Activate.ps1` |
| cmd | `.venv\Scripts\activate.bat` |

Затем установите зависимости:

```sh
python -m pip install -e ".[dev,release]"
```

Не получается активировать окружение? Вызывайте Python напрямую, например `.venv\Scripts\python.exe -m pytest -q`.

## Где что лежит

```text
itd_bot/          клиент, авторизация, диспетчер, форматирование
examples/         рабочие примеры ботов
tests/            локальные тесты с подменой транспорта
docs/             руководство и справочник
.github/          CI, релиз, Dependabot, картинки
pyproject.toml    зависимости, инструменты, версия
```

Публичный `Bot` в `itd_bot/client.py` объединяет методы API из `_messenger.py` с транспортом и опросом.
`_transport.py` владеет HTTP-клиентом, сессией авторизации и лимитером.
`_files.py` готовит загрузки, `_websocket.py` обслуживает соединение.
`_updates.py` ведёт опрос, `chat_queues.py` планирует работу по чатам, `_ws_source.py` сверяет кадры с HTTP.

## Проверки перед PR

```sh
python -m ruff check itd_bot examples tests
python -m ruff format --check itd_bot examples tests
python -m pytest -q
python -m mypy --strict itd_bot
python -m build
```

- Автоформатирование: `python -m ruff format itd_bot examples tests`.
- Один тест: `python -m pytest tests/test_refresh_session.py -q`.
- Хуки Ruff перед коммитом: [CONTRIBUTING.md](CONTRIBUTING.md#pre-commit).

Тесты не ходят в ИТД. Для новой серверной операции используйте `httpx.MockTransport` и проверяйте URL, тело запроса, ошибки и состояние после сбоя, а не только удачный ответ.

## Чеклист изменения SDK

- [ ] Поведение подтверждено бандлом или проверкой, и понятно, где границы этой проверки.
- [ ] Публичная сигнатура описана, совместимость сохранена.
- [ ] Проверены 401, 429, таймаут, ротация cookie и повторная доставка (где это относится к изменению).
- [ ] Входящие сообщения отмечаются прочитанными до обработчика, курсор сохраняется после успешного пакета.
- [ ] Нет токенов, реальных ID пользователей и личных сообщений.
- [ ] Есть полезные тесты.
- [ ] Документация и пример обновлены по [правилам](docs/WRITING_DOCS.md).
- [ ] Ruff, pytest и сборка проходят локально и в CI.

## Дальше

- Ветки и коммиты: [GIT_WORKFLOW.md](GIT_WORKFLOW.md)
- Выпуск версии: [RELEASING.md](RELEASING.md)
