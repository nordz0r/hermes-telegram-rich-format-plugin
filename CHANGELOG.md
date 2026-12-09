# Changelog

## 0.1.0 — 2026-12-09

- Первая версия. Переносит в плагин три локальных патча ядра на dd:
  rich-хунки `plugins/platforms/telegram/adapter.py`, `cron.delivery_handler` в
  `cron/scheduler_delivery.py` и четыре overlay-модуля `gateway/*.py` (PR Lens, PaperBanana).
- Байт-в-байт тот же вывод, что у патча: 213 случаев на реальных деревьях v0.23.2 и v1.0.0.
