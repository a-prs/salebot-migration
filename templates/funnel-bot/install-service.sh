#!/bin/bash
# Установка funnel-bot как systemd-сервиса (Restart=always).
# Запуск: sudo bash /home/office/multi2/apps/funnel-bot/install-service.sh
set -e

echo "[1/5] Останавливаю nohup-инстанс бота (если запущен)..."
pkill -9 -f "funnel-bot/bot.py" 2>/dev/null || true
sleep 2

echo "[2/5] Копирую unit в /etc/systemd/system/..."
cp /home/office/multi2/apps/funnel-bot/multi2-funnel-bot.service /etc/systemd/system/multi2-funnel-bot.service

echo "[3/5] daemon-reload..."
systemctl daemon-reload

echo "[4/5] enable + start..."
systemctl enable --now multi2-funnel-bot

echo "[5/5] Статус:"
sleep 4
systemctl status multi2-funnel-bot --no-pager | head -14
echo ""
echo "=== последние строки лога ==="
tail -6 /home/office/multi2/apps/funnel-bot/bot.log
