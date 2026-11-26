# CryptoFork backend

Python 3.13, стандартная библиотека, сборка через Dockerfile. Конфигурация Railway: railway.json.

Подключите репозиторий к существующему Railway-сервису visitor-notifications: Settings → Source → Connect Repo.
Корень репозитория: /; Builder: Dockerfile; Healthcheck: /health. Команду запуска задаёт Dockerfile.
Сохраните текущие Variables и существующий Volume с точкой монтирования /data.
База /data/analytics.sqlite3 содержит аккаунты, комментарии и аналитику. В архиве базы нет.
Не создавайте новый сервис вместо существующего, если хотите сохранить текущие данные и URL.

Основные переменные: ANALYTICS_PROXY_SECRET (совпадает с Vercel), DATA_DIR=/data,
ALLOWED_ORIGINS=https://cryptofork.vercel.app, VK_CLIENT_ID=54912244,
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID; дополнительные настройки уже хранятся в Variables текущего сервиса.
PORT устанавливает Railway. Секреты должны храниться в Variables, а не в GitHub.
Текущий callback VK: https://cryptofork.vercel.app/api/auth/callback.
