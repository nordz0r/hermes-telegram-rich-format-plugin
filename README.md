# dd-rich-format

Плагин Hermes Agent. Даёт dd тот же Telegram-формат, что сейчас дают локальные патчи ядра,
но без правки файлов ядра. Поэтому формат переживает обновления Hermes, включая v1.0.0.

## Что переносит

| Локальный патч на dd | Что делает | Где теперь |
|---|---|---|
| `plugins/platforms/telegram/adapter.py`: `_needs_rich_rendering` | Маркеры `PRLENS:`/`PAPERBANANA:`, inline-картинки `![](https://…)` и `<tg-emoji emoji-id=…>` идут через rich-endpoint | `telegram_patch.py` |
| `adapter.py`: `_prepare_pr_lens`, `_prepare_paperbanana` и их вызовы в `send`, `edit_message`, `send_draft` | Финальный текст: маркер публикуется на jpg.wtf. Превью и черновик: маркер скрывается | `telegram_patch.py` |
| `gateway/{pr_lens_publish,paperbanana_publish,prlens_placeholder,prlens_sanitize}.py` (overlay в дереве ядра) | Помощники PR Lens и PaperBanana | `overlay/` (байт-в-байт), регистрируются как `gateway.<имя>`, только если в ядре их нет |
| `cron/scheduler_delivery.py`: блок `cron.delivery_handler` | Профильный обработчик (`cron_rich_delivery.py`) сам доставляет cron-результат | `cron_patch.py` |

## Где плагин подключается

```mermaid
flowchart LR
  subgraph core[Ядро Hermes, без правок]
    REG[PlatformRegistry.create_adapter] --> TA[TelegramAdapter]
    TA --> S[_send_text_locked]
    TA --> E[edit_message]
    TA --> D[send_draft]
    TA --> R[_needs_rich_rendering]
    DR[cron _deliver_result] --> PT[_prepare_target_delivery]
  end
  P[dd-rich-format.register] -->|обёртка фабрики| REG
  P -->|обёртки методов класса| S & E & D & R
  P -->|обёртка| PT
  P -->|gateway.pr_lens_publish и др., если нет в ядре| OV[overlay/]
  S & E & D -.->|профиль включил плагин?| CFG[(profile config.yaml)]
  PT -.->|профиль включил плагин?| CFG
```

В Hermes нет штатного хука для исходящего текста адаптера и для доставки cron. Поэтому плагин
оборачивает методы класса `TelegramAdapter` и функцию `_prepare_target_delivery`. Тот же приём
уже работает на dd в плагине `telegram-rich`. Какие хуки нужны в ядре, чтобы обойтись без
обёрток, описано в отчёте `hermes-format-plugin.md`.

## Включение

Включается в конфиге профиля:

```bash
hermes -p <профиль> plugins enable dd-rich-format
```

Необязательные переключатели (по умолчанию оба `true`):

```yaml
plugins:
  enabled: [dd-rich-format]
  entries:
    dd-rich-format:
      settings:
        telegram: true              # rich-маршрут и PR Lens / PaperBanana для Telegram этого профиля
        cron_delivery_handler: true # cron.delivery_handler для cron-задач этого профиля
```

Плагин ставится в процесс один раз, а решение принимает при каждом вызове по конфигу профиля
адаптера или cron-задачи. Выключение в конфиге действует сразу, без перезапуска gateway.

## Мягкая деградация

- Ядро ещё с патчем (`_prepare_pr_lens` есть в классе, `delivery_handler` есть в коде `_deliver_result`):
  плагин ничего не делает (статус `core-patch`). Двойной обработки нет.
- Ядро изменилось (нет метода, другая сигнатура, метод стал синхронным): обёртки не ставятся,
  работает стоковый адаптер (статус `incompatible: …` в логе).
- Конфиг профиля не читается: профиль считается выключенным.
- Профиль без плагина: маркер `PRLENS:` только скрывается, на внешний хостинг ничего не уходит.
- У `_deliver_result` поменялись локальные переменные: обработчик не вызывается, доставка штатная,
  одно предупреждение в логе.

## Переживает обновления

- Файлы плагина лежат в `profiles/<профиль>/plugins/`, обновление Hermes их не трогает.
- Все точки, которые оборачивает плагин, есть в v0.23.2 и v1.0.0 с теми же сигнатурами.
- Обновление проверено симуляцией: чистый v0.23.2 + плагин, затем переключение на чистый v1.0.0.
  Вывод тот же, байт-в-байт.

## Как проверено

- `tests/` (CI, без Hermes): 120 тестов. Эталон в `tests/fixtures/golden.json` записан с живого
  дерева dd (`adapter.py` sha256 `ac1e1785…`) скриптом `tools/probe.py`.
- `tools/probe.py` + `tools/compare.py` (локально, с venv Hermes): 213 случаев на настоящем
  `TelegramAdapter` (rich-решение, send, send с `expect_edits`, отказ rich и откат на MarkdownV2,
  финальная и промежуточная правка, черновик, подготовка текста) и настоящем `_deliver_result`.

```bash
python tools/probe.py <дерево с патчем> ref.json
python tools/probe.py <чистое дерево> cand.json --plugin .
python tools/compare.py ref.json cand.json   # compared 213 cases: 213 identical
```

## Известные отличия от патча (только время, не байты)

- `send`: текст готовится до ожидания слота отправки, а не после. Если чат под flood-cooldown,
  плагин текст не трогает, как и патч.
- `edit_message`: промежуточная правка, исходный текст длиннее 4096 символов, после подготовки
  короче, слот занят. Патч правку отправляет, плагин её пропускает: ядро ещё раз проверяет уже
  готовый текст. Пропуск промежуточной правки безвреден: следующая правка покажет тот же текст.
