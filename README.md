![ITD ChatBot SDK](https://raw.githubusercontent.com/itd-social/CHATBOT-SDK/main/.github/assets/banner.png)

<p align="center">
  <a href="https://pypi.org/project/itd-chatbot-sdk/"><img src="https://img.shields.io/pypi/pyversions/itd-chatbot-sdk" alt="Поддерживаемые версии Python"></a>
  <a href="https://pypi.org/project/itd-chatbot-sdk/"><img src="https://img.shields.io/pypi/v/itd-chatbot-sdk" alt="Версия пакета в PyPI"></a>
  <a href="https://github.com/itd-social/CHATBOT-SDK/blob/main/LICENSE"><img src="https://img.shields.io/github/license/itd-social/CHATBOT-SDK" alt="Лицензия проекта"></a>
</p>

<p align="center">
Python SDK для создания чат-ботов в мессенджере ИТД.
</p>

## Что умеет SDK

- Команды, фильтры, middleware и диалоги с состоянием.
- Сообщения, реакции, форматирование, загрузка и скачивание файлов.
- Обновление токена, сохранение курсора и защита от превышения лимитов.

## Статус и гарантии

SDK работает от имени аккаунта ИТД. Статус Beta. Изменения сервера могут повлиять на работу. В 1.x сохраняются публичные имена, импорты и формы результатов. Устаревшие методы предупреждают через `DeprecationWarning` минимум два минорных выпуска.

## Установка

Нужен Python 3.10 или новее (поддерживаемые версии видно по значку выше).

```sh
python -m pip install itd-chatbot-sdk
```

WebSocket входит в обычную установку. Для сжатия фото установите дополнение `itd-chatbot-sdk[images]`.

## Быстрый старт

Для отправки сообщений аккаунту бота нужна подписка **«ИТД НУКСТА»**. Без неё SDK получает ошибку `APIError` с кодом `nuksta_required`: [как обработать](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/USAGE.md#коды-ошибок-сервера).

Вам понадобится `refresh_token` аккаунта бота. [Как его получить?](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/AUTH.md#как-получить-refresh_token)

Создайте готовый проект с командами `/start` и `/ping`:

```sh
python -m itd_bot init my-bot
```

Команда создаст папку `my-bot`, отдельную `.venv` и установит зависимости. Впишите токен в созданный `.env`, затем выполните команду запуска, которую покажет генератор. Активировать окружение не нужно.

Напишите аккаунту бота `/start`, затем `/ping`. Исходник `bot.py` можно сразу менять под свою задачу. Существующие папки генератор не перезаписывает.

Разбор по шагам и помощь при ошибках: [первый бот](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/GETTING_STARTED.md).

## Документация

| Хочу... | Читать |
|---|---|
| Запустить первого бота | [Первый бот](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/GETTING_STARTED.md) |
| Получить токен и не потерять сессию | [Авторизация](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/AUTH.md) |
| Прочитать настройки из окружения или .env | [Настройки окружения](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/ENVIRONMENT.md) |
| Отправлять сообщения, файлы, реакции | [Руководство](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/USAGE.md) |
| Использовать фильтры, middleware и несколько обработчиков | [Router](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/ROUTER.md) |
| Написать диалог из нескольких шагов | [Состояния FSM](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/FSM.md) |
| Найти нужный метод | [Справочник API](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/API_REFERENCE.md) |
| Понять, почему бот иногда ждёт | [Лимиты запросов](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/RATE_LIMITS.md) |
| Посмотреть примеры | [Папка examples](https://github.com/itd-social/CHATBOT-SDK/tree/main/examples/) |
| Узнать, что изменилось | [История изменений](https://github.com/itd-social/CHATBOT-SDK/blob/main/CHANGELOG.md) |
| Опубликовать SDK в PyPI | [Публикация](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/PUBLISHING.md) |

## Примеры

- [echo.py](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/echo.py) — простой бот.
- [Router](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/router_bot/README.md) и [FSM](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/fsm_bot/README.md) — фильтры и диалоги.
- [Форматирование](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/formatting_bot/README.md), [реакции](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/reactions_bot/README.md) и [сохранение вложений](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/media_saver/README.md).
- [Лимиты](https://github.com/itd-social/CHATBOT-SDK/blob/main/examples/rate_limit_demo/README.md) — демонстрация без сети.

## Участие в разработке

Хотите помочь? Начните с [CONTRIBUTING.md](https://github.com/itd-social/CHATBOT-SDK/blob/main/CONTRIBUTING.md). Быстрая проверка перед PR:

```sh
python -m pip install -e ".[dev]"
python -m ruff check itd_bot examples tests
python -m ruff format --check itd_bot examples tests
python -m mypy --strict itd_bot
python -m pytest -q
python -m build
```

Тесты идут без настоящих токенов и без подключения к ИТД. Остальное:

- процесс и чеклист: [dev.md](https://github.com/itd-social/CHATBOT-SDK/blob/main/dev.md);
- ветки и коммиты: [GIT_WORKFLOW.md](https://github.com/itd-social/CHATBOT-SDK/blob/main/GIT_WORKFLOW.md);
- выпуск версий: [RELEASING.md](https://github.com/itd-social/CHATBOT-SDK/blob/main/RELEASING.md);
- как писать документацию: [docs/WRITING_DOCS.md](https://github.com/itd-social/CHATBOT-SDK/blob/main/docs/WRITING_DOCS.md).

## Лицензия

Проект распространяется по [Apache License 2.0](https://github.com/itd-social/CHATBOT-SDK/blob/main/LICENSE).
