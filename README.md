# Каратели — бот заявлений на отпуск

## Установка на Bothost
1. Загрузите содержимое архива в папку бота.
2. Установите зависимости из `requirements.txt` (панель Bothost обычно делает это автоматически).
3. В `config.json` укажите Discord token, ID ролей и каналов.
4. Загрузите JSON-ключ Google в `credentials/google_credentials.json`.
5. В Discord Developer Portal включите **Server Members Intent**.
6. Выдайте боту права Manage Roles, Manage Nicknames, Send Messages, Embed Links, Use Application Commands.
7. Поднимите роль бота выше роли `Отпуск` и управляемых ролей.
8. Запустите `python bot.py`.

## Настройка
- `lead_role_ids`: ID ролей главы и заместителей.
- `vacation_role_id`: ID роли «Отпуск».
- `review_channel_id`: ID канала рассмотрения.
- `department_roles`: JSON-словарь `"ID роли": "Название подразделения"`.
- `rank_roles`: JSON-словарь `"ID роли": "Название звания"`.
- Google Sheet ID и имя листа уже заполнены.

Токен можно задать переменной окружения `DISCORD_TOKEN`. Не публикуйте токен и JSON-ключ.
Часовой пояс — Europe/Moscow. Ограничения — 1–30 дней.
SQLite — основное хранилище; Google Sheets — журнал событий. Если Google Sheets временно недоступен, ошибка пишется в `logs/bot.log`; повторная очередь синхронизации в этой стартовой версии не реализована.
