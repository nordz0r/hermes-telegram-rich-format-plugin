"""Real-shaped dd replies: examples from the dd skills (telegram-formatting-nord, pr-lens-diagrams),
the local core-patch tests, and ordinary nord answers. ``{SCRATCH}`` = $HERMES_HOME/cache/scratch."""
LONG = ("Строка отчёта про бэкап и обновление Hermes на dd. " * 90).strip()

CORPUS = {
    "plain": "Готово. Бэкап снят в 14:39 MSK, gateway не перезапускался.",
    "markdown": "**Итог:** 3 шага\n\n- снять бэкап\n- включить плагин\n- проверить `reload-plugins`",
    "table": "| Шаг | Статус |\n|---|---|\n| бэкап | ✅ |\n| reload | ✅ |",
    "tasks": "План:\n- [x] бэкап\n- [ ] включить плагин",
    "details": "<details>\n<summary>Лог</summary>\n\nok\n</details>",
    "math": "Оценка:\n$$\nT = 3 \\times 40\\,\\text{мин}\n$$",
    "custom_emoji_test": '<tg-emoji emoji-id="5368324170671202286">👍</tg-emoji>',
    "custom_emoji_skill": '<tg-emoji emoji-id="5458504555308291236">💬</tg-emoji> Telegram',
    "emoji_tag_no_id": "<tg-emoji>👍</tg-emoji> без id",
    "inline_image_https": 'Схема:\n![](https://www.jpg.wtf/AbC123.png "подпись")',
    "inline_image_http": "Схема: ![](http://example.org/x.png)",
    "prlens_publish_mp4": 'Схема маршрута:\nPRLENS:{SCRATCH}/architecture.mp4 "Маршрут dd"\nКонец.',
    "prlens_outside_scratch": "Диаграмма\nPRLENS:/tmp/private-diagram.gif",
    "prlens_in_code": "Пример маркера:\n```\nPRLENS:/tmp/x.gif\n```",
    "prlens_word_only": "Про prlens: см. выше, маркер не ставлю.",
    "paperbanana_publish_png": 'Иллюстрация:\nPAPERBANANA:{SCRATCH}/figure.png "Рисунок 1"',
    "paperbanana_outside": "PAPERBANANA:/tmp/private-figure.png",
    "both_markers": 'PRLENS:{SCRATCH}/architecture.mp4\nтекст\nPAPERBANANA:{SCRATCH}/figure.png',
    "cjk_emoji": '漢字 <tg-emoji emoji-id="5368324170671202286">👍</tg-emoji>',
    "mixed_table_emoji_prlens": ('| A | B |\n|---|---|\n| 1 | 2 |\n'
                                 '<tg-emoji emoji-id="5458504555308291236">💬</tg-emoji>\n'
                                 'PRLENS:{SCRATCH}/architecture.mp4 "схема"'),
    "long_with_prlens": LONG + "\nPRLENS:{SCRATCH}/architecture.mp4",
    "whitespace": "   ",
    "empty": "",
}
