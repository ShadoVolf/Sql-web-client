#!/usr/bin/env bash
# Запуск интеграционных тестов адаптеров против Docker-контейнеров MySQL, MSSQL и Db2.
set -euo pipefail

cd "$(dirname "$0")/../backend"
pytest tests/integration -v -rs
