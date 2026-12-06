#!/usr/bin/env bash
# Создание виртуального окружения и установка зависимостей разработки.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r backend/requirements.txt -r backend/requirements-dev.txt
pre-commit install
echo "Окружение готово: source .venv/bin/activate"
