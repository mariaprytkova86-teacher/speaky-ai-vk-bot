# Speaky AI — VK + Kie.ai

Схема: VK → Python → Kie.ai → Gemini 3.5 Flash → VK

## Запуск

1. Скопируй `.env.example` и назови копию `.env`.
2. Вставь в `.env` свой `VK_TOKEN`.
3. Вставь в `.env` свой `KIE_API_KEY`.
4. Установи зависимости:

`pip install -r requirements.txt`

5. Сначала проверь Kie.ai:

`python test_kie.py`

6. Потом запусти VK-бота:

`python main.py`

Не загружай `.env` в GitHub.
