КАРАТЕЛИ — БОТ ЗАЯВЛЕНИЙ НА ОТПУСК (исправленная сборка)

1. Загрузите bot.py, config.json и requirements.txt в папку проекта Bothost.
2. Не удаляйте папки data и credentials, если в них уже лежат ваши данные.
3. В config.json вставьте токен вместо ВСТАВЬ_ТОКЕН_БОТА.
4. Положите JSON-ключ Google service account в credentials/google_credentials.json.
5. Убедитесь, что service account добавлен в доступ к Google-таблице как Редактор.
6. В Bothost установите зависимости из requirements.txt и перезапустите бота.
7. После запуска используйте /vacation-panel для публикации панели.

Команда /vacation-panel теперь зарегистрирована с тем же именем, что и в Discord.
Конфиг использует вложенные departments и family_roles, а код их читает.
Технический отдел не добавлен.

Важно:
- Для выдачи роли «Отпуск» и смены ника у бота должны быть права Manage Roles и Manage Nicknames.
- Роль бота должна находиться выше роли «Отпуск» и ролей, которыми он управляет.
- Для Google Sheets нужны включённый Google Sheets API и доступ сервисного аккаунта к таблице.
- Не публикуйте discord_token и файл credentials/google_credentials.json.
